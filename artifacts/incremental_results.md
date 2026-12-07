# 增量汇总试跑实测结果（脚本自动生成）

- 时间：2026-12-07T07:46:38.839410+00:00
- 服务地址：`http://127.0.0.1:8000`；数据目录：`/workspace/data`；地区：华东

## 核对项

| # | 检查项 | 结果 | 详情 |
|---:|---|---|---|
| 1 | 首查全量汇总 | ✅ PASS | http=200, S001 mode=full bytes=95290（文件 95290）, total=770936.28 |
| 2 | 同文件续查 0 字节 | ✅ PASS | http=200, S001 mode=incremental bytes=0, total_bytes_read=0 |
| 3 | 分段补录只读新增字节 | ✅ PASS | http=200, bytes=155（新增 155）, S001=196419.47, total=771252.71 |
| 4 | 半截行不计入（未换行） | ✅ PASS | http=200, bytes=43, cache_offset=95379（文件 95422）, total 未变 |
| 5 | 补换行后整行计入 | ✅ PASS | http=200, bytes=45（半截行+\r\n）, S003=190826.11, total=771286.01 |
| 6 | 同名等长换档整份重算 | ✅ PASS | http=200, mode=full, bytes=95445（等长 95445）, S001=286945.3 |
| 7 | 并发换档：两个并发查询都按新版汇总 | ✅ PASS | 慢查询 http=200 total=860482.25, 快查询 http=200 total=860482.25, 真值=860482.25（耗时 1149ms） |
| 8 | 换档后缓存稳定在新版 | ✅ PASS | 续查 bytes=0, cache_offset=95282 |
| 9 | 注入读失败 -> 502 且续读位置不动 | ✅ PASS | http=502, failed=['S008'], cache_offset=95187（应保持 95187） |
| 10 | 故障清除后续读新增字节 | ✅ PASS | http=200, bytes=94（新增 94）, total=860748.65 |
| 11 | 坏行 -> 502 且续读位置不动 | ✅ PASS | http=502, failed=['S003'], cache_offset=95424（应保持 95424） |
| 12 | 换档修复后恢复 200 | ✅ PASS | http=200, total=865313.25 |
| 13 | 基线数据已恢复 | ✅ PASS | http=200, total=770936.28（真值 770936.28） |

## 原始证据

- `incremental_q*.json`：每个步骤的完整 `/api/query` 响应
- `incremental_summary.json`：全部结构化结果
