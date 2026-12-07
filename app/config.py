"""全局路径与运行配置。

数据目录可通过环境变量 DRILL_DATA_DIR 覆盖（Docker Compose 中指向 /app/data）。
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DATA_DIR = Path(os.getenv("DRILL_DATA_DIR", str(BASE_DIR / "data")))
SALES_DIR = DATA_DIR / "sales"

# 门店维表固定拆成两片：shard 0 = 奇数编号门店，shard 1 = 偶数编号门店。
DIM_SHARDS: dict[int, Path] = {
    0: DATA_DIR / "dim_store_shard_0.csv",
    1: DATA_DIR / "dim_store_shard_1.csv",
}
SHARD_IDS = (0, 1)

API_HOST = os.getenv("API_HOST", "0.0.0.0")
API_PORT = int(os.getenv("API_PORT", "8000"))
