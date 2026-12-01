# 抱石馆换线、岩点批次召回与开闭查询 API

抱石馆换线作业 + 岩点批次召回处置 + 前台开闭查询的 FastAPI 服务。SQLite 持久化线路、
作业单、岩点批号与召回登记，用 Docker Compose 一键启动，打开
`http://localhost:8000/docs` 即可在 Swagger UI 里演示完整剧情：

- **主线（本次新增）**：库管登记岩点批次召回 → 系统列出仍装该批的线路与计划用该批的
  在办单 → 前台看板注明召回批号、召回线路与在办封闭线路均不可开放 → 召回下验收被
  **409 退回**（旧线用料与落地区不变）→ 改填其他批次（版号 +1）→ 按最新版号验收通过
  → 才换用新线用料、线路恢复开放（`scripts/demo_recall.sh` /
  `scripts/recall_e2e_check.py`）。
- **原有剧情（保留并回归通过）**：两单共用落地区与「旧验收被退回」
  （`scripts/demo.sh`）。

## 一、实现的功能（对照需求）

| 需求 | 实现 |
| --- | --- |
| 岩点批次召回通知后停用已装线路 | 新增 `recalls` 召回登记表；线路当前已装批号 `route_hold_batches` 命中召回即视为停用，看板归入 `blocked_routes` 并带 `recall_hits`（召回单号/批号/登记时间） |
| 拦下准备用这批岩点的新线 | 在办单当前新线用料 `order_current_hold_batches` 命中召回时：① 召回影响面 `affected_orders` 列出该单；② 看板在该线路上给出 `planned_recall_hits`；③ **验收事务内 409 退回**，不允许把召回批换上线 |
| 允许补登各线路现用的岩点批号 | `PUT /routes/{id}/hold-batches` `{"hold_batches":[...]}` 整体补登/更正；`POST /routes` 也可随线路登记批号；批号去空白、去重、排序、非空/长度校验（422） |
| 换线单另填新线用的批号 | `POST /routes/{id}/work-orders` 与 `PATCH /work-orders/{id}` 均支持 `hold_batches`，与落地区分开存储（当前值 + 历次填过历史） |
| 改填计入单据版号 | PATCH 无论改 `zones` 还是 `hold_batches`（或同时）都 `version + 1`；验收仍按所见版号提交，批号改填后拿旧版号验收同样 409（有实测） |
| 登记召回批号后列出受影响线路与在办单 | `POST /recalls`（201）响应与 `GET /recalls/{id}`、`GET /recalls` 均返回 `affected_routes`（仍装有该批的线路，含全部现用批号）与 `affected_orders`（计划用该批的 OPEN 单，含版号） |
| 新线用料仍含召回批号时退回验收 | `accept_work_order` 在版号校验后做召回交集校验，命中即 **409**，detail 写明批号与召回单号；事务回滚，工单仍 OPEN、版号不变 |
| 旧线用料和落地区保持原样 | 验收退回路径不执行任何 `route_zones` / `route_hold_batches` 写入；有断言验证退回后线路 zones/批号不变、工单仍 v1 OPEN |
| 验收通过时才换用新线用料 | 验收通过事务内先校验版号与召回，再在同一事务把 `route_zones` 与 `route_hold_batches` 整体替换为本单当前值，工单置 ACCEPTED |
| 前台看板注明已装岩点的召回批号 | 每个看板线路项带 `hold_batches`（已装批号）与 `recalled_batches`（命中召回的批号）；blocked 项另带 `recall_hits` / `planned_recall_hits` 结构化来源 |
| 有召回批号或仍受在办单封闭的线路都不可开放 | 看板分区条件为 `存在落地区封闭来源 OR 存在已装召回命中`；两类原因可同时出现（演示中线路D 同时被召回与工单1 经共用区 5 封闭） |
| 召回和验收并发按入账先后生效；每次查询只看一份已提交状态 | 所有写事务 `BEGIN IMMEDIATE` 串行化，验收在写锁内读取已提交召回集合；看板/列表/影响面均在单个 `BEGIN` 读事务（WAL 快照）内完成。进程内 12 轮线程竞速与实跑服务 12 轮 HTTP 竞速均观察到两种入账顺序且状态全自洽 |
| 沿用 SQLite 数据卷，Docker Compose 启动 | `docker-compose.yml` 不变：命名卷 `gym_data` → 容器 `/data`，`APP_DB=/data/app.db`，端口 8000，healthcheck；schema 全部 `CREATE TABLE/INDEX IF NOT EXISTS` 增量新增，旧卷可直接启动 |
| 在 /docs 演示召回退回→换批→验收 | 见第三节剧本 A；`scripts/demo_recall.sh` 逐步打印，`scripts/recall_e2e_check.py` 21 项断言 + 并发竞速全自动校验 |
| 交付前核对改动并自测 | 22 个 pytest 用例全过（原 13 + 新增 9）；实跑 uvicorn 端到端脚本与并发实测；结果见第五节 |

