"""门店销售明细读取与汇总。每家门店对应 data/sales/<store_id>.csv 一个文件。"""
from __future__ import annotations

import csv
import asyncio
from dataclasses import dataclass
from pathlib import Path

from .config import SALES_DIR
from .faults import FaultRegistry


class DetailReadError(RuntimeError):
    """单店明细文件读取失败（含故障注入、文件缺失、解析错误）。"""

    def __init__(self, store_id: str, message: str):
        super().__init__(message)
        self.store_id = store_id


@dataclass(frozen=True)
class SalesAggregate:
    store_id: str
    file_name: str
    path: str
    sales_amount: float
    order_count: int


def detail_path(store_id: str) -> Path:
    return SALES_DIR / f"{store_id}.csv"


def list_detail_store_ids() -> list[str]:
    """磁盘上实际存在明细文件的门店（预读候选全集），按文件名排序。"""
    if not SALES_DIR.exists():
        return []
    return sorted(p.stem for p in SALES_DIR.glob("*.csv") if p.is_file())


def parse_sales_file(store_id: str) -> SalesAggregate:
    path = detail_path(store_id)
    total = 0.0
    order_count = 0
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            total += float(row["amount"])
            order_count += 1
    return SalesAggregate(
        store_id=store_id,
        file_name=path.name,
        path=str(path),
        sales_amount=round(total, 2),
        order_count=order_count,
    )


async def read_sales_detail(store_id: str, registry: FaultRegistry) -> SalesAggregate:
    """按该店生效的故障配置模拟扫描延迟/失败，然后在线程池中解析真实 CSV。"""
    fault = registry.detail_fault(store_id)
    if fault.delay_ms > 0:
        await asyncio.sleep(fault.delay_ms / 1000.0)
    if fault.fail:
        raise DetailReadError(
            store_id, f"明细文件 {store_id}.csv 读取失败（故障注入 fail=true）"
        )
    try:
        return await asyncio.to_thread(parse_sales_file, store_id)
    except FileNotFoundError as exc:
        raise DetailReadError(store_id, f"明细文件不存在: {detail_path(store_id)}") from exc
    except (csv.Error, KeyError, ValueError) as exc:
        raise DetailReadError(store_id, f"明细文件解析失败: {type(exc).__name__}: {exc}") from exc
