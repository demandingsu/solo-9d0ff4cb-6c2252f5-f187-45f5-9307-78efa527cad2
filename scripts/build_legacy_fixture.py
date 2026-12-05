#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构造“旧 SQLite 库错账”演示/测试库（无需 Docker、无需起服务）。

背景
----
修复前的确认接口用 ``",".join(单号)`` 做范围指纹。当换卡单号本身含逗号时，
不同的应退单号集合可能拼出同一指纹（例如快照集合 ``{"OLD-E1",
"OLD-E2,OLD-E3"}`` 与确认时集合 ``{"OLD-E1","OLD-E2","OLD-E3"}`` 的逗号串
都是 ``OLD-E1,OLD-E2,OLD-E3``），旧清单于是被误判为“范围未变”并按最新
闭包入账，退了清单快照里没有的单。

本脚本直接按**旧缺陷实际造成的账态**写库（表结构沿用 app.db.SCHEMA，
``return_actual_steps`` 台账故意留空，模拟旧库没有该表数据）：

- ``RL-LEGACY-BAD-0001``：错退清单。快照只列 ``OLD-E1`` 与带逗号的
  ``OLD-E2,OLD-E3``（2 单 4 步）；但 ``exchanges.refund_list_no`` 显示它
  实际退回了 ``OLD-E1 / OLD-E2 / OLD-E3``（3 单 6 步，含两张清单未列的
  拆开单号）。其原带逗号单此前已被另一份清单 ``RL-LEGACY-COMMA-0001`` 退回。
- ``RL-LEGACY-COMMA-0001``：另办的退回，快照与实际一致（1 单 2 步）。
- ``OLD-AFTER1/OLD-AFTER2``：错退之后才登记的后续换卡，仍 ``posted``，
  当前持有人反映这两手——查账与重复确认绝不能改动它们。

用法：
    python3 scripts/build_legacy_fixture.py [db_path] [--rebuild]

默认路径 ``data/legacy_wrong.db``（相对仓库根）。测试可 import
``build_legacy_db(path)`` 在临时目录建库。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import init_db  # noqa: E402

L_BAD = "RL-LEGACY-BAD-0001"
L_COMMA = "RL-LEGACY-COMMA-0001"
TS = "2026-12-05 12:00:00"
TS_REFUND = "2026-12-05 12:30:00"
TS_AFTER = "2026-12-05 13:00:00"

CARDS = [
    ("OLD-K1", "甲", "己"),
    ("OLD-K2", "乙", "乙"),
    ("OLD-K3", "丙", "丙"),
    ("OLD-K4", "丁", "丁"),
    ("OLD-K5", "戊", "甲"),
    ("OLD-K6", "己", "戊"),
]

# order_no, seq, party_a, card_a, party_b, card_b, status, refund_list_no, refunded_at
EXCHANGES = [
    ("OLD-E1", 1, "甲", "OLD-K1", "乙", "OLD-K2", "refunded", L_BAD, TS_REFUND),
    ("OLD-E2,OLD-E3", 2, "乙", "OLD-K1", "丙", "OLD-K3", "refunded", L_COMMA, TS_REFUND),
    ("OLD-E2", 3, "乙", "OLD-K1", "丙", "OLD-K3", "refunded", L_BAD, TS_REFUND),
    ("OLD-E3", 4, "丙", "OLD-K1", "丁", "OLD-K4", "refunded", L_BAD, TS_REFUND),
    ("OLD-AFTER1", 5, "甲", "OLD-K1", "戊", "OLD-K5", "posted", None, None),
    ("OLD-AFTER2", 6, "戊", "OLD-K1", "己", "OLD-K6", "posted", None, None),
]

# 错退清单 L_BAD 的开单快照（旧指纹格式，故意保留逗号碰撞串）。
BAD_ITEMS = [
    # list_no, order_no, kind, seq, position
    (L_BAD, "OLD-E2,OLD-E3", "implicated", 2, 1),
    (L_BAD, "OLD-E1", "original", 1, 2),
]
BAD_STEPS = [
    # step_no, order_no, from_party, card_no, to_party, instruction
    (1, "OLD-E2,OLD-E3", "丙", "OLD-K1", "乙", "丙 把 OLD-K1 还给 乙"),
    (2, "OLD-E2,OLD-E3", "乙", "OLD-K3", "丙", "乙 把 OLD-K3 还给 丙"),
    (3, "OLD-E1", "乙", "OLD-K1", "甲", "乙 把 OLD-K1 还给 甲"),
    (4, "OLD-E1", "甲", "OLD-K2", "乙", "甲 把 OLD-K2 还给 乙"),
]
BAD_PROJECTION = (
    '{"current_holders": {"OLD-K1": "丙", "OLD-K2": "甲", "OLD-K3": "乙"},'
    ' "result_holders": {"OLD-K1": "甲", "OLD-K2": "乙", "OLD-K3": "丙"}}'
)