### 数据模型（v2 新增 4 张表）

```
routes(id, name UNIQUE, created_at)                         线路
route_zones(route_id, zone)                                线路【当前】落地区（验收后切换）
route_hold_batches(route_id, batch)                        线路【当前已装】岩点批号（可补登；验收后切换）
  └─ INDEX(batch)
work_orders(id, route_id, status, version,                  作业单；version=单据版号（改区域或改批号都 +1）
            created_at, accepted_at)                       status: OPEN / ACCEPTED
  └─ 部分唯一索引 (route_id) WHERE status='OPEN'            每条线至多一张在办单
order_current_zones(order_id, zone)                        本单【当前有效】新线落地区
order_zones(order_id, zone)                                本单【填过的全部】区域（改填历史，封闭用）
order_current_hold_batches(order_id, batch)                本单【当前有效】新线岩点批号
  └─ INDEX(batch)
order_hold_batches(order_id, batch)                        本单【历次填过】岩点批号（改填留痕）
recalls(id, batch UNIQUE, notice, registered_at)           召回登记（一批一条；registered_at=入账时间）
```

关键不变量：

- **落地区封闭集合** = ⋃ over OPEN 工单 O of `(O 线路的当前落地区 ∪ O.order_zones)`。
- **召回停用集合** = {线路 R : `R.route_hold_batches ∩ recalls.batch ≠ ∅`}（实时派生）。
- 看板中线路 R 可开放 ⇔ `R 的当前落地区 ∩ 所有在办单封闭集合 = ∅` **且**
  `R 的已装批号 ∩ 已登记召回批号 = ∅`。
- 验收事务顺序：取单 → 状态校验 → **版号校验** → 取本单当前 zones/batches →
  **召回交集校验（命中即 409 回滚）** → 替换线路 zones 与批号 → 工单 ACCEPTED。
  任一步失败整体回滚，旧线数据原样。
- 召回影响面实时派生：`affected_routes` = 当前已装含该批的线路；
  `affected_orders` = 当前新线用料含该批的 **OPEN** 工单。

## 二、快速开始

### 方式 A：Docker Compose（交付的标准启动方式）

```bash
# 在 /workspace（本目录）下
docker compose up --build
# 或后台运行：docker compose up -d --build
```

- API 文档（Swagger UI）：http://localhost:8000/docs
- 健康检查：http://localhost:8000/health → `{"status":"ok"}`
- SQLite 数据保存在命名卷 `gym_data`（容器内 `/data/app.db`，WAL 模式），
  `docker compose down` 不删卷；要清空演示状态可 `POST /admin/reset`，
  或 `docker compose down -v`。
- 首次启动（空库且 `SEED_DEMO=1`）自动种入四条演示线路，含岩点批号：

