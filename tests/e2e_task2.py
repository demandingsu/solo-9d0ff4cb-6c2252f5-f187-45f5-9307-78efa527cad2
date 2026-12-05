#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务二端到端实测：逗号单号范围误判修复 + 旧库错账审计/幂等。

运行方式：
  1) 自启服务（默认）：先用 scripts/build_legacy_fixture.py 在临时目录构造
     “旧库错账”库，再以 DB_PATH 指向它启动 uvicorn，跑完即弃：
       HOME=/tmp/pyhome python3 tests/e2e_task2.py
     （依赖 fastapi/uvicorn；若已装在系统环境直接 python3 亦可）
  2) 指向已启动、且 DB_PATH 就是旧库的服务（例如
     DB_PATH=/workspace/data/cards.db uvicorn app.main:app --port 8000）：
       BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_task2.py

覆盖：
  F. 带逗号单号 + 清单后“另办退回再换卡”导致应退单号集合变化：
     旧逗号指纹会碰撞误确认（基线已取证），修复后必须出新清单、本次不入账，
     确认新清单才正确全链退回，旧清单随后 409。
  G. 待退笔数相同（3→3）但单号成员被替换：同样必须出新清单。
  H. 只新增无关换卡（单号也带逗号）：原清单照常确认，无关单与现持人不动。
  I. 旧库已错退清单：列表实际单数/步数；详情与重复确认回执列出实际退回单、
     当时还卡顺序、各卡退回前后持有人；查账与重发不改 exchanges/cards。
  J. /docs 与新增 /settlement 路径在 OpenAPI 中可达。
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name}  -> {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return exc.code, payload
        except urllib.error.URLError as exc:
            return 0, {"_transport_error": str(exc)}

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body if body is not None else {})


def q(no: str) -> str:
    return urllib.parse.quote(no, safe="")


