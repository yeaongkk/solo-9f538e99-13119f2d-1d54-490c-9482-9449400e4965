"""API 请求/响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class QueryRequest(BaseModel):
    region: str = Field(
        ..., min_length=1, max_length=32,
        description="要筛选的地区，例如 华东 / 华北 / 华南（与维表 region 列精确匹配）",
        examples=["华东"],
    )
    preload_quota: int = Field(
        default=0, ge=0, le=100,
        description="预读额度：维表未齐时，最多主动尝试打开多少份“尚未确认是否入选”的明细；"
                    "每发起一次尝试扣 1，打开失败也扣。维表确认后的入选读取不占用额度。",
        examples=[3],
    )


class ShardFaultUpdate(BaseModel):
    delay_ms: float | None = Field(default=None, ge=0, le=120_000,
                                   description="该维表分片每次读取额外注入的延迟毫秒数")
    fail: bool | None = Field(default=None, description="为 true 时该分片读取直接失败")


class DetailFaultUpdate(BaseModel):
    delay_ms: float | None = Field(default=None, ge=0, le=120_000,
                                   description="该门店明细每次读取额外注入的扫描延迟毫秒数")
    fail: bool | None = Field(default=None, description="为 true 时该明细读取直接失败")


class DefaultDetailDelayUpdate(BaseModel):
    delay_ms: float = Field(ge=0, le=120_000, description="所有未单独配置的明细文件的默认扫描延迟")


class StoreSales(BaseModel):
    store_id: str
    store_name: str
    region: str
    sales_amount: float = Field(description="该店销售明细 amount 合计（元，保留两位）")
    order_count: int
    detail_file: str = Field(description="实际读取的明细文件绝对路径")
    file_name: str
    read_phase: Literal["preload", "confirmed"] = Field(
        description="该店唯一一次读取是在维表确认前的预读阶段发起，还是维表确认入选后发起"
    )
    quota_charged: bool = Field(description="这次读取发起时是否扣减了预读额度")
    read_duration_ms: float
    cache_hit: bool = Field(description="入选结果是否直接复用了预读成功的结果（无需二次读取）")
    read_mode: Literal["full", "incremental"] = Field(
        description="full=首次或换档后全量汇总；incremental=从已汇总偏移续读新增字节"
    )
    bytes_read: int = Field(description="本次为该店明细实际从磁盘读取的字节数（续读只读尚未汇总的字节）")


class DetailReadInfo(BaseModel):
    """一次明细读取的审计记录（每店最多一条，因为每店只读一次、只汇总一次）。"""
    store_id: str
    file_name: str
    detail_file: str
    phase: Literal["preload", "confirmed"]
    quota_charged: bool
    ok: bool
    selected_after_dim: bool = Field(description="两片维表齐后该店是否被判定为入选")
    duration_ms: float
    error: str | None = None
    read_mode: Literal["full", "incremental"] | None = Field(
        default=None, description="本次汇总方式：full=全量；incremental=增量续读；读取失败为 null"
    )
    bytes_read: int = Field(
        default=0, description="本次实读字节数（含尚未计入的半截行）；读取失败为 0"
    )


class AttemptEvent(BaseModel):
    seq: int
    target_type: Literal["dim_shard", "detail"]
    target: str
    phase: Literal["dim", "preload", "confirmed"]
    quota_charged: bool
    ok: bool
    start_offset_ms: float = Field(description="相对查询开始的发起时刻")
    duration_ms: float
    error: str | None = None


class PreloadSummary(BaseModel):
    quota_limit: int
    quota_used: int = Field(description="实际扣减的预读额度（含失败尝试）")
    preload_attempts: int
    preload_ok: int
    preload_failed: int
    useful_preloads: int = Field(description="预读成功且最终入选、被直接复用的门店数")
    wasted_attempts: int = Field(description="预读发起后该店最终未入选（含读取失败）的次数")
    quota_remaining: int


class QueryResponse(BaseModel):
    ok: bool = True
    query_id: str
    region: str
    preload_quota: int
    elapsed_ms: float = Field(description="整次查询端到端耗时")
    dim_barrier_ms: float = Field(description="两片维表都加载完成的时刻（相对查询开始）")
    preload_wall_ms: float = Field(description="预读循环自身运行时长")
    selected_count: int
    total_sales_amount: float
    stores: list[StoreSales]
    read_files: list[str] = Field(description="本次查询实际发起过读取的全部明细文件名（含未入选/失败）")
    total_bytes_read: int = Field(description="本次查询全部明细实读字节数之和（增量续读时远小于文件总大小）")
    detail_reads: list[DetailReadInfo]
    attempts: list[AttemptEvent]
    preload_summary: PreloadSummary


class QueryErrorResponse(BaseModel):
    ok: bool = False
    query_id: str
    region: str
    preload_quota: int
    elapsed_ms: float
    error: str
    failed_targets: list[str]
    attempts: list[AttemptEvent]
    detail_reads: list[DetailReadInfo]
    quota_used: int