| 线路 | 当前落地区 | 当前已装批号 | 说明 |
| --- | --- | --- | --- |
| 线路A (id=1) | 1, 2 | `YD-A-100` | 与 B 共用旧区 2；召回剧情中开单计划用召回批 |
| 线路B (id=2) | 2, 3 | **`YD-REC-2024-07`** | 种子即装有后来被召回的批次 |
| 线路C (id=3) | 7, 8 | `YD-C-200` | 无任何共用/召回，剧情中始终可开放 |
| 线路D (id=4) | 5 | `YD-D-300` | 补登后也含 `YD-REC-2024-07`；且区 5 与工单1 填区共用 |

### 方式 B：本机直接运行（自测用）

```bash
python3 -m pip install -r requirements.txt          # 受 PEP 668 限制可加 --break-system-packages 或用 venv
APP_DB=./data/app.db SEED_DEMO=1 \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 跑自动化测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests/ -v        # 22 passed（13 原有 + 9 召回新增）
```

### 一键剧情脚本（需要服务已在 8000 端口）

```bash
./scripts/demo_recall.sh                 # 召回主线：逐步打印 HTTP 状态与 JSON（14 步）
python3 scripts/recall_e2e_check.py      # 带 21 项断言的召回剧情 + 12 轮并发竞速（纯标准库）
./scripts/demo.sh                        # 原有两单共用落地区 + 旧验收退回剧情（回归）
```

三个脚本都会先 `POST /admin/reset` 恢复初始数据；也可传 `http://host:port` 参数。

## 三、/docs 演示剧本 A：岩点批次召回（本次需求主线）

启动后打开 http://localhost:8000/docs ，按顺序在 Swagger UI 操作
（与 `scripts/demo_recall.sh` 完全同序；下列响应摘自本次实跑）。

初始种子见上表。关键步骤：

1. `GET /routes` → 每条线路响应已含 `hold_batches`，如线路B
   `"hold_batches": ["YD-REC-2024-07"]`、`"recalled_batches": []`（召回尚未登记）。
2. `PUT /routes/4/hold-batches`，body
   `{"hold_batches":["YD-D-300","YD-REC-2024-07"]}` → **200**，
   补登线路D 现场现用批号（去重排序后为 `["YD-D-300","YD-REC-2024-07"]`）。
3. `GET /front-desk/board` → 召回未登记，四条线全部在 `openable_routes`。
4. `POST /routes/1/work-orders`，body
   `{"zones":[4,5],"hold_batches":["YD-REC-2024-07"]}` → **201** 工单 #1 `version=1`，
   即「准备用这批岩点的新线」。
5. `POST /recalls`，body
   `{"batch":"YD-REC-2024-07","notice":"岩点批次脆裂风险，厂商召回，立即停用并排查"}`
   → **201**，影响面（实测摘要）：

   ```json
   {"id":1,"batch":"YD-REC-2024-07",
    "affected_routes":["线路B","线路D"],
    "affected_orders":[{"order_id":1,"route_name":"线路A","version":1}]}
   ```

6. `GET /front-desk/board` → `openable_routes` 只剩**线路C**；
   - 线路B：`recalled_batches=["YD-REC-2024-07"]`，
     `recall_hits=[{"recall_id":1,"batch":"YD-REC-2024-07","registered_at":...}]`；
   - 线路D：同样的 `recall_hits`，且 `sealed_by=[{"order_id":1,"overlap_zones":[5]}]`
     （召回 + 在办封闭双重原因）；
   - 线路A：被本单经旧区 `[1,2]` 封闭（`sealed_by`），并带
     `planned_recall_hits=[{"recall_id":1,"batch":"YD-REC-2024-07"}]`（新线计划用料被拦）。
7. `POST /work-orders/1/accept`，body `{"version":1}` → **409 退回**（实测 detail）：

   ```
   验收退回：新线用料仍含召回批号 YD-REC-2024-07（召回登记 #1）；请改填其他岩点批次
   （改填计入单据版号）后按最新版号重新验收。退回期间旧线岩点批号与落地区保持原样
   ```

8. `GET /routes/1` → 仍是 `zones:[1,2]`、`hold_batches:["YD-A-100"]`；
   `GET /work-orders/1` → `status:"OPEN"`、`version:1`（退回不落任何改动）。
