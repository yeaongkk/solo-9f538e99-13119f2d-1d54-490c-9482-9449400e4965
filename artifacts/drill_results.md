# 预读额度演练实测结果（脚本自动生成）

- 时间：2026-12-07T07:47:15.715483+00:00
- 服务地址：`http://127.0.0.1:8000`；地区：`华东`
- 场景 `dim_late`：shard0 延迟 1500ms、shard1 延迟 200ms；每份明细注入 250ms 扫描延迟；预读器串行扫描

## 1. 额度矩阵（维表迟到场景）

| 预读额度 q | HTTP | API 耗时 ms | 维表屏障 ms | 实际扣额度 | 预读次数 | 有效命中 | 浪费次数 | 入选数 | 销售额合计 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | 200 | 1752.41 | 1500.57 | 0 | 0 | 0 | 0 | 4 | 770936.28 |
| 1 | 200 | 1752.67 | 1501.75 | 1 | 1 | 1 | 0 | 4 | 770936.28 |
| 2 | 200 | 1752.78 | 1501.71 | 2 | 2 | 2 | 0 | 4 | 770936.28 |
| 3 | 200 | 1500.89 | 1500.62 | 3 | 3 | 3 | 0 | 4 | 770936.28 |
| 4 | 200 | 1501.61 | 1501.37 | 4 | 4 | 3 | 1 | 4 | 770936.28 |
| 5 | 200 | 1500.81 | 1500.68 | 4 | 4 | 3 | 1 | 4 | 770936.28 |
| 6 | 200 | 1501.24 | 1501.05 | 4 | 4 | 3 | 1 | 4 | 770936.28 |

**经验拐点 q* = 3**（最优耗时 1500.8ms，之后再增加额度不降低端到端耗时，只会多发起不确定门店的读取）。

## 2. 故障语义核对

| 检查项 | 结果 | 详情 |
|---|---|---|
| 额度矩阵全部查询成功 | ✅ PASS | 7/7 个额度返回 200 |
| 入选明细 S003 失败 -> 整次查询 502 | ✅ PASS | http=502, failed_targets=['S003'], error=入选门店明细读取失败，整次查询报错：S003 |
| 预读阶段失败的入选店 S003 -> 502 且失败尝试扣额度 | ✅ PASS | http=502, quota_used=3, S003 attempt={'seq': 3, 'target_type': 'detail', 'target': 'S003', 'phase': 'preload', 'quota_charged': True, 'ok': False, 'start_offset_ms': 151.3, 'duration_ms': 0.02, 'error': 'DetailReadError: 明细文件 S003.csv 读取失败（故障注入 fail=true）'} |
| 未入选坏文件 S007 预读失败但查询成功 | ✅ PASS | http=200, selected=['S001', 'S003', 'S005', 'S008'], S007_read={'store_id': 'S007', 'file_name': 'S007.csv', 'detail_file': '/workspace/data/sales/S007.csv', 'phase': 'preload', 'quota_charged': True, 'ok': False, 'selected_after_dim': False, 'duration_ms': 0.02, 'error': 'DetailReadError: 明细文件 S007.csv 读取失败（故障注入 fail=true）', 'read_mode': None, 'bytes_read': 0} |
| 销售额与生成的地面真值一致 | ✅ PASS | api_total=770936.28, expected_华东=770936.28 |
| 维表分片 1 故障 -> 整次查询 502 | ✅ PASS | http=502, failed_targets=['1'], dim1_attempt_ok=False |
| 无故障基线查询成功 | ✅ PASS | http=200, elapsed=3.0ms |

## 3. 原始证据

- `matrix_q*.json`：每个额度的完整响应（含 attempts/detail_reads 审计）
- `case_detail_selected_fail.json`：入选明细失败的 502 响应
- `case_selected_fail_during_preload.json`：预读失败入选店的 502 响应
- `case_bad_unselected.json`：未入选坏文件不影响结果的成功响应
- `case_shard_fail.json`：维表分片故障的 502 响应
- `summary.json`：全部结构化结果
