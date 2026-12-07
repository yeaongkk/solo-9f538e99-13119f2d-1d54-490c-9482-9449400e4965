# 收尾报告：门店维表迟到时的销售明细预读额度演练

日期：2026-12-06 ｜ 项目目录：`/workspace` ｜ 分支：`main`（改动均在工作区，未自动提交）

## 一、任务与交付

目标：给查询平台工程师一个可本地操作的 FastAPI 演练，回答“**门店维表迟到时，提前扫多少份
销售明细合适**”。要求：维表两片且可各自设置延迟/故障；每店一份明细；`/docs` 填地区与
预读额度；返回入选店销售额、实际读过的明细文件、查询耗时；维表未齐可预读；未确认入选
的文件每尝试一次扣一额度（失败也扣）；确认不入选后不再读该店；每店只汇总一次；维表分片
或入选明细失败则整次报错；未入选坏文件不影响结果；Docker Compose 启动；试跑迟到与明细
失败并写明功能、实测、待补。

已交付一个完整可运行的 FastAPI 服务 + 确定性数据 + 故障控制面 + 自动化演练脚本 + 测试
+ Compose 编排。核心代码约 1500 行（含测试/脚本），应用代码在 `app/`。

## 二、实际改动核对（本次新增文件）

| 文件 | 作用 |
|---|---|
| `app/config.py` | 路径/端口配置，`DRILL_DATA_DIR` 可覆盖数据目录 |
| `app/faults.py` | 运行时故障注册表：两片维表、每份明细独立 `delay_ms/fail`，明细默认扫描延迟 |
| `app/dim.py` | 维表分片 CSV 读取 + 故障延迟/失败注入（线程池读文件） |
| `app/sales.py` | 每店明细发现、CSV 解析与销售额汇总、明细故障注入 |
| `app/models.py` | 请求/响应/审计/错误的 Pydantic 模型 |
| `app/orchestrator.py` | **核心**：并发加载两片维表、额度内串行预读、确认后补读、每店单任务去重、状态机与失败传播、全链路计时与审计 |
| `app/scenarios.py` | 6 个一键场景预设（含 `dim_late`、`bad_unselected_preload` 等） |
| `app/main.py` | FastAPI 路由：`GET /docs`（Swagger）、`POST /api/query`、`GET /api/catalog`、`/control/*` |
| `scripts/generate_data.py` | 确定性造数：2 片维表 + 8 店 × 2000 行明细 + `catalog.json` + `expected_totals.json` |
| `scripts/drill_matrix.py` | 纯标准库演练：额度矩阵 + 7 项语义核对，产出 CSV/JSON/Markdown 证据 |
| `scripts/run_drill.sh` | 一键 `compose`/`local` 模式 |
| `tests/test_query_flow.py`、`tests/conftest.py` | 10 个端到端 pytest 用例 |
| `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`requirements.txt` | 容器化交付 |
| `README.md`、本报告、`artifacts/` | 使用说明与实跑证据 |

核对命令与结果：

- `python3 -m compileall app scripts tests` → OK；`bash -n scripts/run_drill.sh` → OK；
  `docker-compose.yml` 经 YAML 解析，服务 `drill-api`（8000 端口、healthcheck、
  `./data:/app/data:ro`）与可选 `drill` 演练 profile 结构正确。
- `python3 -m pytest tests/ -q` → **10 passed**。
- 实际启动 `uvicorn app.main:app --host 127.0.0.1 --port 8000`（即 Dockerfile 的 CMD），
  `GET /docs` → 200，`/openapi.json` 含全部 9 个路径，`QueryRequest` 表单字段为
  `region`（必填）与 `preload_quota`（整数，默认 0，范围 0..100）。

> **环境限制（如实说明）**：本沙箱没有 `docker`/`docker compose` 二进制、没有
> `/var/run/docker.sock`、当前用户无 sudo，且 `unshare -U` 被禁止（无法做 rootless
> Docker）。因此 **Compose 未能在本机实际构建/启动**；作为等价验证，我用与
> `requirements.txt` 完全相同的锁定版本（fastapi 0.115.6 / uvicorn 0.34.0 /
> httpx 0.28.1，均已从 PyPI 安装成功）以同一 uvicorn 入口实跑了服务和全部演练。
> 在任意装有 Docker 的机器上执行 `python3 scripts/generate_data.py && docker compose up --build`
> 即可复现；`scripts/run_drill.sh compose` 会自动完成启动+演练。

## 三、已实现功能（需求映射）

1. **FastAPI + /docs 交互**：`POST /api/query` 的 Swagger 表单只有 `region` 与
   `preload_quota` 两个业务字段；`GET /` 重定向到 `/docs`。
2. **维表两片、每店一份明细**：`data/dim_store_shard_0.csv`（奇数店 S001/S003/S005/S007）
   与 `dim_store_shard_1.csv`（偶数店 S002/S004/S006/S008）；`data/sales/S00x.csv` 共 8 份。
3. **分片独立延迟/故障**：`PUT /control/shards/0|1` 可分别设 `delay_ms`、`fail`；
   另有 `PUT /control/details/{store_id}` 对单店明细设延迟/故障、
   `PUT /control/default-detail-delay` 设全局扫描延迟；`POST /control/reset`、
   `POST /control/scenarios/{name}` 一键布景；`GET /control/faults`、`GET /api/catalog`
   可查。
4. **维表未齐支持预读**：查询开始即并发加载两片维表并启动预读循环；预读候选来自磁盘
   明细文件全集，状态机 `unknown → selected/rejected` 随分片到达推进。
5. **额度规则**：每次对 `unknown` 且未发起过的门店发起读取时立即扣 1（`quota_used`），
   失败也扣；响应含 `preload_summary{quota_limit,quota_used,preload_attempts,
   preload_ok,preload_failed,useful_preloads,wasted_attempts,quota_remaining}`。
6. **不入选不再读 + 每店一次**：分片应用状态与选店/扣额度在同一把锁内；`rejected`
   店不会被预读再选中；每店只有一个读取任务和一份聚合结果，预读成功且入选则直接复用
   （`cache_hit=true`），确认后读取不占额度。
7. **返回内容**：每家入选店的 `store_id/store_name/sales_amount/order_count/detail_file/
   read_phase/quota_charged/read_duration_ms/cache_hit`；顶层 `read_files` 与
   `detail_reads` 列出**所有实际发起过读取的明细文件**（含未入选与失败）；
   `elapsed_ms`、`dim_barrier_ms`、`preload_wall_ms` 及逐条 `attempts` 时间线。
8. **失败语义**：分片失败或入选店读取失败 → HTTP 502 + `QueryErrorResponse`
   （`failed_targets` + 审计）；未入选坏文件仅审计、查询成功。
9. **容器化与一键演练**：`Dockerfile`（python:3.12-slim，构建期造数）、
   `docker-compose.yml`（带 healthcheck、只读数据挂载、可选 `drill` profile 演练容器）、
   `scripts/run_drill.sh`、`scripts/drill_matrix.py`。
10. **测试与证据**：10 个 pytest 用例覆盖真值核对、额度扣减（含失败）、三类 502、
    未入选坏文件无害、参数 422、无匹配地区空结果等；`artifacts/` 保存本轮全部原始响应。

## 四、实测结果（2026-12-06，本机 uvicorn 实跑，证据在 `artifacts/`）

### 4.1 自动化测试

```
python3 -m pytest tests/ -q
..........                                                         [100%]
10 passed
```

### 4.2 场景 A：维表迟到 + 额度矩阵（地区=华东）

布景 `dim_late`：shard0 延迟 **1500ms**（迟到片，含 S001/S003/S005 三家华东店与
S007 华南店）、shard1 延迟 **200ms**（早到片，含入选店 S008）；每份明细注入
**250ms** 扫描延迟（模拟大文件）；预读器串行扫描。连续跑 q=0..6（每轮独立编排，
故障配置不变），数字来自 `artifacts/matrix_dim_late.csv`：

| 额度 q | HTTP | API 耗时 ms | 维表屏障 ms | 预读循环自身 ms | 实扣额度 | 预读次数 | 有效命中 | 浪费次数 | 销售额合计 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | 200 | 1774.77 | 1501.31 | 0.01 | 0 | 0 | 0 | 0 | 770936.28 |
| 1 | 200 | 1766.84 | 1500.47 | 259.66 | 1 | 1 | 1 | 0 | 770936.28 |
| 2 | 200 | 1758.73 | 1500.54 | 515.50 | 2 | 2 | 2 | 0 | 770936.28 |
| **3** | 200 | **1501.30** | 1501.18 | 769.27 | **3** | 3 | **3** | **0** | 770936.28 |
| 4 | 200 | 1500.43 | 1500.21 | 1027.56 | 4 | 4 | 3 | 1 | 770936.28 |
| 5 | 200 | 1500.31 | 1500.08 | 1023.15 | 4（候选耗尽） | 4 | 3 | 1 | 770936.28 |
| 6 | 200 | 1502.00 | 1501.79 | 1024.90 | 4（候选耗尽） | 4 | 3 | 1 | 770936.28 |

q=3 完整响应的时间线（`artifacts/matrix_q03.json`）印证了调度设计：

```
+0.3ms   dim_shard:1 开始（200.98ms 后成功）
+0.3ms   detail:S001 预读开始（259.18ms 成功，扣额度 1）
+201.3ms shard1 到达 → S008（华东入选）立即发起 confirmed 读取（257.77ms，不占额度）
+259.6ms detail:S003 预读开始（257.97ms 成功，扣额度 2）
+517.6ms detail:S005 预读开始（257.49ms 成功，扣额度 3）
+0.3ms   dim_shard:0 开始，1500.14ms 后到达 → S001/S003/S005 全部命中预读缓存
总耗时 1501.30ms ≈ 迟到片屏障 1501.18ms（下限），4 家入选店销售额合计 770936.28
```

**解读（回答工程师的问题）**：q=0 时迟到片里的 3 家华东店要等 1500ms 维表齐后才
并发读取，额外付出约一个扫描周期（~250ms，实测 1775ms）；q=1/2 只能提前覆盖部分
迟到片目标，耗时仍 ~1760ms；**q=3 恰好把迟到片中的 3 家目标店全部提前扫完，端到端
降到维表迟到的物理下限 ~1500ms，且 3 次额度全部有效、零浪费**；q=4 起多扫到最终
不入选的 S007（华南坏/普通文件），耗时不再下降，纯浪费额度；q≥5 时所有未确认店都
已发起过读取，额度用不满（`quota_used=4`）。脚本自动判定的经验拐点正是 **q\*=3**。

### 4.3 补充实验：换地区（华南）拐点会变

同一 `dim_late` 布景跑 `--region 华南`（`artifacts/matrix_region_huanan.json`）：

| q | 0 | 1 | 2 | 3 | 4 | 5 | 6 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 耗时 ms | 1761.2 | 1757.7 | 1759.8 | 1761.1 | **1501.4** | 1502.2 | 1501.4 |
| 实扣额度 | 0 | 1 | 2 | 3 | 4 | 4 | 4 |
| 有效命中/浪费 | 0/0 | 0/1 | 0/2 | 0/3 | 1/3 | 1/3 | 1/3 |

华南入选店是 S004（早到片，确认后即读）与 S007（迟到片，文件名序中第 4 个候选）；
串行扫描下前 3 次投机都落在 S001/S003/S005（均华东、不入选），直到 q=4 才覆盖
S007，拐点后移到 **q=4**。这说明**不存在脱离数据分布的全局最优额度**：建议按
「迟到分片内目标地区门店数及其在候选序中的位置 × 单文件扫描耗时 / 维表迟到时长」
用本矩阵定期标定，或后续把候选排序/并发策略做进调度器（见待补项）。

### 4.4 场景 B：明细读取失败必须整次报错

- `detail_selected_fail`（维表不延迟，S003 注入 `fail`）：
  `POST /api/query {华东, q=0}` → **HTTP 502，16.67ms**，
  `failed_targets=['S003']`，`error="入选门店明细读取失败，整次查询报错：S003"`
  （`artifacts/case_detail_selected_fail.json`）。
- `selected_fail_during_preload`（shard0/1 延迟 900/80ms、明细 150ms，S003 预读
  即失败，q=3）：→ **HTTP 502，900.51ms**，`quota_used=3`；审计中 S003 事件为
  `phase=preload, quota_charged=true, ok=false, start_offset=157.86ms,
  error=DetailReadError: 明细文件 S003.csv 读取失败（故障注入 fail=true）`。
  即“**尝试打开未确认入选的明细就扣额度，失败也算**”和“入选店失败整次报错”同时成立
  （`artifacts/case_selected_fail_during_preload.json`）。

### 4.5 场景 C：未入选坏文件不影响结果

`bad_unselected_preload`（shard0/1 延迟 1400/100ms、明细默认 250ms；华南店 **S007**
在迟到片且对华东不入选，注入 `fail`；q=4）：→ **HTTP 200，1401.41ms**。

- 入选门店仍为 `[S001, S003, S005, S008]`，销售额分别
  196103.04 / 190792.81 / 197125.14 / 186915.29，合计 **770936.28**；
- `preload_summary={quota_limit:4, quota_used:4, preload_attempts:4,
  preload_ok:3, preload_failed:1, useful_preloads:3, wasted_attempts:1}`；
- `detail_reads` 中 S007：`phase=preload, quota_charged=true, ok=false,
  selected_after_dim=false`，错误被完整记录但未传播；
- API 合计与 `data/expected_totals.json` 地面真值（生成时同序求和）**分毫不差**
  （`artifacts/case_bad_unselected.json`）。

### 4.6 场景 D：维表分片故障

`shard_fail`（shard1 注入 50ms 延迟后失败）：→ **HTTP 502，50.63ms**，
`failed_targets=['1']`，审计含 `dim_shard:1 ok=false` 与
`维表分片 1 读取失败（故障注入 fail=true）`（`artifacts/case_shard_fail.json`）。

### 4.7 基线与脚本核对

- 无故障 q=3 基线：**200，32.02ms**；因本地 CSV 解析很快，预读与维表到达竞态中
  S001 被预读并命中缓存、其余 3 店确认后读取，`quota_used=1`，去重复用正常
  （`artifacts/case_normal_baseline.json`）。
- `scripts/drill_matrix.py` 最新一轮内置 7 项核对 **7/7 PASS**
  （矩阵全 200、两类入选失败 502、未入选坏文件无害、真值一致、分片失败 502、基线成功）；
  自动报告见 `artifacts/drill_results.md`，结构化结果见 `artifacts/summary.json`。
- **最终代码复核**：在为 `/api/query` 补登 OpenAPI 502 响应模型后重跑 `pytest` 仍
  **10 passed**；以最终代码重启 uvicorn，`/openapi.json` 的 `/api/query` 已文档化
  `200/422/502`（502 引用 `QueryErrorResponse`）；复跑演练脚本进程**退出码 0、7/7 PASS**
  （输出到临时目录，未覆盖上方引用的 `artifacts/` 证据）；另补测
  `PUT /control/shards/0 {"fail": true}` → 查询 **502 `failed_targets=['0']`**，
  至此**两片维表的独立故障路径均已实测**；服务日志无 Traceback。

## 五、给工程师的操作建议（基于本次演练）

1. 在真实/镜像环境用 `docker compose up --build` 起服务，打开 `/docs`；
2. 先用 `/control/scenarios/dim_late`（或按真实 P99 迟到时长改
   `PUT /control/shards/0/1` 的 `delay_ms`、用 `default-detail-delay` 标定单文件扫描成本）；
3. 在 `/api/query` 对目标地区跑 q=0..N 矩阵（或直接 `python3 scripts/drill_matrix.py`
   改 `--quotas`/`--region`），以“耗时进入维表屏障 + 一个扫描周期内的最小 q”为拐点，
   同时看 `wasted_attempts` 与 `quota_remaining`；
4. 本次合成参数下华东建议 **q=3**、华南 **q=4**；上线前应以真实分片门店数、地区
   选择性、文件大小与并发能力重标，额度建议带上限并可按迟到时长动态调整。

## 六、待补项 / 已知限制

1. **Compose 未在本沙箱实跑**（环境无 Docker 守护进程/root/用户命名空间）；已用
   同锁定依赖 + 同一 uvicorn 入口完成等价实跑与全部测试。下一步在 Docker 环境执行
   `docker compose up --build` 并补一条 CI 的 `docker compose config` + build 冒烟。
2. **预读调度较朴素**：候选按文件名排序、预读为单串行 worker；未实现并发预读池、
   按分片归属/地区概率/历史热度的候选排序、以及依据“剩余维表等待时间”的动态额度。
   华南实验已显示排序会显著改变拐点，这是最值得先演进的点。
3. **故障状态为进程内单例**：无持久化、无鉴权、多 worker/多副本不共享；定位为本地
   演练工具，未做生产级控制面。
4. **金额使用 float 求和**：当前数据规模与生成端同序求和已核对一致；真实系统建议
   `Decimal` 或整数分。
5. **未做并发压测**：未覆盖多查询并发、线程池饱和、超大明细文件；当前每查询独立
   编排且全局无读取并发上限。
6. **无独立前端页面**：按要求以 Swagger `/docs` 作为交互入口；可再加一个矩阵曲线/
   审计时间线仪表盘。
7. **工程化收尾**：未配置 ruff/mypy/CI；测试为功能语义测试，竞态路径建议增加
   重复多次的稳定性测试与故障注入参数化测试。
8. **数据为合成数据**：接真实平台时需适配维表/明细列名、分片键与文件发现方式
   （当前以文件名 `store_id.csv` 约定），故障延迟参数也应换成真实 IO 埋点。

## 七、复现实验的命令

```bash
# 方式一：Docker Compose（在有 Docker 的环境）
python3 scripts/generate_data.py
docker compose up --build -d drill-api
python3 scripts/drill_matrix.py http://localhost:8000          # 宿主机跑矩阵
# 或：docker compose --profile drill run --rm drill

# 方式二：本机（本次报告即由此方式实测）
python3 -m pip install -r requirements.txt
python3 scripts/generate_data.py
python3 -m pytest tests/ -q
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
python3 scripts/drill_matrix.py http://127.0.0.1:8000
# 浏览器打开 http://localhost:8000/docs ，POST /api/query 填 华东 / 3
```
