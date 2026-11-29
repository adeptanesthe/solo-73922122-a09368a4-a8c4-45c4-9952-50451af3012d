# Rollup 提现演练台

离线演练「rollup 提现等满 5 个 L1 块后能否付款」这一流程。操作员手工推进合成 L1
块高、按顺序追加批次并模拟付款；所有进度、挑战、回执与操作日志都落在 SQLite，
容器重启后继续演练。不连接任何链、不发起真实交易。

> 结论先行：**是的，满 5 个 L1 块后才可以付。** 每批在「追加时的高度 + 5」到期，
> 到期前可提挑战；挑战待决时本批及后续批次即使到期也暂停付款；挑战驳回按原期限，
> 挑战成立则从该批截断，撤下的提现可重报且等待期重新起算。

## 启动

```bash
docker compose up --build      # http://127.0.0.1:8000
```

数据在命名卷 `drill-data`（`/data/drill.sqlite3`）中，`docker compose down` 会保留；
需要清空时 `docker compose down -v`。

本机不装 Docker 也可直接跑（Python 3.11）：

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app.py        # http://127.0.0.1:5000，库文件 data/drill.sqlite3
```

```bash
python -m unittest discover -s tests -v   # 43 个用例：域逻辑 + HTTP（含垫款专项）
```

## 规则与实现

| 要求 | 实现 |
| --- | --- |
| 满 5 个 L1 块后付款 | `drill.WITHDRAWAL_DELAY = 5`；到期高度 = 批次追加时的链高 + 5，`pay` 要求 `chain_height >= due_height` |
| 离线演练页 + SQLite | Flask 单页 + 短连接 SQLite（WAL、`synchronous=FULL`）；所有写操作在 `BEGIN IMMEDIATE` 事务中完成 |
| 操作员推进合成块高 | `POST /api/chain/advance`（页面「推进」按钮）；高度只增不减，回退会被拒绝 |
| 按顺序追加编号唯一批次 | `batches.id` 自增主键；每批一条提现 |
| 录入提现号、收款地址、正整数最小单位金额 | 提现号 `[A-Za-z0-9][A-Za-z0-9._:-]{0,63}`；地址 `0x` + 40 位十六进制；金额按十进制字符串存 `TEXT`，校验 `> 0` 且 `< 2^256`，拒绝小数、科学计数、负数、0 |
| 有效批次中提现号不重复 | 部分唯一索引 `ux_withdrawals_live_id ON withdrawals(withdrawal_id) WHERE live = 1`，应用层再加一次检查 |
| 到期前可提挑战 | `open_challenge` 要求当前高度 `< due`，且同一批最多一个待决挑战 |
| 挑战待决时本批和后续批次暂停 | 付款前检查是否存在 `batch_id <= 本批` 的待决挑战；快照里逐批计算 `paused` |
| 驳回后按原期限 | 只改挑战状态，不动批次高度/到期 |
| 成立则从该批截断、可重报、等待期重算 | 该批及以后 `status='truncated'`，未付提现 `live=0`（离开唯一命名空间，可重报）；重报生成新批次，到期 = 新批高度 + 5 |
| 只放行已到期且未暂停的提现 | `payable = active && chain >= due && 无本批或更早待决挑战 && 有未付有效提现`；页面只列出 payable |
| 付款核对网页批次号，旧批次退回、账面照旧 | 付款请求必须带 `seen_batch`（页面渲染时的批次号）；与请求批次不一致、或该批已截断/不存在 → `409 stale_batch`，事务不写任何行 |
| 同一提现号只付一次，重送返回原回执 | `receipts` 以提现号查询；重复成功请求返回首张回执（同 `txid`）；已付款提现号保持 `live=1`，不能重新入批 |
| 挑战期内可垫付（垫款先付原收款人） | `POST /api/advances`；仅对**有效、未暂停且尚未到期**批次的未付提现开放；垫款金额为代币最小单位正整数且**严格低于提现额**；数据落新表 `advances`（提现号唯一） |
| 同一提现号只垫付一次，重送返回原凭据 | `advances.withdrawal_id` 唯一；重发原请求直接返回原垫付行（同 `adv-` 凭据），不写新行 |
| 截断后已付垫款保留 | 截断只改 `batches`/`withdrawals`，不删 `advances`；垫款台账在批次截断后仍可见，状态转「等重报」 |
| 同号重报沿用原收款地址与提现额 | 手工追加与样例导入都过 `_check_rereport_matches_advance`；与垫付时的 `original_address`/`original_amount` 不符即抛 `rereport_mismatch`，整次请求/整次导入回滚，账面照旧 |
| 重报仍按原规则等待 | 重报生成新批次，到期高度 = 新批高度 + 5，未到期付款仍 `not_due` |
| 放行时全额结给垫付方 | `pay` 查到垫款后，回执 `address` 写**垫付方地址**、金额仍为提现全额；回执带 `advance_repay=true`，待付款区与回执表都显示实际收款地址 |
| 网页区分垫款三态 | 垫款台账与批次总览显示 `awaiting_rereport`（等重报）/`pending`（待回款）/`repaid`（已回款） |
| 重启后继续 | 全部状态在 SQLite（含 `advances` 表）；`create_app()` 启动即建表/迁移（老库自动补 `advances`），WAL 持久化 |
| Docker Compose | `Dockerfile`（非 root 用户、healthcheck）+ `docker-compose.yml`（命名卷、8000 端口） |
| 网页可载入的样例 | 「载入内置样例」调用 `POST /api/samples/load`，读取 `samples/sample_batches.json`（从高度 0 开始）；也可 `POST` 一个 `{"sample": "<json 数组>"}` 载入自定义样例。导入是原子的，且样例起始高度不得低于当前高度 |

### 垫款（advance）流程

- **何时能垫付**：批次有效（未截断）、本批及更早无待决挑战（未暂停）、链上高度仍低于
  到期高度，且提现尚未付款。页面「垫付」表单只列出满足条件的提现；接口直调同样受这些约束，
  失败码分别为 `batch_not_active` / `challenge_pending` / `advance_too_late` /
  `already_paid` / `not_found`。
- **金额**：代币最小单位正整数，且必须**严格小于**该笔提现额（`advance_amount_too_large`）。
  垫付方地址走与收款地址相同的 `0x` + 40 位十六进制校验。
- **幂等**：同一提现号最多一条垫款（`advances.withdrawal_id` 唯一）。重发原请求返回同一
  `adv-` 凭据，不新增行；即使重发时改了地址/金额，也只回原凭据。
- **截断与重报**：挑战成立截断批次时，`advances` 行保留，台账状态由「待回款」转「等重报」。
  该提现号重报时，手工追加和样例导入都会核对**垫付时的原收款地址与原提现额**，任一不符即
  返回 `409 rereport_mismatch` 并整次回滚（样例导入是单事务，连前面已校验的条目也不落库）。
  重报生成新批次，等待期重新起算（新高度 + 5），未到期付款仍被 `not_due` 拒绝。
- **回款**：重报批次到期、按正常规则模拟付款时，若该提现号有垫款，提现**全额**结给垫付方
  地址（原收款人已由垫款覆盖），回执 `address` 即实际收款地址，并带 `advance_repay=true`；
  台账状态转「已回款」。无垫款的提现行为不变，仍结给原收款人。
- **三态**：`awaiting_rereport` 等重报（原批次已截断、暂无有效批次）、`pending` 待回款
  （有有效批次、等待到期付款）、`repaid` 已回款（已有回执）。

### 其他行为

- **挑战待决时不能付款，但可以继续推进高度、追加批次。** 挑战的截止判断按提议时刻；
  驳回后即使在挑战期间已到期，也直接按原到期高度放行。
- **截断只影响未付款项。** 已付款的提现记录保留（明细行变灰、标「已付款」），
  它所在的批次若在被截断范围内仍会标为截断；其回执永久保留，且该提现号不能再入批。
- **存在待决挑战的批次不能再提挑战**，已截断批次也不能再挑战。
- **高度推进不倒退**，避免把已完成等待期的批次“退回”未到期。
- 金额全链路用十进制字符串/大整数处理，前端不做浮点运算。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练页 |
| GET | `/api/state` | 完整快照（高度、批次、挑战、回执、日志） |
| POST | `/api/chain/advance` | `{"height": 12}` |
| POST | `/api/batches` | `{"withdrawal_id": "...", "address": "0x...", "amount": "1000"}` |
| POST | `/api/challenges` | `{"batch_id": 1, "reason": "..."}` |
| POST | `/api/challenges/<id>/resolve` | `{"verdict": "upheld"\|"rejected"}` |
| POST | `/api/pay` | `{"batch_id": 1, "withdrawal_id": "...", "seen_batch": 1}` |
| POST | `/api/advances` | `{"batch_id": 1, "withdrawal_id": "...", "advance_address": "0x...", "advance_amount": "400"}`；挑战期垫付，重送返回原凭据 |
| POST | `/api/samples/load` | `{}` 用内置样例，或 `{"sample": "<json 数组>"}` |
| GET | `/api/sample` | 内置样例 JSON |
| GET | `/healthz` | 存活检查 |

页面表单走 `/actions/*`，POST 后 302 回首页并显示 flash；错误渲染为 HTML。
接口错误统一 `{"ok": false, "error": "...", "code": "..."}`，HTTP 状态 400/404/409。

## 实测结果

### 本次（垫款功能，2026-11-29，Python 3.11 + Flask 3.1.3，gunicorn 27.0.1）

环境无 Docker，使用与容器完全相同的 gunicorn 命令
（`gunicorn --workers 1 --threads 4 app:app`，`DRILL_DB` 指向独立库）做裸机等价验证：

1. `python -m unittest discover -s tests` → **43 passed**（原 25 + 垫款域逻辑 14 + 垫款 HTTP 4）。
2. gunicorn 下脚本化端到端走查全部通过：
   - 挑战期内对未到期提现垫付 400/1000 → 生成 `adv-` 凭据，状态「待回款」。
   - 金额等于/超过提现额 → `400 advance_amount_too_large`；重发原请求返回**同一** `adv-` 凭据，不新增行。
   - 挑战成立截断 → 垫款行保留，状态转「等重报」。
   - 重报改地址或改金额 → `409 rereport_mismatch`；含不符条目的样例导入整次回滚（同批其它新提现也不落库）。
   - 按原地址/原额重报 → 新批次、等待期重算；到期前付款 `409 not_due`。
   - 到期模拟付款 → 回执地址为**垫付方**、金额为提现全额 1000、`advance_repay=true`，状态「已回款」。
3. 重启同一库文件的新进程：高度、批次、回执、两条垫款（一已回款、一等重报）全部读回；
   重发垫付与付款请求均返回原凭据，不新增行。
4. 并发：16 个线程同时对同一提现号垫付 → 全部 200、仅 1 个不同 `adv-` 凭据、库中仅 1 行。
5. 页面：垫付表单、垫款台账（等重报/待回款/已回款三态）、待付款区与回执的「实际收款地址」
   均正常渲染；HTML 表单走 302 + flash，校验失败渲染 HTML 错误页且账面不变。
6. 迁移：在一个去掉 `advances` 表的旧结构库上启动，自动补表且原高度/批次数据无损、可继续垫付。

### 基线（垫款功能之前）

以下为本地实跑（2026-11-29，Python 3.11 + Flask 3.1.3；先用 `python app.py`，再用与容器相同的
`gunicorn --workers 1 --threads 4 app:app` 复核）。本机没有 Docker，故为裸机等价运行：

1. `python -m unittest discover -s tests -v` → **25 passed**（域逻辑 20 + HTTP 5）。
2. 起服务后按页面/接口走样例：
   - 载入样例 → 高度 3，批次 1/2/3 到期高度 5/6/8。
   - 挑战批次 2 → 推进到 8 → 批次 1 付款成功；批次 2、3 均返回
     `409 challenge_pending`（「本批及后续批次付款暂停」）。
   - 驳回挑战 → 批次 2 立即按原到期高度付款成功。
   - 追加批次 4、5（高度 8，到期 13）→ 挑战批次 4 → 成立 →
     `truncated_withdrawals = ["w-2001","w-2002"]`；旧页面按批次 4 付款返回
     `409 stale_batch`，回执数不变。
   - 推进到 20 → 重报 w-2001 为批次 6（到期 25）→ 20 高度付款
     `409 not_due` → 推进到 25 → 付款成功。
3. 重启同一库文件的新进程读回高度 8、3 个批次、2 张回执；重送 w-1001 付款请求
   返回**同一** `tx-1d0e0221d802327f`，未新增回执。
4. gunicorn 下完整走查（载入样例 → 到期判断 → 挑战暂停 → 驳回付款 → 成立截断 →
   旧批次退回 → 重报并重算等待期 → 付款），进程重启后状态一致：高度 35、6 个批次
   （4/5 已截断）、3 张回执，重送不新增回执。
5. 并发：40 个线程同时追加 → 40 个批次编号连续且无重复；20 个并发 HTTP 写入全部
   200，编号同样连续。

## 未完成项 / 已知限制

- **本环境没有 Docker，`docker compose up` 未实际执行**。已提供 `Dockerfile`、
  `docker-compose.yml`、healthcheck 与命名卷，但镜像构建与容器内启动需要在有 Docker
  的机器上复核。
- 单进程/单 worker 假设：SQLite 写入本身串行且安全，但页面无登录、无 CSRF、无权限
  控制，仅适合隔离的离线演练；不要暴露到不受信任网络。
- 「比对链上证明」「真实 L1 监听」等不在范围内：块高完全由操作员手工推进，
  交易号为本地随机生成的模拟值。
- 未做多页分页/导出；日志仅保留最近 40 条用于展示（全部变更仍在库表 `events` 中）。
- 付款请求的防重放依据 `seen_batch`；若操作员绕过页面直接调用接口伪造
  `seen_batch`，只会得到与批次匹配的结果（仍受到期/暂停/唯一性约束），不构成额外风险。