def load_legacy_builder():
    spec = importlib.util.spec_from_file_location(
        "build_legacy_fixture", ROOT / "scripts" / "build_legacy_fixture.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def start_server() -> tuple[Client, subprocess.Popen | None, Path | None]:
    base_url = os.environ.get("BASE_URL")
    if base_url:
        print(f"使用外部服务：{base_url}（旧库审计按接口实际数据通用发现）")
        return Client(base_url), None, None

    workdir = Path(tempfile.mkdtemp(prefix="card-task2-"))
    db_path = workdir / "legacy.db"
    builder = load_legacy_builder()
    builder.build_legacy_db(db_path)
    print(f"已构造旧库错账样例：{db_path}")

    port = int(os.environ.get("TASK2_PORT", "8012"))
    log_path = workdir / "uvicorn.log"
    log_f = open(log_path, "w", encoding="utf-8")
    env = os.environ.copy()
    env["DB_PATH"] = str(db_path)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    client = Client(f"http://127.0.0.1:{port}")
    deadline = time.time() + 45
    while time.time() < deadline:
        if proc.poll() is not None:
            log_f.close()
            print(log_path.read_text(encoding="utf-8", errors="replace"))
            raise RuntimeError("uvicorn 进程提前退出")
        status, _ = client.get("/health")
        if status == 200:
            print(f"已自启修复后 uvicorn：http://127.0.0.1:{port}（DB={db_path}）")
            return client, proc, log_path
        time.sleep(0.3)
    proc.kill()
    log_f.close()
    print(log_path.read_text(encoding="utf-8", errors="replace"))
    raise RuntimeError("等待 /health 就绪超时")


def register_cards(c: Client, prefix: str, holders: dict[str, str]) -> dict[str, str]:
    full = {f"{prefix}-{suf}": h for suf, h in holders.items()}
    for card_no, holder in full.items():
        status, body = c.post("/cards", {"card_no": card_no, "initial_holder": holder})
        check(f"登记卡 {card_no}", status == 201, f"status={status} body={body}")
    return full


def exchange(c: Client, order_no: str, pa: str, ca: str, pb: str, cb: str,
             expect: int = 201) -> tuple[int, dict]:
    return c.post("/exchanges", {
        "order_no": order_no, "party_a": pa, "card_a": ca,
        "party_b": pb, "card_b": cb,
    })


def holders(c: Client, card_nos: list[str]) -> dict[str, str]:
    out = {}
    for card in card_nos:
        status, body = c.get(f"/cards/{q(card)}")
        assert status == 200, (card, status, body)
        out[card] = body["current_holder"]
    return out


def steps_of(detail: dict) -> list[tuple[str, str, str]]:
    return [(s["from_party"], s["card_no"], s["to_party"]) for s in detail["steps"]]


# ---------------------------------------------------------------------------
# 根因单元级取证：旧逗号拼接指纹碰撞、新指纹无碰撞
# ---------------------------------------------------------------------------

def scenario_root_cause() -> None:
    section("场景 F0：根因复现——逗号使旧 scope_key 碰撞（修复前缺陷的数学根因）")
    old_a = ",".join(["P-E1", "P-E2,P-E3"])
    old_b = ",".join(["P-E1", "P-E2", "P-E3"])
    check("旧逗号拼接：{E1, 'E2,E3'} 与 {E1,E2,E3} 指纹相同（误判根源）",
          old_a == old_b == "P-E1,P-E2,P-E3", f"{old_a!r} vs {old_b!r}")
    try:
        sys.path.insert(0, str(ROOT))
        from app.domain import canonical_scope_key  # noqa: E402
        fp_a = canonical_scope_key(["P-E1", "P-E2,P-E3"])
        fp_b = canonical_scope_key(["P-E1", "P-E2", "P-E3"])
        check("新规范 JSON 指纹对两个不同单号集合给出不同值", fp_a != fp_b, f"{fp_a} vs {fp_b}")
        check("新指纹带 v2 前缀且为 JSON 数组", fp_a.startswith("v2:[") and "P-E2,P-E3" in fp_a, fp_a)
    except Exception as exc:  # noqa: BLE001
        print(f"  [SKIP] 进程内新指纹断言（{exc!r}）；HTTP 场景 F 已覆盖行为")


# ---------------------------------------------------------------------------
# 场景 F：逗号单号 + 另办退回 + 再换卡 -> 旧清单必须出新清单且不入账
# ---------------------------------------------------------------------------

def scenario_comma_narrative(c: Client, run: str) -> None:
    section("场景 F：带逗号换卡单号；清单后另办退回逗号单、再用拆开单号换卡；"
            "确认旧清单必须判范围变化、出新清单、本次不入账")
    p = f"F{run}"
    register_cards(c, p, {"K1": "甲", "K2": "乙", "K3": "丙", "K4": "丁"})
    k1, k2, k3, k4 = (f"{p}-K{i}" for i in range(1, 5))

    s, b = exchange(c, f"{p}-E1", "甲", k1, "乙", k2)
    check("F E1 入账（甲 K1 ↔ 乙 K2）", s == 201, f"{s} {b}")
    comma_no = f"{p}-E2,{p}-E3"
    s, b = exchange(c, comma_no, "乙", k1, "丙", k3)
    check("F 带逗号单号的换卡单入账（乙 K1 ↔ 丙 K3）", s == 201 and b.get("order_no") == comma_no,
          f"{s} {b}")

    s, lst1 = c.post("/return-lists", {"original_order_no": f"{p}-E1"})
    check("F 旧清单 L1 开出 -> 201", s == 201, f"{s} {lst1}")
    l1 = lst1.get("list_no", "")
    check("F L1 快照只列 2 单且顺序为 逗号单 -> E1",
          [o["order_no"] for o in lst1.get("orders", [])] == [comma_no, f"{p}-E1"],
          str([o.get("order_no") for o in lst1.get("orders", [])]))
    check("F L1 快照 4 步", lst1.get("step_count") == 4, str(lst1.get("step_count")))

    # 有人另办退回：对带逗号的那张单开清单并确认。
    s, lc = c.post("/return-lists", {"original_order_no": comma_no})
    check("F 对逗号单另开退回清单 L2 -> 201", s == 201, f"{s} {lc}")
    l2 = lc.get("list_no", "")
    s, conf2 = c.post(f"/return-lists/{q(l2)}/confirm", {})
    check("F 另办退回 L2 确认成功 applied=true", s == 200 and conf2.get("applied") is True,
          f"{s} {conf2}")
    s, oc = c.get(f"/exchanges/{q(comma_no)}")
    check("F 逗号单已由 L2 退回（status=refunded, refund_list_no=L2）",
          s == 200 and oc.get("status") == "refunded" and oc.get("refund_list_no") == l2,
          f"{s} {oc}")
    hm = holders(c, [k1, k3])
    check("F L2 退回后 K1@乙、K3@丙（回到 E1 后状态）", hm == {k1: "乙", k3: "丙"}, str(hm))

    # 再换卡：两张新单使用被逗号拆开的单号。
    s, b = exchange(c, f"{p}-E2", "乙", k1, "丙", k3)
    check("F 拆号新单 E2 入账（乙 K1 ↔ 丙 K3）", s == 201, f"{s} {b}")
    s, b = exchange(c, f"{p}-E3", "丙", k1, "丁", k4)
    check("F 拆号新单 E3 入账（丙 K1 ↔ 丁 K4）", s == 201, f"{s} {b}")
    hm = holders(c, [k1, k3, k4])
    check("F 再换卡后正向状态 K1@丁、K3@乙、K4@丙", hm == {k1: "丁", k3: "乙", k4: "丙"}, str(hm))

    # 关键：确认旧 L1。基线在此会因逗号指纹碰撞而误确认并错退；修复后必须出新清单。
    s, conf = c.post(f"/return-lists/{q(l1)}/confirm", {})
    check("F 确认带逗号风波的旧 L1 -> 200 且 scope_changed=true / applied=false",
          s == 200 and conf.get("scope_changed") is True and conf.get("applied") is False
          and conf.get("confirmed") is False and bool(conf.get("new_list_no")),
          f"{s} {conf}")
    new_no = conf.get("new_list_no", "")
    change = conf.get("scope_change") or {}
    check("F 差异载荷：snapshot 2 单 / current 3 单，added=拆号两单、removed=逗号单",
          change.get("snapshot_count") == 2 and change.get("current_count") == 3
          and set(change.get("added_order_nos", [])) == {f"{p}-E2", f"{p}-E3"}
          and change.get("removed_order_nos") == [comma_no],
          str(change))
    nl = conf.get("list", {})
    check("F 新清单顺序 E3(拆) -> E2(拆) -> E1，共 3 单 6 步",
          [o["order_no"] for o in nl.get("orders", [])] == [f"{p}-E3", f"{p}-E2", f"{p}-E1"]
          and nl.get("step_count") == 6,
          str([o.get("order_no") for o in nl.get("orders", [])]), )
    expected_f = [
        ("丁", k1, "丙"), ("丙", k4, "丁"),
        ("丙", k1, "乙"), ("乙", k3, "丙"),
        ("乙", k1, "甲"), ("甲", k2, "乙"),
    ]
    check("F 新清单 6 步还卡序列与逆序推演逐字一致", steps_of(nl) == expected_f,
          f"actual={steps_of(nl)}")

    # 本次绝不入账。
    hm = holders(c, [k1, k2, k3, k4])
    check("F 【本次不入账】持卡人仍是 E1+两新单正向办完状态",
          hm == {k1: "丁", k2: "甲", k3: "乙", k4: "丙"}, str(hm))
    for on, want in [(f"{p}-E1", "posted"), (f"{p}-E2", "posted"), (f"{p}-E3", "posted")]:
        s, o = c.get(f"/exchanges/{q(on)}")
        check(f"F 新清单确认前 {on} 仍 posted", s == 200 and o.get("status") == want, str(o))
    s, old = c.get(f"/return-lists/{q(l1)}")
    check("F 旧 L1 已 superseded 并指向新清单",
          s == 200 and old.get("status") == "superseded" and old.get("superseded_by") == new_no,
          f"{s} {old}")

    # 确认新清单 -> 正确全链退回；逗号单仍归 L2，不受影响。
    s, confn = c.post(f"/return-lists/{q(new_no)}/confirm", {})
    check("F 确认新清单 -> applied=true / scope_changed=false",
          s == 200 and confn.get("applied") is True and confn.get("scope_changed") is False,
          f"{s} {confn}")
    hm = holders(c, [k1, k2, k3, k4])
    check("F 新清单入账后四卡全部回到初始持有人",
          hm == {k1: "甲", k2: "乙", k3: "丙", k4: "丁"}, str(hm))
    for on in (f"{p}-E1", f"{p}-E2", f"{p}-E3"):
        s, o = c.get(f"/exchanges/{q(on)}")
        check(f"F {on} refunded 且归属新清单 {new_no}",
              s == 200 and o.get("status") == "refunded" and o.get("refund_list_no") == new_no,
              str(o))
    s, oc = c.get(f"/exchanges/{q(comma_no)}")
    check("F 原逗号单仍只归属另办的 L2，未被新清单重复退回/改归属",
          oc.get("status") == "refunded" and oc.get("refund_list_no") == l2, str(oc))

    settle = (confn.get("actual_settlement") or {})
    check("F 新清单回执带实际台账：ledger_persisted=true、3 单 6 步、非重建",
          settle.get("ledger_persisted") is True and settle.get("reconstructed") is False
          and settle.get("actual_order_count") == 3 and settle.get("actual_step_count") == 6,
          str({k: settle.get(k) for k in ("ledger_persisted", "reconstructed",
                                           "actual_order_count", "actual_step_count")}))
    ch = {x["card_no"]: x for x in settle.get("card_holders", [])}
    check("F 台账记录各卡退回前后持有人（K1 丁→甲，K2 甲→乙，K3 乙→丙，K4 丙→丁）",
          ch.get(k1, {}).get("holder_before_return") == "丁"
          and ch.get(k1, {}).get("holder_after_return") == "甲"
          and ch.get(k2, {}).get("holder_before_return") == "甲"
          and ch.get(k2, {}).get("holder_after_return") == "乙"
          and ch.get(k3, {}).get("holder_before_return") == "乙"
          and ch.get(k3, {}).get("holder_after_return") == "丙"
          and ch.get(k4, {}).get("holder_before_return") == "丙"
          and ch.get(k4, {}).get("holder_after_return") == "丁",
          str(ch))

    s, confr = c.post(f"/return-lists/{q(new_no)}/confirm", {})
    check("F 重复确认新清单 -> replayed=true / applied=false 且回执仍带实际台账",
          s == 200 and confr.get("replayed") is True and confr.get("applied") is False
          and (confr.get("actual_settlement") or {}).get("actual_order_count") == 3,
          f"{s} {confr}")
    hm2 = holders(c, [k1, k2, k3, k4])
    check("F 重复确认后持有人无二次变动", hm2 == {k1: "甲", k2: "乙", k3: "丙", k4: "丁"}, str(hm2))
    s, body = c.post(f"/return-lists/{q(l1)}/confirm", {})
    check("F 再确认已取代的旧 L1 -> 409 且 details.superseded_by 指向新清单",
          s == 409 and body.get("error", {}).get("details", {}).get("superseded_by") == new_no,
          f"{s} {body}")


# ---------------------------------------------------------------------------
# 场景 G：笔数相同但单号替换 -> 新清单
# ---------------------------------------------------------------------------

def scenario_same_count_swap(c: Client, run: str) -> None:
    section("场景 G：待退笔数相同（3→3）但应退单号被替换（E3 被另退、新增 E4）"
            "——同样必须出新清单且不入账")
    p = f"G{run}"
    register_cards(c, p, {"K1": "甲", "K2": "乙", "K3": "丙", "K4": "丁", "K5": "戊"})
    k1, k2, k3, k4, k5 = (f"{p}-K{i}" for i in range(1, 6))

    for on, pa, ca, pb, cb in [
        (f"{p}-E1", "甲", k1, "乙", k2),
        (f"{p}-E2", "乙", k1, "丙", k3),
        (f"{p}-E3", "丙", k1, "丁", k4),
    ]:
        s, b = exchange(c, on, pa, ca, pb, cb)
        check(f"G {on} 入账", s == 201, f"{s} {b}")

    s, lg = c.post("/return-lists", {"original_order_no": f"{p}-E1"})
    check("G 原清单 Lg 开出（3 单）", s == 201 and lg.get("order_count") == 3, f"{s} {lg}")
    lg_no = lg["list_no"]

    # 另办退回最新一手 E3。
    s, l3 = c.post("/return-lists", {"original_order_no": f"{p}-E3"})
    check("G 对 E3 开退回清单", s == 201, f"{s} {l3}")
    l3_no = l3["list_no"]
    s, c3 = c.post(f"/return-lists/{q(l3_no)}/confirm", {})
    check("G E3 另办退回确认成功", s == 200 and c3.get("applied") is True, f"{s} {c3}")

    # 新增一手 E4 接上 K1（此时 K1@丙、K4@丁）。
    s, b = exchange(c, f"{p}-E4", "丙", k1, "戊", k5)
    check("G 新增替换单 E4 入账（丙 K1 ↔ 戊 K5）", s == 201, f"{s} {b}")
    hm = holders(c, [k1, k5])
    check("G E4 后 K1@戊、K5@丙", hm == {k1: "戊", k5: "丙"}, str(hm))

    s, conf = c.post(f"/return-lists/{q(lg_no)}/confirm", {})
    check("G 确认 Lg -> scope_changed=true", s == 200 and conf.get("scope_changed") is True
          and conf.get("applied") is False, f"{s} {conf}")
    chg = conf.get("scope_change") or {}
    check("G 差异：笔数相同 same_count=true，added=[E4] removed=[E3]",
          chg.get("same_count") is True and chg.get("snapshot_count") == 3
          and chg.get("current_count") == 3
          and chg.get("added_order_nos") == [f"{p}-E4"]
          and chg.get("removed_order_nos") == [f"{p}-E3"],
          str(chg))
    nl = conf.get("list", {})
    check("G 新清单顺序 E4 -> E2 -> E1（E3 已不在应退范围）",
          [o["order_no"] for o in nl.get("orders", [])] == [f"{p}-E4", f"{p}-E2", f"{p}-E1"],
          str([o.get("order_no") for o in nl.get("orders", [])]))
    check("G 新清单首步为 戊 把 K1 还给 丙",
          bool(nl.get("steps")) and steps_of(nl)[0] == ("戊", k1, "丙"),
          str(steps_of(nl)[:2]))
    hm = holders(c, [k1, k2, k3, k4, k5])
    check("G 本次不入账：K1@戊、K2@甲、K3@乙、K4@丁、K5@丙",
          hm == {k1: "戊", k2: "甲", k3: "乙", k4: "丁", k5: "丙"}, str(hm))

    s, cn = c.post(f"/return-lists/{q(conf['new_list_no'])}/confirm", {})
    check("G 确认新清单 -> applied=true", s == 200 and cn.get("applied") is True, f"{s} {cn}")
    hm = holders(c, [k1, k2, k3, k4, k5])
    check("G 新清单入账后五卡全部回到初始持有人（E3 早已由 L3 退回，不重复）",
          hm == {k1: "甲", k2: "乙", k3: "丙", k4: "丁", k5: "戊"}, str(hm))
    s, oe3 = c.get(f"/exchanges/{q(f'{p}-E3')}")
    check("G E3 仍只归属另办清单 L3", oe3.get("refund_list_no") == l3_no, str(oe3))
    s, cr = c.post(f"/return-lists/{q(conf['new_list_no'])}/confirm", {})
    check("G 新清单重复确认幂等回放", s == 200 and cr.get("replayed") is True, f"{s} {cr}")
    hm2 = holders(c, [k1, k2, k3, k4, k5])
    check("G 重复确认后持有人不变", hm2 == {k1: "甲", k2: "乙", k3: "丙", k4: "丁", k5: "戊"}, str(hm2))


# ---------------------------------------------------------------------------
# 场景 H：只添无关换卡（单号带逗号）-> 原清单仍可确认
# ---------------------------------------------------------------------------

def scenario_unrelated_comma(c: Client, run: str) -> None:
    section("场景 H：清单后只新增【无关换卡】（单号也带逗号）-> 原清单照常确认")
    p = f"H{run}"
    register_cards(c, p, {"C1": "甲", "C2": "乙", "C3": "丙", "C4": "丁",
                          "C5": "戊", "C6": "己"})
    c1, c2, c3, c4, c5, c6 = (f"{p}-C{i}" for i in range(1, 7))
    for on, pa, ca, pb, cb in [
        (f"{p}-E1", "甲", c1, "乙", c2),
        (f"{p}-E2", "乙", c1, "丙", c3),
        (f"{p}-E3", "丙", c1, "丁", c4),
    ]:
        s, b = exchange(c, on, pa, ca, pb, cb)
        check(f"H {on} 入账", s == 201, f"{s} {b}")
    s, l = c.post("/return-lists", {"original_order_no": f"{p}-E1"})
    check("H 原清单开出（3 单 6 步）", s == 201 and l.get("order_count") == 3
          and l.get("step_count") == 6, f"{s} {l}")
    lno = l["list_no"]

    unrelated_no = f"{p}-U,CM"
    s, b = exchange(c, unrelated_no, "戊", c5, "己", c6)
    check("H 无关且带逗号单号的换卡入账（戊 C5 ↔ 己 C6）",
          s == 201 and b.get("order_no") == unrelated_no, f"{s} {b}")

    s, conf = c.post(f"/return-lists/{q(lno)}/confirm", {})
    check("H 原清单确认 -> scope_changed=false / applied=true",
          s == 200 and conf.get("scope_changed") is False and conf.get("applied") is True,
          f"{s} {conf}")
    hm = holders(c, [c1, c2, c3, c4, c5, c6])
    check("H 闭包四卡还原初始；无关逗号单的 C5/C6 保持新换结果",
          hm == {c1: "甲", c2: "乙", c3: "丙", c4: "丁", c5: "己", c6: "戊"}, str(hm))
    s, ou = c.get(f"/exchanges/{q(unrelated_no)}")
    check("H 无关逗号单仍 posted 且未被任何清单退回",
          s == 200 and ou.get("status") == "posted" and ou.get("refund_list_no") is None, str(ou))
    s, cr = c.post(f"/return-lists/{q(lno)}/confirm", {})
    check("H 重复确认幂等", s == 200 and cr.get("replayed") is True, f"{s} {cr}")
    hm2 = holders(c, [c1, c2, c3, c4, c5, c6])
    check("H 重复确认后全部持有人不变", hm2 == hm, str(hm2))


# ---------------------------------------------------------------------------
# 场景 I：旧库错账审计（列表实际计数 / 详情 / 重复回执 / 只读不改动）
# ---------------------------------------------------------------------------

LEGACY_EXPECTED_STEPS = [
    ("丁", "OLD-K1", "丙"), ("丙", "OLD-K4", "丁"),   # 实际先退 OLD-E3(seq4)
    ("丙", "OLD-K1", "乙"), ("乙", "OLD-K3", "丙"),   # OLD-E2(seq3)
    ("乙", "OLD-K1", "甲"), ("甲", "OLD-K2", "乙"),   # 原单 OLD-E1(seq1)
]


def snapshot_books(c: Client) -> tuple[dict, dict, int]:
    s1, exchanges = c.get("/exchanges")
    s2, cards = c.get("/cards")
    assert s1 == 200 and s2 == 200, (s1, s2)
    return exchanges, cards, len(exchanges)


def scenario_legacy_audit(c: Client) -> None:
    section("场景 I：直接审计旧 SQLite 库中已错退的清单——实际单数/步数、"
            "实际顺序、退回前后持有人；查账与重发不得再次退回或改动后续换卡/现持人")

    s, lists = c.get("/return-lists")
    check("I GET /return-lists -> 200 且非空", s == 200 and isinstance(lists, list) and len(lists) >= 2,
          f"{s} {lists}")
    bad = next((l for l in lists if l.get("status") == "confirmed" and l.get("audit_mismatch")), None)
    check("I 列表中能发现旧库错退清单（audit_mismatch=true）", bad is not None,
          str([{k: l.get(k) for k in ("list_no", "status", "order_count",
                                      "actual_order_count", "audit_mismatch")} for l in lists]))
    if bad is None:
        return
    bad_no = bad["list_no"]
    print(f"  错退清单号：{bad_no}")

    check("I 列表摘要给出【实际退回】3 单、6 步（而非快照 2 单 4 步）",
          bad.get("actual_order_count") == 3 and bad.get("actual_step_count") == 6
          and bad.get("order_count") == 2 and bad.get("step_count") == 4
          and bad.get("snapshot_order_count") == 2 and bad.get("snapshot_step_count") == 4,
          str(bad))
    check("I 列表摘要 actual_order_nos 为实际退单执行序 [OLD-E3, OLD-E2, OLD-E1]",
          bad.get("actual_order_nos") == ["OLD-E3", "OLD-E2", "OLD-E1"], str(bad.get("actual_order_nos")))

    s, detail = c.get(f"/return-lists/{q(bad_no)}")
    check("I GET 错退清单详情 -> 200", s == 200, f"{s} {detail}")
    check("I 详情顶层实际计数 3 单 6 步、audit_mismatch=true",
          detail.get("actual_order_count") == 3 and detail.get("actual_step_count") == 6
          and detail.get("audit_mismatch") is True, str({k: detail.get(k) for k in
          ("actual_order_count", "actual_step_count", "audit_mismatch")}))
    # 快照视图仍是当时开出的旧清单。
    check("I 详情快照视图保留原清单：2 单 4 步，顺序 [逗号单, OLD-E1]",
          detail.get("order_count") == 2 and detail.get("step_count") == 4
          and [o["order_no"] for o in detail.get("orders", [])] == ["OLD-E2,OLD-E3", "OLD-E1"],
          str([o.get("order_no") for o in detail.get("orders", [])]))

    settle = detail.get("actual_settlement") or {}
    check("I 详情含 actual_settlement：旧库无台账 -> reconstructed=true",
          settle.get("reconstructed") is True and settle.get("ledger_persisted") is False
          and settle.get("actual_order_count") == 3 and settle.get("actual_step_count") == 6,
          str({k: settle.get(k) for k in ("reconstructed", "ledger_persisted",
                                           "actual_order_count", "actual_step_count")}))
    actual_tuples = [(st["from_party"], st["card_no"], st["to_party"])
                     for st in settle.get("actual_steps", [])]
    check("I 实际还卡顺序 6 步与旧缺陷当时执行的逆序逐字一致",
          actual_tuples == LEGACY_EXPECTED_STEPS, f"actual={actual_tuples}")
    check("I 每步带 holder_before/holder_after 且与还卡方向一致",
          all(st.get("holder_before") == st["from_party"]
              and st.get("holder_after") == st["to_party"] for st in settle.get("actual_steps", [])),
          str(settle.get("actual_steps")))
    ch = {x["card_no"]: x for x in settle.get("card_holders", [])}
    want_ba = {
        "OLD-K1": ("丁", "甲", "己"),
        "OLD-K2": ("甲", "乙", "乙"),
        "OLD-K3": ("乙", "丙", "丙"),
        "OLD-K4": ("丙", "丁", "丁"),
        "OLD-K5": (None, None, "甲"),
        "OLD-K6": (None, None, "戊"),
    }
    for card, (before, after, now) in want_ba.items():
        entry = ch.get(card)
        if before is None:
            continue  # K5/K6 不在退回链，只核当前值
        ok = entry is not None and entry.get("holder_before_return") == before \
            and entry.get("holder_after_return") == after \
            and entry.get("current_holder_now") == now
        check(f"I {card} 退回前={before} 退回后={after} 当前={now}（审计三者分列）",
              ok, str(entry))
    check("I 审计的 current_holders_now 给出链内卡的【当前】持有人（K1 已被后续换卡带到 己）",
          settle.get("current_holders_now", {}).get("OLD-K1") == "己"
          and settle.get("current_holders_now", {}).get("OLD-K2") == "乙"
          and settle.get("current_holders_now", {}).get("OLD-K3") == "丙"
          and settle.get("current_holders_now", {}).get("OLD-K4") == "丁",
          str(settle.get("current_holders_now")))
    check("I 审计同时保留退回后口径（K1 退回后=甲）与当前口径（K1 现=己），二者分列不混淆",
          ch.get("OLD-K1", {}).get("holder_after_return") == "甲"
          and ch.get("OLD-K1", {}).get("current_holder_now") == "己", str(ch.get("OLD-K1")))
    disc = settle.get("discrepancy") or {}
    check("I 差异：清单列了但实际没退=[OLD-E2,OLD-E3]；实际退了但清单没列=[OLD-E2,OLD-E3]",
          disc.get("listed_but_not_actually_refunded") == ["OLD-E2,OLD-E3"]
          and disc.get("actually_refunded_but_not_listed") == ["OLD-E2", "OLD-E3"]
          and disc.get("scope_mismatch") is True, str(disc))
    actual_orders = {o["order_no"]: o for o in settle.get("actual_orders", [])}
    check("I actual_orders 含三单且均 status=refunded、归属错退清单",
          set(actual_orders) == {"OLD-E1", "OLD-E2", "OLD-E3"}
          and all(o["status"] == "refunded" and o["refund_list_no"] == bad_no
                  for o in actual_orders.values()), str(actual_orders))

    # 只读审计端点。
    s, aud = c.get(f"/return-lists/{q(bad_no)}/settlement")
    aud_tuples = [(st["from_party"], st["card_no"], st["to_party"])
                  for st in aud.get("actual_steps", [])]
    check("I GET /return-lists/{no}/settlement -> 200 且序列与详情审计块一致",
          s == 200 and aud.get("actual_order_count") == 3
          and aud_tuples == LEGACY_EXPECTED_STEPS
          and aud.get("discrepancy", {}).get("actually_refunded_but_not_listed")
          == ["OLD-E2", "OLD-E3"],
          f"{s} {aud.get('actual_steps')}")

    # 查账前账本行快照。
    ex_before, cards_before, n_ex = snapshot_books(c)
    lists_before = json.dumps(lists, ensure_ascii=False, sort_keys=True)
    cc0 = detail.get("confirm_count", 0)

    # 重复确认（重发）错退清单：必须幂等回放，不得再退。
    s, rc = c.post(f"/return-lists/{q(bad_no)}/confirm", {})
    check("I 重复确认旧错退清单 -> 200 replayed=true applied=false",
          s == 200 and rc.get("replayed") is True and rc.get("applied") is False
          and rc.get("scope_changed") is False, f"{s} {rc}")
    rsettle = rc.get("actual_settlement") or {}
    check("I 重复确认回执列出实际退回单/顺序/前后持有人（与详情一致）",
          rsettle.get("actual_order_count") == 3 and rsettle.get("actual_step_count") == 6
          and [(st["from_party"], st["card_no"], st["to_party"])
               for st in rsettle.get("actual_steps", [])] == LEGACY_EXPECTED_STEPS
          and (rc.get("list", {}) or {}).get("confirm_count") == cc0 + 1,
          f"receipt={json.dumps(rc, ensure_ascii=False)[:600]}")

    # 再做若干只读查账请求。
    c.get(f"/return-lists/{q(bad_no)}")
    c.get("/return-lists")
    c.get(f"/return-lists/{q(bad_no)}/settlement")

    ex_after, cards_after, _ = snapshot_books(c)
    check("I 重发+查账后 /exchanges 全量行零变化（未再次退回/改归属）",
          json.dumps(ex_after, ensure_ascii=False, sort_keys=True)
          == json.dumps(ex_before, ensure_ascii=False, sort_keys=True),
          "exchanges changed")
    check("I 重发+查账后 /cards 现持人全量零变化（后续换卡与现持人未被改动）",
          json.dumps(cards_after, ensure_ascii=False, sort_keys=True)
          == json.dumps(cards_before, ensure_ascii=False, sort_keys=True),
          "cards changed")
    s, lists_after = c.get("/return-lists")
    check("I 查账/重发没有新增清单", len(lists_after) == len(lists),
          f"{len(lists_before)} vs {len(lists_after)}")
    s, d2 = c.get(f"/return-lists/{q(bad_no)}")
    check("I confirm_count 恰好 +1（重复请求计数可达，退回只发生一次）",
          s == 200 and d2.get("confirm_count") == cc0 + 1,
          f"cc0={cc0} cc1={d2.get('confirm_count')}")

    # 另一份“另办退回”的干净逗号清单也做一次重复确认，同样不得动账。
    clean = next((l for l in lists if l.get("original_order_no") == "OLD-E2,OLD-E3"
                   and l["list_no"] != bad_no), None)
    check("I 找到旧库中另办退回的干净逗号清单", clean is not None, str(lists))
    if clean:
        cn = clean["list_no"]
        check("I 干净逗号清单摘要：实际 1 单 2 步且无差异",
              clean.get("actual_order_count") == 1 and clean.get("actual_step_count") == 2
              and clean.get("audit_mismatch") is False, str(clean))
        s, cd = c.get(f"/return-lists/{q(cn)}")
        cs = cd.get("actual_settlement") or {}
        check("I 干净清单审计序列为逗号单两条反向步",
              [(st["from_party"], st["card_no"], st["to_party"])
               for st in cs.get("actual_steps", [])]
              == [("丙", "OLD-K1", "乙"), ("乙", "OLD-K3", "丙")], str(cs))
        s, rc2 = c.post(f"/return-lists/{q(cn)}/confirm", {})
        check("I 干净清单重复确认 -> replayed", s == 200 and rc2.get("replayed") is True, f"{s} {rc2}")
        ex2, cards2, _ = snapshot_books(c)
        check("I 干净清单重发后账本行与现持人仍零变化",
              json.dumps(ex2, ensure_ascii=False, sort_keys=True)
              == json.dumps(ex_after, ensure_ascii=False, sort_keys=True)
              and json.dumps(cards2, ensure_ascii=False, sort_keys=True)
              == json.dumps(cards_after, ensure_ascii=False, sort_keys=True),
              "books changed after clean replay")

    # 关键业务状态逐项复核。
    s, all_ex = c.get("/exchanges")
    by_no = {e["order_no"]: e for e in all_ex}
    check("I 后续换卡 OLD-AFTER1/OLD-AFTER2 仍 posted（错退/重发未波及）",
          by_no.get("OLD-AFTER1", {}).get("status") == "posted"
          and by_no.get("OLD-AFTER2", {}).get("status") == "posted", str(by_no))
    hm = holders(c, ["OLD-K1", "OLD-K5", "OLD-K6"])
    check("I 后续换卡形成的现持人保持 K1@己、K5@甲、K6@戊",
          hm == {"OLD-K1": "己", "OLD-K5": "甲", "OLD-K6": "戊"}, str(hm))


# ---------------------------------------------------------------------------
# 文档
# ---------------------------------------------------------------------------

def scenario_docs(c: Client) -> None:
    section("场景 J：/docs 与 OpenAPI 含新审计路径")
    try:
        with urllib.request.urlopen(c.base + "/docs", timeout=10) as resp:
            html = resp.read().decode("utf-8", errors="replace")
            check("GET /docs -> 200 且为 Swagger UI",
                  resp.status == 200 and "swagger" in html.lower(), f"status={resp.status}")
        with urllib.request.urlopen(c.base + "/openapi.json", timeout=10) as resp:
            spec = json.loads(resp.read().decode("utf-8"))
        paths = set(spec.get("paths", {}).keys())
        for path in ("/return-lists", "/return-lists/{list_no}",
                     "/return-lists/{list_no}/confirm",
                     "/return-lists/{list_no}/settlement"):
            check(f"OpenAPI 包含路径 {path}", path in paths, str(sorted(paths)))
    except Exception as exc:  # noqa: BLE001
        check("/docs /openapi 可访问", False, repr(exc))


def run_section(name: str, fn, *args) -> None:
    try:
        fn(*args)
    except Exception as exc:  # noqa: BLE001
        import traceback
        global FAIL
        FAIL += 1
        FAILURES.append(f"{name} 抛出异常 :: {exc!r}")
        print(f"  [ERROR] 场景 {name} 抛出异常：{exc!r}")
        traceback.print_exc()


def main() -> int:
    run = time.strftime("%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
    print(f"任务二实测（逗号范围修复 + 旧库错账审计） RUN={run}")
    client, proc, log_path = start_server()
    try:
        scenario_root_cause()
        scenario_docs(client)
        run_section("F 逗号叙事", scenario_comma_narrative, client, run)
        run_section("G 同笔数替换", scenario_same_count_swap, client, run)
        run_section("H 无关逗号单", scenario_unrelated_comma, client, run)
        run_section("I 旧库错账审计", scenario_legacy_audit, client)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    print("\n" + "#" * 78)
    print(f"任务二实测结果：{PASS} 项通过，{FAIL} 项失败")
    if FAIL:
        print("失败项：")
        for item in FAILURES:
            print("  - " + item)
        if log_path is not None:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            print("\n--- uvicorn 日志尾部 ---")
            print("\n".join(lines[-40:]))
        return 1
    print("全部断言通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
