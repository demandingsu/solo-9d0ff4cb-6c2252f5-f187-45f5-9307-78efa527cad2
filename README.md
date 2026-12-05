# 集卡换卡退回系统（FastAPI + SQLite + Docker Compose）

一张卡可能已经连换好几手；当有人要退某一笔换卡时，系统凭**原单号**生成退回清单，
把两张卡“在该单之后办成且尚未退”的换卡单全部牵连进来，按**从新到旧、能实际还卡**
的顺序写清“谁把哪张卡还给谁”。清单开出后换卡照常登记；确认时若**应退单号集合**
已变（哪怕待退笔数相同、或单号本身带逗号触发旧指纹碰撞），会返回一份新清单且
本次不入账；若只有无关新换卡，则照常确认。确认在一个事务内更新整份清单涉及
全部持卡人，重复确认只回放实际台账、只退一次。

> 本轮修复（2026-12-05）：旧确认接口用 `",".join(单号)` 做范围指纹，**换卡单号
> 含逗号时不同集合可能拼出同一指纹**（如 `{"E1","E2,E3"}` 与 `{"E1","E2","E3"}`
> 的指纹都是 `E1,E2,E3`），导致旧清单被误判“范围未变”、账上退了清单没列的单。
> 现已改为**快照单号集合 vs 重算闭包集合的精确比对** + 无歧义规范指纹，并新增
> **实际退回台账与旧库错账审计**：列表给出实际退回单数/步数，详情与重复确认回执
> 列出实际退回单、当时还卡顺序、各卡退回前后持有人；查账与重发只读回放，绝不
> 再次退回或改动后续换卡及现持人。随仓 `data/cards.db` 即按旧缺陷真实产出的
> 错账原库（见 `实测报告.md` 与 `tests/evidence/`）。

