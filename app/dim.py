"""门店维表分片读取。"""
from __future__ import annotations

import csv
import asyncio
from pathlib import Path

from .config import DIM_SHARDS
from .faults import FaultRegistry


class DimShardError(RuntimeError):
    """维表分片读取失败（含故障注入）。"""

    def __init__(self, shard_id: int, message: str):
        super().__init__(message)
        self.shard_id = shard_id


def dim_shard_path(shard_id: int) -> Path:
    return DIM_SHARDS[shard_id]


def read_dim_rows(shard_id: int) -> list[dict[str, str]]:
    path = dim_shard_path(shard_id)
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


async def load_dim_shard(shard_id: int, registry: FaultRegistry) -> list[dict[str, str]]:
    """按故障配置模拟延迟/失败，再在线程池中读取真实 CSV。"""
    fault = registry.shards[shard_id]
    if fault.delay_ms > 0:
        await asyncio.sleep(fault.delay_ms / 1000.0)
    if fault.fail:
        raise DimShardError(
            shard_id, f"维表分片 {shard_id} 读取失败（故障注入 fail=true）"
        )
    return await asyncio.to_thread(read_dim_rows, shard_id)