9. `PATCH /work-orders/1`，body `{"hold_batches":["YD-OK-2024-09"]}` → **200**：
   `version` 变为 **2**，`hold_batches=["YD-OK-2024-09"]`，
   `ever_filled_hold_batches=["YD-OK-2024-09","YD-REC-2024-07"]`（改填历史留痕），
   `new_zones` 仍为 `[4,5]`（未提交的字段保持原值）。
10. 仍按手里的旧单据 `POST /work-orders/1/accept` `{"version":1}` → **409**：
    `单据已改，验收退回：提交版号 1，当前版号 2，请按最新单据重新验收`
    —— 证明批号改填同样计入版号。
11. `POST /work-orders/1/accept` `{"version":2}` → **200**，工单 `ACCEPTED`。
12. `GET /routes/1` → 此刻才换用新线用料：`zones:[4,5]`、
    `hold_batches:["YD-OK-2024-09"]`、`recalled_batches:[]`。
13. `GET /recalls/1` → 影响面刷新：`affected_routes` 仍为 **线路B、线路D**
    （它们仍装召回批，等待各自换线），`affected_orders: []`（工单1 已验收且已换批）。
14. `GET /front-desk/board` → 最终（实测摘要）：

    ```json
    {"openable":[
       {"name":"线路A","zones":[4,5],"hold_batches":["YD-OK-2024-09"]},
       {"name":"线路C","zones":[7,8],"hold_batches":["YD-C-200"]}],
     "blocked":[
       {"name":"线路B","recalled_batches":["YD-REC-2024-07"],"sealed_by":[],"planned":[]},
       {"name":"线路D","recalled_batches":["YD-REC-2024-07"],"sealed_by":[],"planned":[]}]}
    ```

    即：被召回的线路 B/D 保持停用并在看板注明批号；剧情中的新线 A 已换安全批次验收通过、
    恢复开放。想重复演示：`POST /admin/reset` 或重跑 `scripts/demo_recall.sh`。

> 线路 B/D 的根治路径（自测覆盖）：对召回线路开换线单、新料填安全批次、按版号验收通过后，
> 线路批号切换、`recall_hits` 消失、看板恢复可开放——见
> `tests/test_recall.py::test_installed_recall_route_remains_blocked_until_replacement_accepted`。

## 三-b、/docs 演示剧本 B：两单共用落地区 + 旧验收退回（原有剧情，回归保留）

初始种子同第一节表（批号字段为新增，不影响原剧情）。按 `scripts/demo.sh` 的 10 步：

1. `GET /front-desk/board` → 四条线全部可开放。
2. `POST /routes/1/work-orders` `{"zones":[4,5]}` → 工单1 v1，`sealed_zones=[1,2,4,5]`。
3. 再对线路1 开工 → **409**「线路 1 已有在办单，每条线只开一张在办单」。
4. `POST /routes/2/work-orders` `{"zones":[5,6]}` → 工单2，两单共用落地区 5。
5. 看板 → 仅线路C 可开放；A 被工单1/2 经旧区 2 等封闭；D 被两单经共用区 `[5]` 封闭。
6. `PATCH /work-orders/1` `{"zones":[4,9]}` → version **2**，
   `ever_filled_zones=[4,5,9]`，`sealed_zones=[1,2,4,5,9]`。
7. `POST /work-orders/1/accept` `{"version":1}` → **409** 版号退回。
8. `POST /work-orders/1/accept` `{"version":2}` → **200**；线路A 换区 `[4,9]`。
9. 看板 → A、C 可开放；B 仅剩工单2 封闭（`[2,3]`），D 仅剩工单2（`[5]`）。
10. 工单2 `{"version":1}` 验收 → 四条线全部可开放，B 换区 `[5,6]`。

