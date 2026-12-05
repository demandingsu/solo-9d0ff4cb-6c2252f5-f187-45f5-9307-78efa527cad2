"""核心业务逻辑：换卡入账、退回闭包、还卡顺序、确认与幂等。

规则（对应需求）
----------------
1. 登记卡号与初始持有人；换卡单为“两人各出一张卡”，登记时按双方
   **当前**持有的卡号核对，全部相符才在一个事务内入账并交换持卡人。
2. 凭原单号开退回清单：从原单出发，对清单内每一笔换卡的两张卡，把
   “在该单之后办成且尚未退”的换卡单全部拉入（前向传递闭包）。
   清单只含原单与受牵连单。
3. 还卡顺序按换卡序号 **从新到旧** 反向执行：每笔单生成两条反向
   还卡指令（接收方把卡还给原交出方）。开清单时会用一份持有人推演
   做可执行性校验，保证每条指令的还卡人当时确实持有该卡。
4. 清单开出后换卡照常登记。确认时在写事务内重算闭包，并以清单快照
   单号集合（``return_items``）与最新闭包单号集合做精确集合比对：
   范围变化（含单号含逗号导致旧逗号指纹碰撞、或笔数相同但单号成员
   变化）则落一份新清单（旧清单置 superseded 并记录差异），本次绝不
   入账；只新增无关换卡时集合不变，照常确认。范围未变才在同一事务里
   逐指令核对、更新整份清单涉及的全部持卡人、把相关换卡单标记
   refunded、写实际还卡台账、清单置 confirmed。
5. 已 confirmed 的清单（含旧库中被旧缺陷错退的清单）重复确认只增加
   确认计数并回放原清单与实际台账，不再次退回；查账视图以
   ``exchanges.refund_list_no`` 为事实重建实际退回单、还卡顺序与各卡
   退回前后持有人，不改动后续换卡及现持人。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

from .schemas import ExchangeCreate


class DomainError(Exception):
    """业务校验错误；``status_code`` 决定 HTTP 状态。"""

    def __init__(self, message: str, status_code: int = 400, details: Any = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.details = details


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式写事务：BEGIN IMMEDIATE 立即拿写锁，异常回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def new_list_no() -> str:
    return "RL-" + datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6].upper()


def canonical_scope_key(order_nos: Iterable[str]) -> str:
    """把应退单号集合编码成无歧义的范围指纹。

    单号允许包含逗号等任意字符，因此绝不能用逗号拼接；规范 JSON 数组
    （排序 + 紧凑分隔 + ensure_ascii）对任何单号集合都是单射，``v2:``
    前缀用于与旧版逗号拼接指纹区分。
    """
    return "v2:" + json.dumps(
        sorted(set(order_nos)), ensure_ascii=False, separators=(",", ":")
    )


def snapshot_order_nos(conn: sqlite3.Connection, list_no: str) -> list[str]:
    """清单开出时快照里的全部单号（按批次 position 顺序）。"""
    rows = conn.execute(
        "SELECT order_no FROM return_items WHERE list_no=? ORDER BY position, id",
        (list_no,),
    ).fetchall()
    return [r["order_no"] for r in rows]


# ---------------------------------------------------------------------------
# 卡号 / 持卡人
# ---------------------------------------------------------------------------

def register_card(conn: sqlite3.Connection, card_no: str, initial_holder: str) -> dict[str, Any]:
    card_no, initial_holder = card_no.strip(), initial_holder.strip()
    if not card_no or not initial_holder:
        raise DomainError("卡号与初始持有人均不能为空")
    exists = conn.execute("SELECT 1 FROM cards WHERE card_no=?", (card_no,)).fetchone()
    if exists:
        raise DomainError(f"卡号 {card_no} 已登记", 409, {"card_no": card_no})
    conn.execute(
        "INSERT INTO cards(card_no, initial_holder, current_holder) VALUES (?, ?, ?)",
        (card_no, initial_holder, initial_holder),
    )
    return get_card(conn, card_no)


def get_card(conn: sqlite3.Connection, card_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM cards WHERE card_no=?", (card_no,)).fetchone()
    if row is None:
        raise DomainError(f"卡号 {card_no} 不存在", 404, {"card_no": card_no})
    return dict(row)


def list_cards(conn: sqlite3.Connection, holder: str | None = None) -> list[dict[str, Any]]:
    if holder:
        rows = conn.execute(
            "SELECT * FROM cards WHERE current_holder=? ORDER BY card_no", (holder.strip(),)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM cards ORDER BY card_no").fetchall()
    return [dict(r) for r in rows]


def card_history(conn: sqlite3.Connection, card_no: str) -> dict[str, Any]:
    card = get_card(conn, card_no)
    rows = conn.execute(
        """
        SELECT * FROM exchanges
        WHERE card_a = ? OR card_b = ?
        ORDER BY seq
        """,
        (card_no, card_no),
    ).fetchall()
    card["exchanges"] = [dict(r) for r in rows]
    return card


# ---------------------------------------------------------------------------
# 换卡单：核对现持卡号后入账
# ---------------------------------------------------------------------------

def register_exchange(conn: sqlite3.Connection, data: ExchangeCreate) -> dict[str, Any]:
    party_a = data.party_a.strip()
    card_a = data.card_a.strip()
    party_b = data.party_b.strip()
    card_b = data.card_b.strip()

    if party_a == party_b:
        raise DomainError("换卡双方必须是两个不同的持有人", 400, {"party_a": party_a, "party_b": party_b})
    if card_a == card_b:
        raise DomainError("一张换卡单必须是两张不同的卡", 400, {"card_a": card_a, "card_b": card_b})

    with transaction(conn):
        row_a = conn.execute("SELECT * FROM cards WHERE card_no=?", (card_a,)).fetchone()
        row_b = conn.execute("SELECT * FROM cards WHERE card_no=?", (card_b,)).fetchone()
        missing = [c for c, r in ((card_a, row_a), (card_b, row_b)) if r is None]
        if missing:
            raise DomainError(
                f"以下卡号尚未登记，无法开换卡单：{', '.join(missing)}",
                400,
                {"missing_cards": missing},
            )

        mismatches: list[dict[str, str]] = []
        assert row_a is not None and row_b is not None
        if row_a["current_holder"] != party_a:
            mismatches.append(
                {
                    "card_no": card_a,
                    "declared_holder": party_a,
                    "actual_holder": row_a["current_holder"],
                    "side": "party_a",
                }
            )
        if row_b["current_holder"] != party_b:
            mismatches.append(
                {
                    "card_no": card_b,
                    "declared_holder": party_b,
                    "actual_holder": row_b["current_holder"],
                    "side": "party_b",
                }
            )
        if mismatches:
            raise DomainError(
                "按双方现持卡号核对不通过，换卡单不予入账",
                409,
                {"holder_mismatches": mismatches},
            )

        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM exchanges").fetchone()["s"]
        order_no = data.order_no or f"EX-{seq:05d}"
        try:
            conn.execute(
                """
                INSERT INTO exchanges(order_no, seq, party_a, card_a, party_b, card_b, status)
                VALUES (?, ?, ?, ?, ?, ?, 'posted')
                """,
                (order_no, seq, party_a, card_a, party_b, card_b),
            )
        except sqlite3.IntegrityError as exc:
            raise DomainError(f"换卡单号 {order_no} 已存在", 409, {"order_no": order_no}) from exc

        # 入账：交换两张卡的现持有人（同一事务，一次更新）。
        conn.execute("UPDATE cards SET current_holder=? WHERE card_no=?", (party_b, card_a))
        conn.execute("UPDATE cards SET current_holder=? WHERE card_no=?", (party_a, card_b))

    order = get_exchange(conn, order_no)
    order["holders_after"] = {card_a: party_b, card_b: party_a}
    order["message"] = "已按双方现持卡号核对通过，换卡单已入账"
    return order


def get_exchange(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM exchanges WHERE order_no=?", (order_no,)).fetchone()
    if row is None:
        raise DomainError(f"换卡单 {order_no} 不存在", 404, {"order_no": order_no})
    return dict(row)


def list_exchanges(conn: sqlite3.Connection, status: str | None = None) -> list[dict[str, Any]]:
    if status:
        rows = conn.execute(
            "SELECT * FROM exchanges WHERE status=? ORDER BY seq", (status.strip(),)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM exchanges ORDER BY seq").fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 退回闭包与还卡计划
# ---------------------------------------------------------------------------

def compute_closure(
    conn: sqlite3.Connection, seed_order_no: str
) -> tuple[sqlite3.Row, dict[str, sqlite3.Row]]:
    """返回 (原单 row, 闭包内全部换卡单 {order_no: row})。

    闭包规则：从原单开始；对闭包内每一笔单的两张卡，拉入所有序号更晚、
    状态仍为 posted（办成且尚未退）的涉卡换卡单，递归直到不再增长。
    """
    seed = conn.execute("SELECT * FROM exchanges WHERE order_no=?", (seed_order_no,)).fetchone()
    if seed is None:
        raise DomainError(f"原换卡单 {seed_order_no} 不存在", 404, {"original_order_no": seed_order_no})
    if seed["status"] == "refunded":
        raise DomainError(
            f"原换卡单 {seed_order_no} 已经退回（清单 {seed['refund_list_no']}），不能重复开退回清单",
            409,
            {"original_order_no": seed_order_no, "refund_list_no": seed["refund_list_no"]},
        )

    orders: dict[str, sqlite3.Row] = {seed["order_no"]: seed}
    queue: list[sqlite3.Row] = [seed]
    while queue:
        current = queue.pop(0)
        for card_no in (current["card_a"], current["card_b"]):
            later = conn.execute(
                """
                SELECT * FROM exchanges
                WHERE (card_a = ? OR card_b = ?)
                  AND seq > ?
                  AND status = 'posted'
                ORDER BY seq
                """,
                (card_no, card_no, current["seq"]),
            ).fetchall()
            for row in later:
                if row["order_no"] not in orders:
                    orders[row["order_no"]] = row
                    queue.append(row)
    return seed, orders


def _step_dict(step: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    if isinstance(step, sqlite3.Row):
        step = dict(step)
    return {
        "step_no": step["step_no"],
        "order_no": step["order_no"],
        "from_party": step["from_party"],
        "card_no": step["card_no"],
        "to_party": step["to_party"],
        "instruction": step["instruction"],
    }


def build_plan(conn: sqlite3.Connection, seed_order_no: str) -> dict[str, Any]:
    """计算闭包并生成逆序还卡步骤，附带可执行性推演与范围指纹。"""
    seed, orders = compute_closure(conn, seed_order_no)

    # 从新到旧：最新办成的单最先反向还卡，保证每张卡的当前占有人正是
    # 该反向步骤的还卡人（更晚的牵连单已先一步被反向）。
    desc_rows = sorted(orders.values(), key=lambda r: r["seq"], reverse=True)

    holders = {
        r["card_no"]: r["current_holder"]
        for r in conn.execute("SELECT card_no, current_holder FROM cards").fetchall()
    }
    projected = dict(holders)

    groups: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    step_no = 0

    for order in desc_rows:
        # 正向：party_a 把 card_a 交给 party_b；party_b 把 card_b 交给 party_a。
        # 反向即两条还卡指令。
        legs = (
            (order["party_b"], order["card_a"], order["party_a"]),
            (order["party_a"], order["card_b"], order["party_b"]),
        )
        group_steps: list[dict[str, Any]] = []
        for from_party, card_no, to_party in legs:
            step_no += 1
            actual = projected.get(card_no)
            if actual != from_party:
                raise DomainError(
                    "退回计划不可执行："
                    f"第 {step_no} 步要求 {from_party} 归还 {card_no}，"
                    f"但按当前账目推演该卡持有人为 {actual}",
                    409,
                    {
                        "step_no": step_no,
                        "card_no": card_no,
                        "expected_from": from_party,
                        "actual_holder": actual,
                    },
                )
            projected[card_no] = to_party
            step = {
                "step_no": step_no,
                "order_no": order["order_no"],
                "from_party": from_party,
                "card_no": card_no,
                "to_party": to_party,
                "instruction": f"{from_party} 把 {card_no} 还给 {to_party}",
            }
            steps.append(step)
            group_steps.append(step)

        groups.append(
            {
                "position": len(groups) + 1,
                "order_no": order["order_no"],
                "kind": "original" if order["order_no"] == seed["order_no"] else "implicated",
                "seq": order["seq"],
                "party_a": order["party_a"],
                "card_a": order["card_a"],
                "party_b": order["party_b"],
                "card_b": order["card_b"],
                "steps": group_steps,
            }
        )

    # 范围指纹必须对“单号本身含逗号”安全：旧实现用 ",".join(单号)，
    # 一旦某个单号含逗号（如 "E2,E3"），不同单号集合可能拼出同一字符串
    # （{"E1","E2,E3"} 与 {"E1","E2","E3"} 都得到 "E1,E2,E3"），
    # 确认时会把范围误判为“未变”，进而退了清单没列的单。
    # 这里改用带版本前缀的规范 JSON 数组（转义无歧义）；真正的范围比对
    # 以 return_items 快照单号集合 vs 重算闭包单号集合的【集合相等】为准。
    scope_key = canonical_scope_key(r["order_no"] for r in orders.values())
    affected_cards = sorted({s["card_no"] for s in steps})
    return {
        "seed_order_no": seed["order_no"],
        "scope_key": scope_key,
        "groups": groups,
        "steps": steps,
        "current_holders": {c: holders[c] for c in affected_cards},
        "result_holders": {c: projected[c] for c in affected_cards},
    }


# ---------------------------------------------------------------------------
# 退回清单持久化与读取
# ---------------------------------------------------------------------------

def _insert_list_rows(
    conn: sqlite3.Connection, list_no: str, plan: dict[str, Any], derived_from: str | None
) -> None:
    projection = json.dumps(
        {
            "current_holders": plan["current_holders"],
            "result_holders": plan["result_holders"],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    conn.execute(
        """
        INSERT INTO return_lists(list_no, original_order_no, status, scope_key, projection_json,
                                 derived_from, confirm_count)
        VALUES (?, ?, 'draft', ?, ?, ?, 0)
        """,
        (list_no, plan["seed_order_no"], plan["scope_key"], projection, derived_from),
    )
    for group in plan["groups"]:
        conn.execute(
            """
            INSERT INTO return_items(list_no, order_no, kind, seq, position)
            VALUES (?, ?, ?, ?, ?)
            """,
            (list_no, group["order_no"], group["kind"], group["seq"], group["position"]),
        )
    for step in plan["steps"]:
        conn.execute(
            """
            INSERT INTO return_steps(list_no, step_no, order_no, from_party, card_no, to_party, instruction)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                list_no,
                step["step_no"],
                step["order_no"],
                step["from_party"],
                step["card_no"],
                step["to_party"],
                step["instruction"],
            ),
        )


