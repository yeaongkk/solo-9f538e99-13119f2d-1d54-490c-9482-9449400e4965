# 门店维表迟到 × 销售明细预读额度演练（FastAPI + Docker Compose）

查询平台工程师的问题：**门店维表（拆成两片）迟到时，提前扫多少份销售明细合适？**
本项目用一个可本地演练的 FastAPI 服务把问题变成可重复的实验：在 Swagger `/docs`
填「地区 + 预读额度」，服务在维表未齐期间按额度投机预读明细，维表齐后给出各入选门店
销售额、实际发起过读取的明细文件清单和全链路耗时；并支持对两片维表、任一份明细单独
注入延迟或故障，验证额度扣费与失败传播语义。

1.1 版新增**跨查询增量汇总**：门店补录流水只追加单行 CSV，财务重查地区日结时
同一份明细只读「尚未汇总的字节」（首次/换档后全量）；更正由上游整份原子替换，
换档后即使同名等长也重算；每份明细本次实读字节数随响应返回。

## 1. 数据布局（固定 8 店，确定性生成）

```
data/
├── dim_store_shard_0.csv     # 维表分片 0：奇数编号店 S001 华东 / S003 华东 / S005 华东 / S007 华南
├── dim_store_shard_1.csv     # 维表分片 1：偶数编号店 S002 华北 / S004 华南 / S006 华北 / S008 华东
├── catalog.json              # 分片规则与门店目录
├── expected_totals.json      # 生成时直接算出的各店销售额（核对用地面真值）
└── sales/
    ├── S001.csv ... S008.csv  # 每店一份明细，各 2000 行（order_id,store_id,order_date,product,quantity,amount）
```

分片规则：门店编号数字为奇数 → shard 0，偶数 → shard 1。
地区分布：`华东 = S001/S003/S005（均在迟到的 shard 0）+ S008（在早到的 shard 1）`；
`华北 = S002/S006`；`华南 = S004/S007`。

重新生成（种子固定，结果一致）：

```bash
python3 scripts/generate_data.py [--rows 2000] [--seed 20261206]
```

## 2. 核心语义（与需求逐条对应）

- **查询输入只有两个业务参数**：`region`（地区，精确匹配维表 `region`）与
  `preload_quota`（预读额度，0..100）。
- **维表未齐时支持预读**：查询一开始并发加载两片维表，同时启动预读循环；候选全集是
  磁盘上实际存在的 8 份明细，初始状态全部 `unknown`。
- **额度按“发起尝试”扣，失败也扣**：预读循环只挑选状态仍为 `unknown` 且尚未发起过
  读取的门店；每发起一份明细读取，`quota_used += 1`（在发起时刻扣减，不是成功后）。
  读取失败同样占用额度，并进入审计事件。
- **确认不入选后不再发起该店读取**：某片维表到达后，该片门店立即被置为
  `selected` / `rejected`；选店与扣额度在同一把 asyncio 锁内完成，预读不会再对
  `rejected` 店发起新读取。已在途的那次投机读取允许跑完，但结果弃用。
- **每店只读取一次、只汇总一次**：每店只有一个读取任务与一份聚合结果；若预读已发起
  且成功，维表确认入选后直接复用（响应里 `read_phase="preload", cache_hit=true`）；
  若尚未预读，则在维表确认入选后立即发起「确认后读取」（`read_phase="confirmed"`，
  不占预读额度），且与另一片维表的等待重叠。
- **失败传播**：任一片维表读取失败 → 整次查询 `502`；任一**最终入选**门店的明细读取
  失败（含预读阶段失败后复用同一失败结果）→ 整次查询 `502`，响应体带 `failed_targets`
  和截至失败时的完整审计。**未入选门店的坏文件**（例如预读恰好扫到 S007 且其故障）
  只记录在 `detail_reads/attempts` 中，查询仍 `200`，销售额不受影响。
- **两片维表可独立设置延迟/故障**，每份明细也可单独设置；另有全局默认明细扫描延迟，
  用来在本地放大“扫描大文件”的耗时差，让额度收益可测量。

### 2.1 跨查询增量汇总（1.1 新增）

门店只补录几条流水时，财务重查地区日结可以沿用已算好的部分：

