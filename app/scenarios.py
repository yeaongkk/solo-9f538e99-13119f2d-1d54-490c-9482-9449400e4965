"""一键演练场景：把本次任务要求的几类故障/迟到固化成可复现配置。

数据为 scripts/generate_data.py 生成的固定 8 店数据集（奇偶分片）：
  shard 0（迟到片）: S001 华东 / S003 华东 / S005 华东 / S007 华南
  shard 1（早到片）: S002 华北 / S004 华南 / S006 华北 / S008 华东
"""
from __future__ import annotations

from .faults import FaultRegistry

SCENARIO_DESCRIPTIONS: dict[str, str] = {
    "clear": "清空全部延迟与故障，恢复正常读取",
    "dim_late": "维表 shard0 迟到 1500ms、shard1 仅 200ms；每份明细模拟 250ms 扫描耗时",
    "shard_fail": "维表 shard1 读取直接失败（验证任一分片失败整次查询报错）",
    "detail_selected_fail": "入选店 S003（华东）明细读取直接失败，维表不延迟",
    "selected_fail_during_preload": "维表迟到 900/80ms，明细扫描 150ms；预读会先尝试 S003 且其失败"
                                    "（验证失败也扣额度，且入选店失败仍整次报错）",
    "bad_unselected_preload": "维表迟到 1400/100ms，明细扫描 250ms；未入选店 S007（华南）坏文件，"
                              "额度足够时预读会尝试它并失败，但查询仍成功",
}


def apply_scenario(name: str, registry: FaultRegistry) -> dict[str, object]:
    if name not in SCENARIO_DESCRIPTIONS:
        raise KeyError(name)

    registry.reset()

    if name == "clear":
        pass

    elif name == "dim_late":
        registry.set_shard(0, delay_ms=1500, fail=False)
        registry.set_shard(1, delay_ms=200, fail=False)
        registry.set_default_detail_delay(250)

    elif name == "shard_fail":
        registry.set_shard(0, delay_ms=0, fail=False)
        registry.set_shard(1, delay_ms=50, fail=True)

    elif name == "detail_selected_fail":
        registry.set_detail("S003", delay_ms=0, fail=True)

    elif name == "selected_fail_during_preload":
        registry.set_shard(0, delay_ms=900, fail=False)
        registry.set_shard(1, delay_ms=80, fail=False)
        registry.set_default_detail_delay(150)
        registry.set_detail("S003", delay_ms=0, fail=True)

    elif name == "bad_unselected_preload":
        registry.set_shard(0, delay_ms=1400, fail=False)
        registry.set_shard(1, delay_ms=100, fail=False)
        registry.set_default_detail_delay(250)
        # S007 属于 shard0（迟到片）且地区为华南，对“华东”查询确定不入选。
        registry.set_detail("S007", delay_ms=0, fail=True)

    return {"scenario": name, "description": SCENARIO_DESCRIPTIONS[name]}