## 四、API 一览（12 个路径、15 个操作）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/routes` | 登记线路 + 初始落地区 + 可选 `hold_batches`（201） |
| GET | `/routes` | 线路列表（含当前 zones、`hold_batches`、`recalled_batches`、`open_order_id`） |
| GET | `/routes/{id}` | 单条线路 |
| PUT | `/routes/{id}/hold-batches` | **补登/更正现用岩点批号**（整体替换，非空校验） |
| POST | `/recalls` | **登记召回批号** `{batch, notice?}`；201 返回影响面；重复批号 409 |
| GET | `/recalls` | 全部召回登记（各含当前影响面） |
| GET | `/recalls/{id}` | 单条召回 + 影响面；不存在 404 |
| POST | `/routes/{id}/work-orders` | 开工：`{zones, hold_batches?}`；重复开单 409 |
| GET | `/work-orders` | 全部工单 |
| GET | `/work-orders/{id}` | 单据详情：version、当前/历史 zones 与批号、封闭区、召回命中 |
| PATCH | `/work-orders/{id}` | 改填 `{zones?, hold_batches?}`（至少一项）；整体替换、历史留痕、版号 +1；已验收 409 |
| POST | `/work-orders/{id}/accept` | 验收 `{"version":n}`；版号不符 409；**新料含召回批 409 退回**；通过则切换 zones+批号 |
| GET | `/front-desk/board` | 看板：单快照事务；`openable_routes` / `blocked_routes`，含 `sealed_by`、`recall_hits`、`planned_recall_hits` |
| POST | `/admin/reset` | 清空并恢复演示种子（含召回表清空） |
| GET | `/health` | 健康检查 |

错误约定：404 资源不存在；409 业务冲突（重复开单 / 版号不符 / 重复验收 / 已验收改填 /
重名 / **重复召回登记 / 验收料含召回批**）；422 请求体校验失败（空批号、空区域、
PATCH 两字段皆缺等）。错误体统一为 `{"detail": "..."}`。

## 五、实测结果（交付前自测，均为本机真实执行）

测试环境：Debian 12 + Python 3.11.2（宿主；Dockerfile 目标为 python:3.12-slim），
依赖 FastAPI 0.165.0 / Pydantic 2.14.4 / Starlette 1.10.0 / Uvicorn 0.55.0 /
pytest 9.2.0 / httpx 0.29.0（与基线 README 记录的版本组合一致）。服务以
`PYTHONPATH=/workspace APP_DB=/tmp/gym-recall/app.db SEED_DEMO=1 python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000`
实跑，SQLite 文件库 + WAL。

### 1. 自动化测试：22 passed

`python3 -m pytest tests/ -v`：原 `tests/test_api.py` 13 个用例全部保持通过
（旧 API 行为与字段兼容），新增 `tests/test_recall.py` 9 个用例全部通过：

```
tests/test_api.py .............                          13 passed
tests/test_recall.py .........                            9 passed
======================== 22 passed, 1 warning in 1.81s =========================
```

新增覆盖：批号补登替换/校验（空、空白、超长、404）；随线路登记批号；
召回影响面（已装线路含验收前抢先换批的情形、在办单仅 OPEN、重复登记 409、404）；
看板召回标注与计划用料标注；召回下验收 409 且旧料/区/版号不变、版号校验优先；
PATCH 批号版号递增与历史累积、旧版号退回、新版号通过后 zones+批号一起切换、
影响面刷新；已装召回线路经换线验收后解除；reset 清召回并重种子；
**12 轮线程并发召回/验收竞速线性化断言（实测 6 轮验收先入账、6 轮召回先入账，
每轮终态均与提交顺序自洽）**。

### 2. 端到端断言剧情：21 项断言全过 + 12 轮 HTTP 并发竞速

`python3 -I scripts/recall_e2e_check.py http://127.0.0.1:8000 --race 12`
退出码 0，关键输出：