- **首次全量、续查增量**：进程内缓存记录每份明细的「文件版本 + 已汇总字节偏移 +
  累计聚合（整数分）」。同一份文件续查只读 `[已汇总偏移, 起读时文件长度)` 的新增字节；
  无新增时本次实读 0 字节。
- **追加与更正的约定**：明细按现有单行 CSV 格式追加（行尾 `\r\n`，与生成器一致）；
  更正由上游整份原子替换（先写临时文件再 `rename` 换档）。
- **换档必重算**：文件版本 = `(st_dev, st_ino)`，原子替换换 inode，**即使同名等长**
  也视为新版本整份重算；文件变短（原地截断）同样触发全量。
- **末尾行写出换行符后才计入**：每次只汇总到最后一个 `\n` 为止的完整行，半截行
  留在原偏移之后，等补出换行符的下次续读才计入。
- **版本与时序**：每次汇总以起读时 stat 的版本与字节长度为准；读完后复核 stat，
  读取期间文件变化则作废重读（限 3 次）；缓存世代单调递增，**旧版读取晚完成的
  提交一律拒绝**，不覆盖新版汇总。
- **失败保留续读位置**：坏行或读盘失败（含故障注入）时不提交缓存，偏移保持不动；
  预读、扣额、失败传播规则与原来完全一致。
- **响应可见**：`detail_reads[].bytes_read` / `stores[].bytes_read` 标出每份明细
  本次实读字节数，`read_mode` 区分 `full` / `incremental`，顶层 `total_bytes_read`
  为本次合计；`GET /control/cache` 查看缓存状态，`POST /control/cache/reset` 清空。

并发模型：维表加载、确认后读取、预读均为 `asyncio` 任务；阻塞的 CSV 解析通过
`asyncio.to_thread` 在线程池执行；预读器自身是**串行扫描 worker**（逐份打开、等完再
claim 下一份），额度 = 最多主动扫描的文件数。这是一个可解释的预算模型；并发预读池、
按热度/分片排序等列为待补项。

## 3. 用 Docker Compose 启动（推荐）

```bash
# 首次先在宿主机生成数据（compose 会把 ./data 只读挂载进容器）
python3 scripts/generate_data.py
docker compose up --build -d drill-api
# 打开 http://localhost:8000/docs
```

在 `/docs` 中：

1. 先（可选）调用 `POST /control/scenarios/dim_late` 一键布置“维表迟到”场景；
2. 打开 `POST /api/query` → **Try it out**；
3. 填 `region = "华东"`、`preload_quota = 3` → **Execute**；
4. 查看 200 响应中的 `stores`（4 家入选店销售额）、`detail_reads`（实际发起过读取的
   明细文件及阶段/扣费/成败/实读字节数）、`elapsed_ms` 与 `attempts` 时间线、
   `preload_summary`。

**增量汇总演示**（另开一个终端改数据，容器只读挂载宿主机 `./data`，宿主机改动即生效）：

```bash
# a. /docs 里先 POST /control/cache/reset，再连查两次 /api/query（华东, q=0）：
#    第一次每店 read_mode=full、bytes_read≈95KB；第二次 total_bytes_read=0
# b. 补录 3 条流水到 S001，再查 -> S001 只读新增的一百多字节
python3 scripts/mutate_sales.py append --store S001 --rows 3
# c. 写半截行（无换行）-> 查询不计入；再补 \r\n -> 下次续读整行计入
python3 scripts/mutate_sales.py partial --store S003 --text "S003-O002001,S003,2026-12-07,拿铁,2,33.30"
python3 scripts/mutate_sales.py partial --store S003 --text "\r\n"
# d. 同名等长原子换档 -> 再查 S001 read_mode=full 整份重算
python3 scripts/mutate_sales.py replace --store S001 --keep-size
# e. GET /control/cache 看各店 已汇总偏移/世代/累计值；玩完恢复基线：
python3 scripts/generate_data.py   # 然后在 /docs 调 POST /control/cache/reset
```

其他场景预设：`clear`、`dim_late`、`shard_fail`、`detail_selected_fail`、
`selected_fail_during_preload`、`bad_unselected_preload`（说明见
`app/scenarios.py`）。也可以用 `PUT /control/shards/0|1`、
`PUT /control/details/S001..S008` 任意组合 `delay_ms` / `fail`。

停止：`docker compose down`。

