# 收尾报告：销售明细增量汇总（续查只读未汇总字节）

日期：2026-12-07 ｜ 项目目录：`/workspace` ｜ 分支：`main`（改动均在工作区，未自动提交）

## 一、任务与交付

在既有「维表迟到 × 预读额度」演练平台上优化 `/api/query` 的明细读取：门店只补录
几条流水，财务重查地区日结时**沿用已算好的部分**——首次全量汇总，同一份文件续查
只读尚未汇总的字节。要求：明细按现有单行 CSV 追加、更正由上游整份原子替换；末尾行
写出换行符后才计入；换档后即使同名等长也重算；每次汇总以起读时的文件版本与字节长度
为准，旧版读取晚完成不能覆盖新版汇总；坏行或读盘失败保留原续读位置，预读/扣额/故障
规则不变；回包标出每份明细本次实读字节数；Docker Compose 可启动、`/docs` 可演示；
完工前核对改动并试跑分段补录、并发换档、读失败。

已交付：增量汇总缓存（`app/sales.py`）+ 响应字节数字段 + 缓存控制端点 +
补录/换档工具（`scripts/mutate_sales.py`）+ 增量试跑脚本
（`scripts/drill_incremental.py`）+ 14 个新测试 + 文档。应用代码、脚本、测试
合计约 2800 行。

## 二、实际改动核对

| 文件 | 改动 |
|---|---|
| `app/sales.py` | **核心**：新增 `IncrementalSalesCache`（版本=(st_dev,st_ino)、世代单调递增、整数分累计）、`aggregate_sales_file`（起读 stat → begin → 读 `[offset,size)` → 读后复核 stat → 解析完整行 → commit）、`_parse_complete_lines`（只计 `\n` 结尾的完整行，坏行抛错）、`_amount_to_cents`（金额精确转分）；`read_sales_detail` 故障注入语义不变 |
| `app/models.py` | `StoreSales`/`DetailReadInfo` 增加 `read_mode`、`bytes_read`；`QueryResponse` 增加 `total_bytes_read` |
| `app/orchestrator.py` | 透传 `read_mode`/`bytes_read`；成功响应汇总 `total_bytes_read` |
| `app/main.py` | 新增 `GET /control/cache`、`POST /control/cache/reset`；版本 1.1.0，文档串补充增量说明 |
| `scripts/mutate_sales.py` | 新增：`append`（补录完整行，沿用在产 `\r\n` 行尾）、`partial`（写半截行/补换行）、`replace`（原子换档，`--keep-size` 等长数字旋转）、`bad-line`；每命令输出该店最新真值 JSON |
| `scripts/drill_incremental.py` | 新增：13 项增量试跑核对（见第四节），维护真值台账，结束自动恢复基线数据 |
| `tests/test_incremental.py` | 新增 14 个用例（API 端到端 8 + 缓存/解析单元 6），独立临时数据目录，不动共享数据 |
| `README.md` | 新增「2.1 跨查询增量汇总」语义说明、`/docs` 增量演示步骤、试跑命令 |
| `REPORT.md` | 本报告 |

未改动：`app/dim.py`、`app/faults.py`、`app/scenarios.py`、`app/config.py`、
`Dockerfile`、`docker-compose.yml`、`requirements.txt`、`tests/test_query_flow.py`
（原 10 个用例原样通过，证明兼容）。

核对命令与结果：`python3 -m compileall app scripts tests` OK；
`python3 -m pytest tests/ -q` → **24 passed**；
uvicorn 实跑后 `GET /docs` 200、`/openapi.json` 含 11 个路径（新增 2 个缓存端点）；
服务日志无 Traceback。

> **环境限制（如实说明）**：本沙箱无 docker 守护进程，Compose 未能在本机构建启动；
> 已用与 `requirements.txt` 完全相同的锁定版本（fastapi 0.115.6 / uvicorn 0.34.0 /
> httpx 0.28.1，从 PyPI 镜像安装）以同一 uvicorn 入口实跑全部演练。`Dockerfile` 与
> `docker-compose.yml` 无需改动即可用（`COPY scripts/` 已涵盖新脚本，`./data` 只读
> 挂载下宿主机补录/换档对容器即生效）。在有 Docker 的机器上
> `python3 scripts/generate_data.py && docker compose up --build` 即可复现。

## 三、已实现功能（需求逐条映射）

1. **首次全量、续查只读未汇总字节**：缓存记录每份明细的已汇总偏移与累计聚合
   （整数分，避免分段浮点漂移）；续查只读 `[偏移, 起读时文件长度)`，无新增时
   本次实读 0 字节（实测 `total_bytes_read: 381302 → 0`）。
2. **追加/更正约定**：`mutate_sales.py append` 按现有单行 CSV（`\r\n` 行尾）补录；
   `replace` 先写同目录临时文件再 `os.replace` 原子换档。
3. **末尾行写出换行符后才计入**：每次只汇总到最后一个 `\n` 为止；半截行已读
   字节计入 `bytes_read` 但不推进偏移，补出 `\r\n` 的下次续读整行计入。
4. **换档后同名等长也重算**：版本=(st_dev, st_ino)，原子替换换 inode 即新版本；
   文件变短同样触发全量。