```
[PASS] 5. 登记召回 201
[PASS] 5a. 影响面线路=B、D（仍装该批）
[PASS] 5b. 影响面在办单=#1（计划用该批，v1）
[PASS] 6. 看板仅 C 可开放
[PASS] 6a. B 带已装召回标注
[PASS] 6b. D 带已装召回标注且仍被工单1经共用区5封闭
[PASS] 6c. A 被在办单封闭且计划用料命中召回
[PASS] 7. 召回下 v1 验收 409 退回
[PASS] 8. 退回后 A 旧料/落地区不变
[PASS] 9. 改填安全批次 200 且版号 1->2
[PASS] 10. 旧版号 v1 验收被版号退回 409
[PASS] 11. 新版号 v2 验收 200 通过
[PASS] 12. 通过后 A 换用新落地区[4,5]与安全批号
[PASS] 13. 召回影响面刷新：线路仍 B/D，在办单为空
[PASS] 14. 最终看板 A、C 可开放；B、D 仅因召回 blocked
-- 确定性剧情 21 项断言全部通过 --
[race 01..12] accept-first / recall-first 混合
-- 竞速完成：验收先入账 7 轮，召回先入账 5 轮 --
ALL CHECKS PASSED (21 story assertions + 12 race rounds)
```

### 3. curl 剧情脚本与回归脚本

- `bash scripts/demo_recall.sh` 对实跑服务 14 步全部符合预期状态码：
  `200,200,200,201,201,200,409,200,200,409,200,200,200,200`
  （两个 409 分别是召回拦截与旧版号拦截；第 11 步新版号验收 200）。
  完整 638 行 transcript 保存在自测机 `/tmp/gym-recall/demo-recall-transcript.txt`（未入库）。
- `bash scripts/demo.sh`（原有两单共用区剧情）退出码 0，状态序列与基线一致：
  `200 200 201 409 201 200 200 409 200 200 200 200`，仍包含 version 2 与两处 409。

### 4. 并发兜底实测

- **召回 vs 验收（HTTP 实跑）**：见第 2 节 12 轮竞速，两种提交顺序都真实发生且
  终态不变量全部成立（验收先成功则线路换上召回批并立即被看板/影响面标注；
  召回先提交则验收 409、旧料不变、工单进入影响面）。
- **同批号重复登记并发**：服务运行中对同一新批号并发发起 10 个 `POST /recalls`：
  状态码分布为 **1 × 201 + 9 × 409**，409 detail 为
  `召回批号 DUP-RACE-... 已登记，不能重复登记`（`BEGIN IMMEDIATE` + `recalls.batch UNIQUE` 兜底）。
- 进程内竞速用例（pytest）12 轮 6:6，见第 1 节。

### 5. 文档与服务探测

- `GET /docs` → `HTTP 200 text/html`（Swagger UI 可打开，新 Tag「岩点批次召回」）；
- `GET /health` → `{"status":"ok"}`；
- `GET /openapi.json` → title `抱石馆换线与岩点召回 API 2.0.0`，
  **12 个路径 / 15 个操作**；
- 全部剧情与压测期间 uvicorn 日志中 `traceback|error` 计数为 **0**
  （访问日志中的 409 是业务响应，不是错误日志）；
- 中文批号（如 `岩点批次-甲-2026-01`）登记与中文通知实测正常（UTF-8）。

### 6. Docker Compose 说明（如实记录）

本交付沙箱内**没有 docker / docker compose 可执行文件，也没有 `/var/run/docker.sock`**
（无 podman/nerdctl，无 root/sudo），因此 `docker compose up --build` 未在本机实际
构建运行。已做的核对：`docker-compose.yml` 通过 YAML 解析（服务 `api`、命名卷
`gym_data`、`APP_DB=/data/app.db`、端口 `8000:8000`、healthcheck 均符合预期）；
`Dockerfile` 引用的 `requirements.txt` 与 `app/` 上下文均存在；应用逻辑已在宿主
Python 3.11 + 与镜像将解析到的同系列依赖（FastAPI 0.165 / Pydantic 2.14）上完整实测。
在装有 Docker 的环境按第二节方式 A 启动即可；新表均为 `IF NOT EXISTS` 增量创建，
旧 `gym_data` 卷里的旧库也能直接启动（旧线路无批号时 `hold_batches=[]`，可用补登接口录入）。
若构建遇阻，优先检查基础镜像拉取与 pip 网络源。