## 4. 本机直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt   # 或 pip install --user -r requirements.txt
python3 scripts/generate_data.py
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

或一键脚本（生成数据 + 启动 + 跑矩阵；脚本结束自动关掉 uvicorn）：

```bash
./scripts/run_drill.sh local
```

## 5. 自动化演练与测试

```bash
# 服务启动后，跑额度矩阵 + 4 类故障核对，产物在 artifacts/
python3 scripts/drill_matrix.py http://127.0.0.1:8000

# 增量汇总试跑：分段补录 / 半截行 / 同名等长换档 / 并发换档 / 读失败 / 坏行
# （会真实改动 --data-dir 下的明细，结束时自动恢复基线数据）
python3 scripts/drill_incremental.py http://127.0.0.1:8000 --data-dir ./data

# 测试（24 个端到端用例，含额度扣费、失败语义、增量汇总、并发换档）
python3 -m pytest tests/ -q
```

`scripts/drill_matrix.py` 仅用标准库，产出：

- `artifacts/matrix_dim_late.csv` / `matrix_q*.json`：q=0..6 的耗时、扣额度、命中/浪费；
- `artifacts/drill_results.md`：自动生成的矩阵表与 7 项语义核对；
- `artifacts/case_*.json`：入选明细失败、预读中失败、未入选坏文件、分片故障、基线的完整响应；
- `artifacts/summary.json`：全部结构化结果。

`scripts/drill_incremental.py` 产出：

- `artifacts/incremental_q*.json`：每个增量步骤的完整响应（含 `bytes_read`/`read_mode`）；
- `artifacts/incremental_results.md` / `incremental_summary.json`：13 项核对与结构化结果。

在 Compose 网络内跑演练容器：

```bash
docker compose --profile drill run --rm drill
```

## 6. 怎么用演练结果回答“扫多少合适”

固定迟到场景（shard0 延迟 1500ms、shard1 200ms、每份明细模拟 250ms 扫描）下，
对 `华东` 实测（详见 [`REPORT.md`](REPORT.md) 与 `artifacts/drill_results.md`）：

| q | 端到端 ms | 扣额度 | 有效预读 | 浪费 |
|---:|---:|---:|---:|---:|
| 0 | ~1775 | 0 | 0 | 0 |
| 1 | ~1767 | 1 | 1 | 0 |
| 2 | ~1759 | 2 | 2 | 0 |
| **3** | **~1501** | 3 | 3 | 0 |
| 4 | ~1500 | 4 | 3 | 1（S007 不入选） |
| 5/6 | ~1500 | 4（候选耗尽） | 3 | 1 |

结论：该场景/数据分布下 **q=3 是拐点**——恰好把迟到片 shard0 中 3 家华东店
（S001/S003/S005）全部提前扫完，查询耗时从 ~1.76s 降到维表屏障下限 ~1.50s；
q≥4 不再降耗时，只会多扫最终不入选的 S007（或因候选耗尽而少扣）。
对 `华南` 同一套故障参数，拐点后移到 **q=4**（目标 S007 在文件名序中是第 4 个候选，
前 3 次投机都落在华东店上）。因此额度没有全局最优值，应按「迟到分片大小 × 目标地区
在片中的占比/排序 × 单文件扫描耗时与维表迟到时长的比值」用本矩阵定期标定；
`/control` 可改延迟、`/api/query` 可换地区与额度，矩阵脚本可重复跑。

## 7. 目录结构

```
app/            FastAPI 应用：main 路由 / models / config / faults / dim / sales(增量汇总缓存) / orchestrator / scenarios
scripts/        generate_data.py（造数）、drill_matrix.py（演练矩阵）、drill_incremental.py（增量试跑）、
                mutate_sales.py（补录/换档/坏行工具）、run_drill.sh（一键）
tests/          pytest 端到端语义测试（24 个：查询流程 10 + 增量汇总 14）
data/           确定性演练数据（生成产物，已随仓库提供）
artifacts/      最近一次实跑的矩阵、增量试跑、用例响应与报告
Dockerfile      python:3.12-slim + 依赖 + 构建期造数
docker-compose.yml  drill-api（8000 端口、健康检查、只读挂载 data）+ 可选 drill 演练容器
REPORT.md       收尾核对：已实现功能 / 实测结果 / 待补项
```
