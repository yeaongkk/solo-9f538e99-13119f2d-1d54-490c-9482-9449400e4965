"""运行时故障注入配置。

- 两个维表分片各自独立配置 delay_ms / fail；
- 每份门店明细可单独配置 delay_ms / fail；
- default_detail_delay_ms 对没有单独配置的明细文件生效（用于模拟扫描大文件的耗时）。

配置只保存在进程内存中，重启即清空；演练脚本通过 /control 接口在每个场景前重置。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass
class ShardFault:
    delay_ms: float = 0.0
    fail: bool = False


@dataclass
class DetailFault:
    delay_ms: float = 0.0
    fail: bool = False


class FaultRegistry:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.shards: dict[int, ShardFault] = {0: ShardFault(), 1: ShardFault()}
        self.details: dict[str, DetailFault] = {}
        self.default_detail_delay_ms: float = 0.0

    def set_shard(self, shard_id: int, delay_ms: float | None = None,
                  fail: bool | None = None) -> ShardFault:
        fault = self.shards[shard_id]
        if delay_ms is not None:
            fault.delay_ms = max(0.0, float(delay_ms))
        if fail is not None:
            fault.fail = bool(fail)
        return fault

    def set_detail(self, store_id: str, delay_ms: float | None = None,
                  fail: bool | None = None) -> DetailFault:
        fault = self.details.setdefault(store_id, DetailFault())
        if delay_ms is not None:
            fault.delay_ms = max(0.0, float(delay_ms))
        if fail is not None:
            fault.fail = bool(fail)
        return fault

    def set_default_detail_delay(self, delay_ms: float) -> None:
        self.default_detail_delay_ms = max(0.0, float(delay_ms))

    def detail_fault(self, store_id: str) -> DetailFault:
        """返回某份明细当前生效的故障配置（未单独配置则用全局默认延迟）。"""
        fault = self.details.get(store_id)
        if fault is None:
            return DetailFault(delay_ms=self.default_detail_delay_ms, fail=False)
        return fault

    def snapshot(self, known_store_ids: list[str] | None = None) -> dict:
        details = {sid: asdict(f) for sid, f in sorted(self.details.items())}
        return {
            "default_detail_delay_ms": self.default_detail_delay_ms,
            "shards": {str(i): asdict(f) for i, f in sorted(self.shards.items())},
            "details": details,
            "known_store_ids": known_store_ids or sorted(self.details),
        }


# 进程级单例：所有请求与控制接口共享同一份故障状态。
fault_registry = FaultRegistry()