5. **起读版本为准 + 旧版晚完成不覆盖新版**：begin 登记单调递增世代；读后复核
   stat，读取期间文件变化作废重读（限 3 次）；commit 仅当世代未落后且进度更新，
   旧世代提交一律拒绝。
6. **坏行/读盘失败保留续读位置**：失败不 commit，偏移不动；故障注入（延迟/失败）、
   预读扣额、502 传播规则与 1.0 完全一致（原 10 个用例回归通过）。
7. **回包标出每份明细本次实读字节数**：`detail_reads[].bytes_read`（失败为 0）、
   `stores[].bytes_read`、`read_mode=full|incremental`、顶层 `total_bytes_read`；
   `GET /control/cache` 可查各店 版本/世代/偏移/累计，`POST /control/cache/reset` 清空。
8. **Compose + /docs 演示**：README 第三节给出 a–e 演示脚本（连查两次 → 补录 →
   半截行 → 等长换档 → 看缓存）。

## 四、实测结果（2026-12-07，本机 uvicorn 实跑，证据在 `artifacts/`）

### 4.1 自动化测试

```
python3 -m pytest tests/ -q  →  24 passed
```

新增用例要点：`test_stale_read_finishing_late_cannot_overwrite_newer` 用
commit 关卡制造「旧版读取在途、换档先完成」的确定时序，验证旧版 commit 被拒、
缓存保持新版（世代 2）；`test_concurrent_queries_during_replace_stay_consistent`
验证读后 stat 复核发现换档、作废重读；其余覆盖首查全量/续查 0 字节、分段补录、
半截行、等长换档、坏行/注入失败保留偏移、CRLF 解析、金额转分、世代拒绝。

### 4.2 增量试跑（`scripts/drill_incremental.py`，13/13 PASS）

明细见 `artifacts/incremental_results.md`，关键数字：

| 步骤 | 实测 |
|---|---|
| 首查全量 | S001 `read_mode=full`，`bytes_read=95290`（=文件大小），4 店合计 381302 字节 |
| 同文件续查 | `read_mode=incremental`，`bytes_read=0`，`total_bytes_read=0`，总额不变 |
| 分段补录 3 行 | 只读新增 **155** 字节，S001 196103.04→196419.47，地区合计与地面真值一致 |
| 半截行（43 字节无换行） | 不计入，缓存偏移停在 95379（文件 95422）；补 `\r\n` 后续读 45 字节整行计入 |
| 同名等长换档 | `read_mode=full`，重读全部 95445 字节，S001 按新内容 286945.30 汇总 |
| 并发换档 | 慢查询（注入 800ms）在途时原子替换，两个并发查询均返回新版真值 860482.25；随后续查 0 字节、缓存稳定在新版 |
| 注入读失败 | 502 + `failed_targets=['S008']`，缓存偏移保持 95187 不动；清故障后续读新增 94 字节 |
| 坏行 | 502 + `failed_targets=['S003']`，缓存偏移保持 95424 不动；换档修复后 200 |

### 4.3 回归（`scripts/drill_matrix.py`，7/7 PASS）

额度矩阵 q=0..6 全部 200，拐点仍为 q=3（1501.3ms ≈ 维表屏障下限）；入选明细失败、
预读中失败、分片故障均 502；未入选坏文件无害且销售额与地面真值分毫不差
（增量缓存跨查询复用后，总额仍精确一致——整数分累计生效）。

## 五、待补事项 / 已知限制

1. **Compose 未在本沙箱实跑**（无 Docker 守护进程）；已用同锁定依赖 + 同一 uvicorn
   入口等价实跑。下一步在 Docker 环境 `docker compose up --build` 并加 CI 冒烟。
2. **同版本并发续读会重复读同一字节段**（结果正确但浪费 IO）：可在缓存层加
   “在途读取合并”（同版本同区间的并发 begin 共享一次磁盘读）。
3. **版本=(dev,ino) 的边界**：依赖“更正是原子替换”的前提；原地改写（同 inode
   truncate+write 且长度不减）检测不到，如需可加固为抽样内容哈希或 mtime 窗口。
4. **缓存为进程内单例**：多 worker/多副本各自缓存（各自全量一次后收敛，结果仍
   正确）；重启后首查重新全量。如需跨进程共享可换文件/Redis 后端。
5. **预读调度仍朴素**（1.0 遗留）：串行 worker、按文件名序候选；并发预读池、
   按分片/热度排序列为后续演进。
6. **drill 容器不跑增量试跑**：`drill_incremental.py` 需改写与服务相同的数据目录，
   Compose 的 `drill` profile 数据不共享，故只在宿主机运行（README 已注明）。

## 六、复现命令

```bash
python3 -m pip install -r requirements.txt
python3 scripts/generate_data.py
python3 -m pytest tests/ -q                                   # 24 passed
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
python3 scripts/drill_matrix.py http://127.0.0.1:8000         # 回归矩阵 7/7
python3 scripts/drill_incremental.py http://127.0.0.1:8000 --data-dir ./data  # 增量 13/13
# 浏览器打开 http://localhost:8000/docs ：POST /control/cache/reset 后连查两次
# /api/query（华东, 0），第二次 total_bytes_read=0
# Docker 环境：python3 scripts/generate_data.py && docker compose up --build
```