## 一、快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build
```

启动后：

- Swagger 交互文档（演示入口）：<http://localhost:8000/docs>
- OpenAPI：<http://localhost:8000/openapi.json>
- 健康检查：<http://localhost:8000/health>

`docker-compose.yml` 把宿主机 **`./data` 绑定挂载到容器 `/data`**，`DB_PATH=/data/cards.db`：
因此启动时**直接使用仓库里的原 SQLite 库 `data/cards.db`**（其中已有旧版本逗号
缺陷造成的错退清单 `RL-20261205214911-A02BE4` 等），升级后的代码只做幂等建表/
补表（新增 `return_actual_steps` 台账），不删数据、不改旧账。容器重建不丢数据；
想从空库演示可先 `rm -f data/cards.db data/cards.db-wal data/cards.db-shm` 再
`docker compose up --build`（应用会自动建表）。

在宿主机（仅需 Python 标准库）对已启动服务做旧库错账查账走查：

```bash
python3 scripts/walkthrough_legacy.py            # 默认 http://127.0.0.1:8000
```

它会打印列表的“快照口径 vs 实际退回口径”、错退清单的实际单/顺序/前后持有人、
重复确认回执，并核对查账与重发前后 `/exchanges`、`/cards` 全量零变化。

想在任意位置（或 CI）再造一份确定性的旧库错账样例：

```bash
python3 scripts/build_legacy_fixture.py /tmp/legacy.db   # 含 RL-LEGACY-BAD-0001
```

想在 `/docs` 里另外看“多手退回”的全新干净样例，可在宿主机另一个终端执行
（脚本只走 HTTP，用 Python 标准库即可）：

```bash
python3 scripts/seed_demo.py            # 默认连 http://127.0.0.1:8000
```

> 注意：镜像只打包 `app/`（`scripts/`、`tests/`、`*.md` 均在 `.dockerignore` 中），
> 所以 `scripts/*.py` 一律在**宿主机**运行；它们通过映射出的 8000 端口访问容器内
> 服务。`seed_demo.py` 会造好 `DEMO-E1/E2/E3` 三手链并开出退回清单，然后在 `/docs`
> 中对该清单点 `POST /return-lists/{list_no}/confirm` 即可演示确认与重复确认。

## 二、本地裸跑（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或 make run（带 --reload）
```

数据库路径由环境变量 `DB_PATH` 控制，默认 `./data/cards.db`。仓库已带
`data/cards.db` 旧库错账原件，因此裸跑（与 Dockerfile CMD 相同的命令）也会
**直接打开原库**并幂等补表：

```bash
python3 -m pip install -r requirements.txt
DB_PATH=/workspace/data/cards.db python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或 make run（默认即 ./data/cards.db；带 --reload）
```

## 三、端到端实测

```bash
# 方式 1：脚本自动拉起 uvicorn + 临时 SQLite，跑完即弃（仅需 fastapi/uvicorn 已安装）
python3 tests/e2e_check.py          # 首轮基线 93 项断言（回归）

# 任务二新增 115 项：逗号范围误判（F）、同笔数换单（G）、无关逗号单（H）、
# 旧库错账审计与零改动幂等（I）、/docs 与新审计路径（J）；自启时会先用
# scripts/build_legacy_fixture.py 在临时目录构造旧库错账再启动
python3 tests/e2e_task2.py

# 方式 2：against 已启动的服务（Docker Compose 起来后；DB 为 data/cards.db 旧库）
BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_check.py
BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_task2.py

# 或：make test / make test-task2 / make test-against-compose / make test-task2-against-compose
```

两套脚本合计 **208 项断言全部通过**（最终日志见 `tests/evidence/`）。覆盖：多手退回、
确认前再换卡导致范围扩大出新清单且不入账、**带逗号单号的指纹碰撞误判修复**、
**待退笔数相同但单号变化仍出新清单**、无关换卡不影响确认、重复确认幂等、核对失败/
重复约束、6 单分支交织链的还卡顺序、**旧库错退清单的实际计数/实际顺序/前后持有人
审计与重发零改动**、`/docs` 可达。实测结果与逐项证据见 [`实测报告.md`](./实测报告.md)。

## 四、API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/cards` | 登记卡号 `card_no` 与初始持有人 `initial_holder` |
| GET | `/cards` | 列出卡（可 `?holder=姓名` 过滤） |
| GET | `/cards/{card_no}` | 卡当前持有人 + 全部换卡历史 |
| POST | `/exchanges` | 登记换卡单 `{order_no?, party_a, card_a, party_b, card_b}`；按双方**现持**卡号核对，通过才入账并交换持有人 |
| GET | `/exchanges` | 换卡单列表（可 `?status=posted|refunded`） |
| GET | `/exchanges/{order_no}` | 查单笔换卡单 |
| POST | `/return-lists` | `{original_order_no}` 凭原单开退回清单（闭包 + 逆序还卡步骤） |
| GET | `/return-lists` | 清单摘要；除快照 `order_count/step_count` 外，新增实际口径 `actual_order_count/actual_step_count/actual_order_nos/audit_mismatch`（旧库错退清单也能看出实际退了几笔几步） |
| GET | `/return-lists/{list_no}` | 清单完整内容：批次（原单/受牵连）与逐步还卡指令（开单快照）；已确认清单额外带 `actual_settlement`：实际退回单、实际还卡顺序（每步 `holder_before/holder_after`）、各卡退回前后与当前持有人、快照-实际差异 |
| GET | `/return-lists/{list_no}/settlement` | 只读查账台账：同上 `actual_settlement`（旧库无台账时按 `exchanges.refund_list_no` 确定性重建，`reconstructed=true`）；不写任何数据 |
| POST | `/return-lists/{list_no}/confirm` | 确认：**快照单号集合 vs 最新闭包集合精确比对**——不同（含逗号碰撞、同笔数换成员）→ 返回新清单、`scope_changed=true`、`scope_change{added,removed,same_count}`、不入账；未变 → 事务内原子退回并写 `return_actual_steps` 台账；已确认 → 幂等回放（回执带 `actual_settlement`），旧错退清单重复确认也只回放、不动账 |

错误响应统一为：

```json
{"ok": false, "error": {"message": "中文原因", "details": { ... }}}
```

常见状态码：`400` 参数/同人同卡/未登记卡；`404` 单号或卡号不存在；
`409` 现持核对不符、卡号/单号重复、原单已退、确认已被取代的旧清单。

## 五、业务算法（与需求逐条对应）

1. **登记与核对入账**：`cards` 表保存卡号、初始持有人、当前持有人。
   `POST /exchanges` 在 `BEGIN IMMEDIATE` 写事务内校验
   `cards.current_holder[card_a] == party_a` 且 `...[card_b] == party_b`，
   任一不符返回 `409 holder_mismatches`（含申报值与实际持有人），不写任何数据；
   通过后插入 `exchanges`（全局单调 `seq`）并在同一事务交换两张卡的持有人。
2. **退回闭包**：从原单出发 BFS；对闭包内每一笔单的两张卡，拉入所有
   `seq` 更晚、`status='posted'` 的涉卡换卡单，递归至不动点。
   已 `refunded` 的单不重复拉入（其效果已由早先确认回滚）。
3. **还卡顺序**：闭包内订单按 `seq` 降序（最新办成的先退），每笔生成两条反向指令
   （`party_b 把 card_a 还给 party_a`、`party_a 把 card_b 还给 party_b`）。
   开清单时用一份持有人推演逐步骤校验“还卡人此刻确持该卡”，从数学上保证顺序可执行；
   确认执行时在事务内再核对一次。
4. **清单快照与范围比对（本轮修复逗号误判）**：清单、批次项、步骤、开单时的持有人推演全部落库；
   范围指纹 `scope_key` 改用带 `v2:` 前缀的规范 JSON 数组（`canonical_scope_key`，
   对含逗号/任意字符的单号集合无歧义单射）。确认时在同一写事务内重算闭包，并以
   `return_items` 快照单号集合与最新闭包单号集合做**精确集合相等**比对（不再比较
   旧的逗号拼接串）：
   - 集合不同（新增/少单/替换，**笔数相同也算变化**；逗号单号碰撞同样被集合比对
     识破）→ 生成新 `draft` 清单（`derived_from` 指向旧单），旧单置 `superseded`
     并记 `superseded_by`，响应带 `scope_change.added_order_nos/removed_order_nos/
     same_count`，提交返回 `scope_changed=true` 的新清单；**不更新任何持卡人、
     不标记任何换卡单**。
   - 集合相同 → 逐步核对并更新全部涉卡持卡人、把闭包内换卡单置 `refunded`
     并写 `refund_list_no/refunded_at`、清单置 `confirmed`，同时向
     `return_actual_steps` 写入每步**实际执行**的退回前/后持有人与指令，一次提交。
5. **无关新换卡**：若新单两张卡都不在闭包可达范围，重算闭包单号集合不变，确认照常；
   该新单早已入账，确认退回不会触碰它（即便其单号含逗号）。
6. **幂等与旧库错账审计（本轮新增）**：对 `confirmed` 清单再次 confirm，只累加
   `confirm_count` 并回放原清单与 `actual_settlement`，不执行任何更新；并发双确认由
   SQLite 写锁 + 状态/现持校验保证恰好一次。对旧库中已被逗号缺陷错退的清单
   （快照 `return_items/return_steps` 与 `exchanges.refund_list_no` 实际归属不一致、
   且无 `return_actual_steps`），`build_settlement` 以实际归属单为事实、按同一逆序
   规则重建“实际退回单 + 当时还卡顺序 + 每步/每卡退回前后持有人”，并输出
   `discrepancy`（清单列了没退 / 退了没列）；`GET /settlement`、详情与重复确认回执
   共用该只读视图。查账与重发前后 `/exchanges`、`/cards` 全量一致（208 项实测含
   全量 JSON 零变化断言），后续换卡（如样例 `OLD-AFTER1/2`）与现持人不受影响。

## 六、目录结构

```
app/
  main.py      # FastAPI 路由与应用装配（含 /return-lists/{no}/settlement）
  db.py        # SQLite 连接、WAL、建表 schema（含 return_actual_steps 台账）
  schemas.py   # Pydantic 请求模型与清洗（单号允许含逗号，不做字符限制）
  domain.py    # 核对入账、闭包、还卡计划、集合比对确认/幂等、实际台账与旧库重建审计
tests/
  e2e_check.py     # 首轮 93 项端到端断言（回归，自启服务或 BASE_URL）
  e2e_task2.py     # 本轮 115 项断言：逗号误判/同笔数换单/无关单/旧库错账审计
  evidence/        # 本轮真实运行日志与基线缺陷复现日志
scripts/
  seed_demo.py              # 给 /docs 手工演示灌三手链干净样例（走 HTTP）
  build_legacy_fixture.py   # 构造确定性“旧库错账”SQLite 样例（可 import build_legacy_db）
  walkthrough_legacy.py     # 对运行中的服务做旧库查账/重发零改动走查（纯标准库）
data/
  cards.db         # 随仓“原 SQLite 库”：旧逗号缺陷真实产出的错账库（compose 绑定挂载）
docker-compose.yml  # ./data:/data 绑定挂载，DB_PATH=/data/cards.db
Dockerfile
requirements.txt
Makefile
实测报告.md
```