def create_return_list(conn: sqlite3.Connection, original_order_no: str) -> dict[str, Any]:
    plan = build_plan(conn, original_order_no)
    list_no = new_list_no()
    with transaction(conn):
        _insert_list_rows(conn, list_no, plan, derived_from=None)
    return get_return_list(conn, list_no)


# ---------------------------------------------------------------------------
# 实际退回台账与旧库错账重建（查账 / 重复确认回执共用，只读）
# ---------------------------------------------------------------------------

def _public_order(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "order_no": row["order_no"],
        "seq": row["seq"],
        "party_a": row["party_a"],
        "card_a": row["card_a"],
        "party_b": row["party_b"],
        "card_b": row["card_b"],
        "status": row["status"],
        "refund_list_no": row["refund_list_no"],
        "refunded_at": row["refunded_at"],
    }


def _reconstruct_actual_steps(actual_orders: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """按“实际被本清单退回的单”重建当时的逆序还卡步骤。

    ``actual_orders`` 已按 seq 降序（最新办成的单先退）；每笔单两条反向
    指令的方向与 ``build_plan`` 完全一致。旧版确认在执行每一步前都核对过
    现持人 == from_party，因此对已落账的错退清单，步骤上的
    from_party/to_party 就是该步退回前/后的持卡人。
    """
    steps: list[dict[str, Any]] = []
    step_no = 0
    for order in actual_orders:
        legs = (
            (order["party_b"], order["card_a"], order["party_a"]),
            (order["party_a"], order["card_b"], order["party_b"]),
        )
        for from_party, card_no, to_party in legs:
            step_no += 1
            steps.append(
                {
                    "step_no": step_no,
                    "order_no": order["order_no"],
                    "from_party": from_party,
                    "card_no": card_no,
                    "to_party": to_party,
                    "holder_before": from_party,
                    "holder_after": to_party,
                    "instruction": f"{from_party} 把 {card_no} 还给 {to_party}",
                    "reconstructed": True,
                }
            )
    return steps


def build_settlement(conn: sqlite3.Connection, list_no: str) -> dict[str, Any]:
    """汇总一份清单【实际】完成的退回：实际退了哪些单、实际还卡顺序、
    每张卡退回前后的持有人，以及与开单快照的差异（错账审计核心）。

    事实来源：
    - 实际退回单：``exchanges.refund_list_no = list_no``（无论清单快照
      列了什么——旧逗号缺陷正是快照与实际不一致）；
    - 实际步骤：新确认写 ``return_actual_steps`` 台账；旧库无台账时按
      实际退单确定性重建，并标记 ``reconstructed=true``。

    本函数只做 SELECT，绝不写库、绝不再次退回。
    """
    row = conn.execute("SELECT * FROM return_lists WHERE list_no=?", (list_no,)).fetchone()
    if row is None:
        raise DomainError(f"退回清单 {list_no} 不存在", 404, {"list_no": list_no})

    actual_order_rows = conn.execute(
        """
        SELECT * FROM exchanges
         WHERE refund_list_no = ? AND status = 'refunded'
         ORDER BY seq DESC
        """,
        (list_no,),
    ).fetchall()
    actual_orders = [_public_order(r) for r in actual_order_rows]
    actual_nos_exec = [r["order_no"] for r in actual_order_rows]
    actual_set = set(actual_nos_exec)

    ledger_rows = conn.execute(
        "SELECT * FROM return_actual_steps WHERE list_no=? ORDER BY step_no",
        (list_no,),
    ).fetchall()
    ledger_persisted = bool(ledger_rows)
    if ledger_rows:
        actual_steps = [
            {
                "step_no": s["step_no"],
                "order_no": s["order_no"],
                "from_party": s["from_party"],
                "card_no": s["card_no"],
                "to_party": s["to_party"],
                "holder_before": s["holder_before"],
                "holder_after": s["holder_after"],
                "instruction": s["instruction"],
                "reconstructed": False,
            }
            for s in ledger_rows
        ]
    else:
        actual_steps = _reconstruct_actual_steps(actual_order_rows)

    # 每张卡沿实际还卡序列的持有人变迁：第一步的 holder_before 即整份
    # 退回开始前该卡持有人，最后一步的 holder_after 即退回完成后持有人。
    transitions_by_card: dict[str, list[dict[str, Any]]] = {}
    for s in actual_steps:
        transitions_by_card.setdefault(s["card_no"], []).append(
            {
                "step_no": s["step_no"],
                "order_no": s["order_no"],
                "holder_before": s["holder_before"],
                "holder_after": s["holder_after"],
            }
        )
    card_holders: list[dict[str, Any]] = []
    current_now: dict[str, str] = {}
    for card_no in sorted(transitions_by_card):
        trans = transitions_by_card[card_no]
        card_row = conn.execute(
            "SELECT current_holder FROM cards WHERE card_no=?", (card_no,)
        ).fetchone()
        if card_row is not None:
            current_now[card_no] = card_row["current_holder"]
        card_holders.append(
            {
                "card_no": card_no,
                "holder_before_return": trans[0]["holder_before"],
                "holder_after_return": trans[-1]["holder_after"],
                "current_holder_now": current_now.get(card_no),
                "transitions": trans,
            }
        )

    snap_nos = snapshot_order_nos(conn, list_no)
    snap_set = set(snap_nos)
    discrepancy = {
        "snapshot_order_nos": snap_nos,
        "actual_order_nos": actual_nos_exec,
        "snapshot_count": len(snap_set),
        "actual_count": len(actual_set),
        "listed_but_not_actually_refunded": sorted(snap_set - actual_set),
        "actually_refunded_but_not_listed": sorted(actual_set - snap_set),
        "scope_mismatch": snap_set != actual_set,
    }

    return {
        "list_no": list_no,
        "status": row["status"],
        "ledger_persisted": ledger_persisted,
        "reconstructed": not ledger_persisted,
        "actual_order_count": len(actual_set),
        "actual_step_count": len(actual_steps),
        "actual_orders": actual_orders,
        "actual_steps": actual_steps,
        "card_holders": card_holders,
        "current_holders_now": current_now,
        "discrepancy": discrepancy,
    }


def get_settlement(conn: sqlite3.Connection, list_no: str) -> dict[str, Any]:
    return build_settlement(conn, list_no)


def get_return_list(conn: sqlite3.Connection, list_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM return_lists WHERE list_no=?", (list_no,)).fetchone()
    if row is None:
        raise DomainError(f"退回清单 {list_no} 不存在", 404, {"list_no": list_no})

    item_rows = conn.execute(
        """
        SELECT ri.position, ri.order_no, ri.kind, ri.seq,
               e.party_a, e.card_a, e.party_b, e.card_b, e.status AS order_status
        FROM return_items ri
        JOIN exchanges e ON e.order_no = ri.order_no
        WHERE ri.list_no = ?
        ORDER BY ri.position
        """,
        (list_no,),
    ).fetchall()
    step_rows = conn.execute(
        "SELECT * FROM return_steps WHERE list_no=? ORDER BY step_no", (list_no,)
    ).fetchall()
    steps = [_step_dict(s) for s in step_rows]

    orders: list[dict[str, Any]] = []
    for item in item_rows:
        orders.append(
            {
                "position": item["position"],
                "order_no": item["order_no"],
                "kind": item["kind"],
                "kind_label": "原单" if item["kind"] == "original" else "受牵连单",
                "seq": item["seq"],
                "order_status": item["order_status"],
                "exchange": {
                    "party_a": item["party_a"],
                    "card_a": item["card_a"],
                    "party_b": item["party_b"],
                    "card_b": item["card_b"],
                },
                "steps": [s for s in steps if s["order_no"] == item["order_no"]],
            }
        )

    status_labels = {"draft": "待确认", "confirmed": "已确认已入账", "superseded": "已被新清单取代"}
    projection: dict[str, Any] = {}
    if row["projection_json"]:
        try:
            projection = json.loads(row["projection_json"])
        except json.JSONDecodeError:
            projection = {}

    # 已确认（含旧库错退清单）：附加“实际退回台账/重建审计”，供详情与
    # 重复确认回执直接列示实际单、实际顺序与退回前后持有人。
    settlement = build_settlement(conn, list_no) if row["status"] == "confirmed" else None

    return {
        "list_no": row["list_no"],
        "original_order_no": row["original_order_no"],
        "status": row["status"],
        "status_label": status_labels.get(row["status"], row["status"]),
        "scope_key": row["scope_key"],
        "current_holders": projection.get("current_holders", {}),
        "result_holders": projection.get("result_holders", {}),
        "derived_from": row["derived_from"],
        "superseded_by": row["superseded_by"],
        "confirm_count": row["confirm_count"],
        "created_at": row["created_at"],
        "applied_at": row["applied_at"],
        # 开单快照口径（清单当时列了什么）
        "order_count": len(orders),
        "original_count": sum(1 for o in orders if o["kind"] == "original"),
        "implicated_count": sum(1 for o in orders if o["kind"] == "implicated"),
        "step_count": len(steps),
        # 实际入账口径（账上真正退了什么；旧错账与快照可能不一致）
        "actual_order_count": settlement["actual_order_count"] if settlement else 0,
        "actual_step_count": settlement["actual_step_count"] if settlement else 0,
        "audit_mismatch": bool(settlement and settlement["discrepancy"]["scope_mismatch"]),
        "actual_settlement": settlement,
        "settlement": settlement,
        # 顶层便捷别名：详情/回执可直接读取实际退回单、实际顺序与卡级前后持有人
        "actual_orders": settlement["actual_orders"] if settlement else [],
        "actual_steps": settlement["actual_steps"] if settlement else [],
        "card_holders": settlement["card_holders"] if settlement else [],
        "settlement_discrepancy": settlement["discrepancy"] if settlement else None,
        "reconstructed": settlement["reconstructed"] if settlement else False,
        "orders": orders,
        "steps": steps,
    }


def list_return_lists(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT rl.list_no, rl.original_order_no, rl.status, rl.scope_key,
               rl.derived_from, rl.superseded_by, rl.confirm_count,
               rl.created_at, rl.applied_at,
               (SELECT COUNT(*) FROM return_items ri WHERE ri.list_no = rl.list_no) AS order_count,
               (SELECT COUNT(*) FROM return_steps rs WHERE rs.list_no = rl.list_no) AS step_count
        FROM return_lists rl
        ORDER BY rl.id DESC
        """
    ).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        # 实际退回口径以 exchanges.refund_list_no 为准；旧库错退清单的快照
        # 笔数/步数与实际可能不一致，列表必须给出“实际退回的单数和步数”。
        actual_rows = conn.execute(
            """
            SELECT order_no FROM exchanges
             WHERE refund_list_no = ? AND status = 'refunded'
             ORDER BY seq DESC
            """,
            (item["list_no"],),
        ).fetchall()
        actual_nos = [x["order_no"] for x in actual_rows]
        ledger_count = conn.execute(
            "SELECT COUNT(*) AS c FROM return_actual_steps WHERE list_no=?",
            (item["list_no"],),
        ).fetchone()["c"]
        snapshot_nos = snapshot_order_nos(conn, item["list_no"])
        item["actual_order_count"] = len(set(actual_nos))
        item["actual_order_nos"] = actual_nos
        item["actual_step_count"] = ledger_count if ledger_count else 2 * len(actual_nos)
        item["snapshot_order_count"] = item["order_count"]
        item["snapshot_step_count"] = item["step_count"]
        # 只有已入账清单才存在“实际退回”口径；draft/superseded 尚未结算，
        # 其实际计数为 0 属正常，不标记错账。
        item["audit_mismatch"] = (
            item["status"] == "confirmed" and set(snapshot_nos) != set(actual_nos)
        )
        result.append(item)
    return result


# ---------------------------------------------------------------------------
# 确认：范围比对 / 原子入账 / 幂等回放
# ---------------------------------------------------------------------------

def confirm_return_list(conn: sqlite3.Connection, list_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM return_lists WHERE list_no=?", (list_no,)).fetchone()
    if row is None:
        raise DomainError(f"退回清单 {list_no} 不存在", 404, {"list_no": list_no})

    # 已确认（含旧库中被旧缺陷错退的清单）：重复确认只累加计数并回放
    # 原结果与实际台账，绝不重新计算/执行退回，也不触碰后续换卡与现持人。
    if row["status"] == "confirmed":
        with transaction(conn):
            conn.execute(
                "UPDATE return_lists SET confirm_count = confirm_count + 1 WHERE list_no=?",
                (list_no,),
            )
        detail = get_return_list(conn, list_no)
        return {
            "scope_changed": False,
            "confirmed": True,
            "applied": False,
            "replayed": True,
            "message": "该退回清单此前已确认并完成入账；重复确认只回放原清单与实际退回台账，不会重复退回。",
            "list": detail,
            "actual_settlement": detail.get("actual_settlement"),
            "actual_order_count": detail.get("actual_order_count", 0),
            "actual_step_count": detail.get("actual_step_count", 0),
            "actual_orders": detail.get("actual_orders", []),
            "actual_steps": detail.get("actual_steps", []),
            "card_holders": detail.get("card_holders", []),
            "settlement_discrepancy": detail.get("settlement_discrepancy"),
        }

    # 已被新清单取代：请用户确认新清单。
    if row["status"] == "superseded":
        raise DomainError(
            f"清单 {list_no} 已被新清单 {row['superseded_by']} 取代，本次确认无效；请确认新清单。",
            409,
            {"list_no": list_no, "superseded_by": row["superseded_by"]},
        )

    # draft：以【开单快照单号集合】为基准，在同一写事务内重算最新闭包，
    # 做精确的集合相等比对。单号含逗号也不会再发生指纹碰撞；笔数相同但
    # 单号成员变化同样判定为范围变化。
    snapshot_nos = snapshot_order_nos(conn, list_no)
    snapshot_set = set(snapshot_nos)

    changed_payload: dict[str, Any] | None = None
    applied = False
    with transaction(conn):
        plan = build_plan(conn, row["original_order_no"])
        # plan["groups"] 按 seq 降序（实际还卡批次顺序）。
        current_nos = [g["order_no"] for g in plan["groups"]]
        current_set = set(current_nos)

        if current_set != snapshot_set:
            # 应退单号有变化（无论笔数是否相同）：给出新清单，本次不入账。
            added = sorted(current_set - snapshot_set)
            removed = sorted(snapshot_set - current_set)
            new_no = new_list_no()
            _insert_list_rows(conn, new_no, plan, derived_from=list_no)
            conn.execute(
                """
                UPDATE return_lists
                   SET status = 'superseded',
                       superseded_by = ?,
                       confirm_count = confirm_count + 1
                 WHERE list_no = ?
                """,
                (new_no, list_no),
            )
            changed_payload = {
                "scope_changed": True,
                "confirmed": False,
                "applied": False,
                "replayed": False,
                "old_list_no": list_no,
                "new_list_no": new_no,
                "scope_change": {
                    "snapshot_order_nos": snapshot_nos,
                    "current_order_nos": current_nos,
                    "snapshot_count": len(snapshot_set),
                    "current_count": len(current_set),
                    "same_count": len(snapshot_set) == len(current_set),
                    "added_order_nos": added,
                    "removed_order_nos": removed,
                },
                "message": (
                    "确认时重新核对发现应退单号范围已变化"
                    "（开单后有另办退回/新换卡波及本清单的卡，或带逗号单号触发了旧指纹误判）："
                    "已按最新应退单号生成新退回清单；本次未做任何退回入账，请确认新清单。"
                ),
            }
        else:
            # 范围（单号集合）未变：按计划逐步核对现持有人并更新，整份清单
            # 一次提交；同时把每步实际执行的退回前/后持有人写入台账。
            executed_ledger: list[tuple[dict[str, Any], str]] = []
            for step in plan["steps"]:
                card_row = conn.execute(
                    "SELECT current_holder FROM cards WHERE card_no=?", (step["card_no"],)
                ).fetchone()
                if card_row is None:
                    raise DomainError(f"卡 {step['card_no']} 不存在，无法退回", 409)
                if card_row["current_holder"] != step["from_party"]:
                    raise DomainError(
                        "确认执行前核对现持卡号失败，已中止且未入账；请重新开清单。",
                        409,
                        {
                            "step_no": step["step_no"],
                            "card_no": step["card_no"],
                            "expected_from": step["from_party"],
                            "actual_holder": card_row["current_holder"],
                        },
                    )
                holder_before = card_row["current_holder"]
                conn.execute(
                    "UPDATE cards SET current_holder=? WHERE card_no=?",
                    (step["to_party"], step["card_no"]),
                )
                executed_ledger.append((step, holder_before))

            order_nos = current_nos
            placeholders = ",".join("?" for _ in order_nos)
            conn.execute(
                f"""
                UPDATE exchanges
                   SET status = 'refunded',
                       refund_list_no = ?,
                       refunded_at = ?
                 WHERE order_no IN ({placeholders}) AND status = 'posted'
                """,
                [list_no, now_str(), *order_nos],
            )
            for step, holder_before in executed_ledger:
                conn.execute(
                    """
                    INSERT INTO return_actual_steps
                        (list_no, step_no, order_no, from_party, card_no, to_party,
                         holder_before, holder_after, instruction)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        list_no,
                        step["step_no"],
                        step["order_no"],
                        step["from_party"],
                        step["card_no"],
                        step["to_party"],
                        holder_before,
                        step["to_party"],
                        step["instruction"],
                    ),
                )
            conn.execute(
                """
                UPDATE return_lists
                   SET status = 'confirmed',
                       applied_at = ?,
                       confirm_count = confirm_count + 1
                 WHERE list_no = ?
                """,
                (now_str(), list_no),
            )
            applied = True

    if changed_payload is not None:
        changed_payload["list"] = get_return_list(conn, changed_payload["new_list_no"])
        return changed_payload

    detail = get_return_list(conn, list_no)
    return {
        "scope_changed": False,
        "confirmed": True,
        "applied": applied,
        "replayed": False,
        "message": "退回清单已确认：整份清单涉及的持卡人已在一次事务中更新，清单内换卡单均已标记为已退。",
        "list": detail,
        "actual_settlement": detail.get("actual_settlement"),
        "actual_order_count": detail.get("actual_order_count", 0),
        "actual_step_count": detail.get("actual_step_count", 0),
        "actual_orders": detail.get("actual_orders", []),
        "actual_steps": detail.get("actual_steps", []),
        "card_holders": detail.get("card_holders", []),
        "settlement_discrepancy": detail.get("settlement_discrepancy"),
    }