## 六、待补项 / 已知限制

1. **召回闭环状态**：当前召回登记永久有效，是否解除完全由派生数据决定
   （线路经验收通过的换线单换上非召回批，或用补登接口更正物理批号）。尚缺：
   召回「复查通过/解除」状态与解除时间、一个召回通知含多个批号、召回附件/通知文号、
   召回自动生成停用任务或换线工单、召回处置审计日志。
2. **鉴权与角色**：API 无认证，`POST /admin/reset` 是演示危险接口。生产化需加登录/角色
   （前台只读看板、库管登记召回与补登批号、定线员开工改填、验收人验收），并保护/下线 reset。
3. **验收驳回状态机**：召回/版号不符目前以同步 409 退回，工单仍为 OPEN、版号不变；
   没有持久化的 `REJECTED` 状态、驳回原因留痕、验收签名/照片/备注与驳回后重做流程。
4. **区域与批号编码空间**：落地区编号按整数全局唯一、批号按字符串全局匹配；若多馆/楼层/
   分区存在重复编码，需要复合维度。批号目前区分大小写、仅做 trim，未做厂商编码规则校验。
5. **规模与性能**：看板与召回影响面为实时全量派生计算；数据量大时可加物化视图/缓存或
   下推单条 SQL；`busy_timeout=5000` 内极端锁竞争仍可能抛 `database is locked`，
   目前未做重试/503 包装。
6. **运维与迁移**：`init_db` 幂等建表适合首版与本次增量（已用 git HEAD 旧 schema
   建库实测：新表/索引自动创建、旧线路与旧在办单数据完好、新 API 可直接使用）；正式演进建议
   引入 Alembic；建议补 CI（pytest + 镜像构建）、日志指标、SQLite 备份（WAL 下 `.backup`/
   Litestream）。注意：旧版本卷里遗留的 OPEN 工单不含岩点批号数据，升级后建议先
   `PATCH /work-orders/{id}` 补填 `hold_batches` 再验收（验收按单据当前用料整体切换）。
7. **前端**：前台界面目前是 Swagger `/docs` 与 JSON 看板；看板已带召回徽标所需全部字段，
   后续可加静态/服务端渲染看板页（颜色区分可开放/召回停用/工单封闭、点击看来源与召回单）。
8. **时间**：时间戳为 UTC ISO8601 字符串；本地排班展示需时区转换。
9. **Docker 实测缺口**：本沙箱无 Docker daemon，镜像未实际构建；交付环境首次
   `docker compose up --build` 建议按第五节第 6 条核对一次。

## 七、目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── db.py          # SQLite 连接/事务；schema（routes/zones/work_orders + 批号 4 表 + recalls）
│   ├── schemas.py     # Pydantic 模型（zones/batches 校验、Recall/Board/WorkOrder 响应）
│   ├── service.py     # 全部业务规则：登记/补登/召回影响面/开工/改填版号/验收双闸/看板/种子/重置/竞速不变量
│   └── main.py        # FastAPI 路由（12 路径 15 操作）、lifespan、依赖注入、/docs 说明
├── tests/
│   ├── test_api.py    # 原有 13 个规则自测（全部保持通过）
│   └── test_recall.py # 新增 9 个召回/批号/并发竞速自测
├── scripts/
│   ├── demo.sh            # 原有两单共用区 + 旧验收退回剧情（curl，回归）
│   ├── demo_recall.sh     # 召回主线 14 步 /docs 剧情（curl + JSON 打印）
│   └── recall_e2e_check.py# 纯标准库断言剧情 + 召回/验收 HTTP 并发竞速
├── conftest.py        # 保证 pytest 可 import app
├── requirements.txt       # fastapi / uvicorn
├── requirements-dev.txt   # pytest / httpx
├── Dockerfile
├── docker-compose.yml     # gym_data 命名卷 -> /data/app.db
├── .dockerignore
├── .gitignore
└── README.md
```