COMMA_ITEMS = [(L_COMMA, "OLD-E2,OLD-E3", "original", 2, 1)]
COMMA_STEPS = [
    (1, "OLD-E2,OLD-E3", "丙", "OLD-K1", "乙", "丙 把 OLD-K1 还给 乙"),
    (2, "OLD-E2,OLD-E3", "乙", "OLD-K3", "丙", "乙 把 OLD-K3 还给 丙"),
]
COMMA_PROJECTION = (
    '{"current_holders": {"OLD-K1": "丙", "OLD-K3": "乙"},'
    ' "result_holders": {"OLD-K1": "乙", "OLD-K3": "丙"}}'
)


def build_legacy_db(db_path: str | Path, *, rebuild: bool = True) -> Path:
    """在 ``db_path`` 生成旧库错账样例，返回路径。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if rebuild and path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(path) + suffix)
            if p.exists():
                p.unlink()

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        init_db(conn)  # 幂等建表（含新 return_actual_steps，留空模拟旧库）

        conn.execute("PRAGMA foreign_keys=ON")
        conn.executemany(
            "INSERT INTO cards(card_no, initial_holder, current_holder, created_at) "
            "VALUES (?, ?, ?, ?)",
            [(c, ih, ch, TS) for c, ih, ch in CARDS],
        )
        conn.executemany(
            """
            INSERT INTO exchanges(order_no, seq, party_a, card_a, party_b, card_b,
                                  status, refund_list_no, refunded_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(*e, TS) for e in EXCHANGES],
        )

        conn.execute(
            """
            INSERT INTO return_lists(list_no, original_order_no, status, scope_key,
                                     projection_json, derived_from, superseded_by,
                                     confirm_count, created_at, applied_at)
            VALUES (?, 'OLD-E1', 'confirmed', 'OLD-E1,OLD-E2,OLD-E3',
                    ?, NULL, NULL, 1, ?, ?)
            """,
            (L_BAD, BAD_PROJECTION, TS, TS_REFUND),
        )
        conn.execute(
            """
            INSERT INTO return_lists(list_no, original_order_no, status, scope_key,
                                     projection_json, derived_from, superseded_by,
                                     confirm_count, created_at, applied_at)
            VALUES (?, 'OLD-E2,OLD-E3', 'confirmed', 'OLD-E2,OLD-E3',
                    ?, NULL, NULL, 1, ?, ?)
            """,
            (L_COMMA, COMMA_PROJECTION, TS, TS_REFUND),
        )

        conn.executemany(
            "INSERT INTO return_items(list_no, order_no, kind, seq, position) "
            "VALUES (?, ?, ?, ?, ?)",
            BAD_ITEMS + COMMA_ITEMS,
        )
        conn.executemany(
            "INSERT INTO return_steps(list_no, step_no, order_no, from_party, card_no, "
            "to_party, instruction) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(L_BAD, *s) for s in BAD_STEPS] + [(L_COMMA, *s) for s in COMMA_STEPS],
        )
        # 注意：故意不写 return_actual_steps —— 旧库没有实际台账，审计必须重建。
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="构造旧 SQLite 库错账演示数据")
    default_db = ROOT / "data" / "legacy_wrong.db"
    parser.add_argument("db_path", nargs="?", default=str(default_db),
                        help=f"数据库路径（默认 {default_db}）")
    parser.add_argument("--keep", action="store_true",
                        help="目标库已存在时不重建（默认覆盖重建）")
    args = parser.parse_args()

    path = build_legacy_db(args.db_path, rebuild=not args.keep)
    print(f"旧库错账样例已生成：{path}")
    print(f"  错退清单 {L_BAD}: 快照 2 单 4 步；实际退回 3 单 6 步（含未列的 OLD-E2/OLD-E3）")
    print(f"  另办退回 {L_COMMA}: 快照=实际 1 单 2 步")
    print("  后续换卡 OLD-AFTER1/OLD-AFTER2 保持 posted，现持人已含其后手")
    print("启动修复后的服务即可在 /docs 查看：GET /return-lists、"
          "GET /return-lists/%s、GET /return-lists/%s/settlement、"
          "POST /return-lists/%s/confirm（重复确认）" % (L_BAD, L_BAD, L_BAD))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
