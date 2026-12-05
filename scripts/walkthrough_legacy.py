#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对已启动的服务做“旧库错账”查账走查（纯标准库，只发 GET 与一次重复确认）。

默认连接 http://127.0.0.1:8000（即 docker compose up 后的 /docs 同源服务，
且 DB_PATH 指向随仓的 data/cards.db 旧库）。

用法：
    python3 scripts/walkthrough_legacy.py
    BASE_URL=http://127.0.0.1:8000 python3 scripts/walkthrough_legacy.py

它会：
  1. 列出全部退回清单的“快照口径 vs 实际退回口径”计数；
  2. 找到 audit_mismatch=true 的旧错退清单，打印详情快照与 actual_settlement
     （实际退回单、当时还卡顺序、各卡退回前后/当前持有人、差异）；
  3. 对该清单发一次重复确认，打印幂等回执；
  4. 对比查账/重发前后 /exchanges 与 /cards 全量 JSON，证明零改动；
  5. 检查 /docs 可达。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def call(method: str, path: str, body=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode("utf-8")
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8", errors="replace"))


def q(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


def main() -> int:
    st, health = call("GET", "/health")
    if st != 200:
        print(f"服务不可用：/health={st} {health}。请先 `docker compose up --build` 或启动 uvicorn。")
        return 1
    print(f"连接 {BASE}（/health 正常）\n")

    st, lists = call("GET", "/return-lists")
    print("=" * 84)
    print("1) GET /return-lists —— 快照口径 vs 实际退回口径")
    print("=" * 84)
    for l in lists:
        flag = "  <== 旧库错退" if l.get("audit_mismatch") else ""
        print(f"  {l['list_no']}  status={l['status']:<9} 原单={l['original_order_no']}{flag}")
        print(f"    快照 {l['order_count']}单/{l['step_count']}步 | "
              f"实际 {l['actual_order_count']}单/{l['actual_step_count']}步 | "
              f"confirm_count={l['confirm_count']}")
        print(f"    实际退单(执行序): {l.get('actual_order_nos')}")

    bad = next((l for l in lists if l.get("audit_mismatch") and l.get("status") == "confirmed"), None)
    if bad is None:
        print("\n未发现 audit_mismatch=true 的已确认错退清单。"
              "若要演示旧库错账，可先运行 python3 scripts/build_legacy_fixture.py "
              "并用其生成的库启动服务。")
        return 2
    bad_no = bad["list_no"]
    print(f"\n选定旧库错退清单：{bad_no}")

    st, detail = call("GET", f"/return-lists/{q(bad_no)}")
    print("\n" + "=" * 84)
    print("2) GET 详情 —— 开单快照（当时清单列了什么）")
    print("=" * 84)
    for o in detail["orders"]:
        print(f"  批次{o['position']} [{o['kind_label']}] {o['order_no']}")
        for s in o["steps"]:
            print(f"      第{s['step_no']}步  {s['instruction']}")

    s = detail.get("actual_settlement") or {}
    print("\n" + "=" * 84)
    print("3) actual_settlement —— 实际退回单 / 当时还卡顺序 / 各卡退回前后持有人")
    print("=" * 84)
    print(f"  reconstructed={s.get('reconstructed')} ledger_persisted={s.get('ledger_persisted')}")
    print(f"  实际退回单: {[o['order_no'] for o in s.get('actual_orders', [])]}")
    for stp in s.get("actual_steps", []):
        print(f"    第{stp['step_no']:>2}步 [{stp['order_no']}] "
              f"{stp['holder_before']} 把 {stp['card_no']} 还给 {stp['holder_after']}")
    print("  各卡持有人变迁：")
    for ch in s.get("card_holders", []):
        print(f"    {ch['card_no']}: 退回前={ch['holder_before_return']}  "
              f"退回后={ch['holder_after_return']}  当前={ch.get('current_holder_now')}")
    print(f"  差异: {json.dumps(s.get('discrepancy'), ensure_ascii=False)}")

    _, ex_before = call("GET", "/exchanges")
    _, cards_before = call("GET", "/cards")
    books_before = (json.dumps(ex_before, sort_keys=True, ensure_ascii=False),
                    json.dumps(cards_before, sort_keys=True, ensure_ascii=False))

    print("\n" + "=" * 84)
    print("4) POST 重复确认同一旧错退清单（重发回执）")
    print("=" * 84)
    st, rc = call("POST", f"/return-lists/{q(bad_no)}/confirm", {})
    print(f"  HTTP {st} scope_changed={rc.get('scope_changed')} applied={rc.get('applied')} "
          f"replayed={rc.get('replayed')}")
    print(f"  message: {rc.get('message')}")
    rs = rc.get("actual_settlement") or {}
    print(f"  回执实际口径: {rs.get('actual_order_count')} 单 / {rs.get('actual_step_count')} 步")
    print(f"  回执内 confirm_count = {(rc.get('list') or {}).get('confirm_count')}")

    st, aud = call("GET", f"/return-lists/{q(bad_no)}/settlement")
    print(f"\n5) GET .../settlement -> HTTP {st}，"
          f"实际 {aud.get('actual_order_count')} 单 / {aud.get('actual_step_count')} 步")

    _, ex_after = call("GET", "/exchanges")
    _, cards_after = call("GET", "/cards")
    books_after = (json.dumps(ex_after, sort_keys=True, ensure_ascii=False),
                   json.dumps(cards_after, sort_keys=True, ensure_ascii=False))
    print("\n" + "=" * 84)
    print("6) 查账 + 重发后零改动核对")
    print("=" * 84)
    print(f"  /exchanges 全量零变化: {books_before[0] == books_after[0]}")
    print(f"  /cards     全量零变化: {books_before[1] == books_after[1]}")

    try:
        with urllib.request.urlopen(BASE + "/docs", timeout=10) as r:
            html = r.read().decode("utf-8", errors="replace")
        print(f"\n7) GET /docs -> {r.status}，Swagger UI: {'swagger' in html.lower()}")
    except Exception as exc:  # noqa: BLE001
        print(f"\n7) GET /docs 失败：{exc!r}")
    print("\nWALKTHROUGH DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
