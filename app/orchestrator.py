"""查询编排：维表两片并发加载 + 额度内预读 + 确认后读取 + 失败语义。

时序与规则（与需求逐条对应）：

1. 查询开始即并发发起两片维表读取（各自带独立延迟/故障），同时启动预读循环。
2. 预读循环只挑选状态为 ``unknown``（两片维表尚未给出该店结论）且尚未发起过
   读取的门店；每发起一次明细读取就扣 1 个额度，读取失败也扣（扣减发生在发起时）。
   预读器用一个串行扫描协程逐份扫，额度 = 最多主动扫描的文件数。
3. 任一片维表加载完成后立即把该片门店置为 selected / rejected：
   - 入选门店：若预读已经发起过该店，则复用同一次读取（每店只读一次、只汇总一次）；
     否则立刻发起“确认后读取”（不占预读额度），并与另一片维表的等待重叠。
   - 未入选门店：之后不再发起该店读取；若预读的读取已在途，任其结束但结果弃用。
4. 两片维表都成功后：补齐没有维表记录的明细店（按未入选处理），等待全部已发起读取。
5. 任一片维表失败，或任一“最终入选”门店的明细读取失败 -> 整次查询报错（502）。
   未入选门店的坏文件只进审计，不影响成功结果。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field

from . import dim as dim_mod
from . import sales as sales_mod
from .config import SHARD_IDS
from .faults import FaultRegistry
from .models import (
    AttemptEvent,
    DetailReadInfo,
    PreloadSummary,
    QueryErrorResponse,
    QueryResponse,
    StoreSales,
)

STATUS_UNKNOWN = "unknown"
STATUS_SELECTED = "selected"
STATUS_REJECTED = "rejected"


class QueryFailed(Exception):
    """整次查询失败：维表分片或入选明细读取失败。"""

    def __init__(self, body: QueryErrorResponse):
        super().__init__(body.error)
        self.body = body


@dataclass
class DetailOutcome:
    store_id: str
    phase: str  # preload | confirmed —— 该店唯一一次读取的发起阶段
    quota_charged: bool
    started_offset_ms: float
    task: asyncio.Task | None = None
    ok: bool = False
    agg: sales_mod.SalesAggregate | None = None
    error: str | None = None
    duration_ms: float = 0.0


class QueryOrchestrator:
    def __init__(self, region: str, quota: int, registry: FaultRegistry):
        self.query_id = uuid.uuid4().hex[:12]
        self.region = region
        self.quota_limit = max(0, quota)
        self.registry = registry

        self._t0 = time.perf_counter()
        self._seq = 0
        self._lock = asyncio.Lock()

        # 候选全集 = 磁盘上实际存在的明细文件；初始状态全部“尚未确认”。
        self.status: dict[str, str] = {
            sid: STATUS_UNKNOWN for sid in sales_mod.list_detail_store_ids()
        }
        # 维表行里的门店元数据（store_name 等）。
        self.dim_meta: dict[str, dict[str, str]] = {}

        self.outcomes: dict[str, DetailOutcome] = {}
        self.attempts: list[AttemptEvent] = []

        self.quota_used = 0
        self.dims_done = False
        self.dim_barrier_ms = 0.0
        self.preload_wall_ms = 0.0

        self._dim_tasks: list[asyncio.Task] = []
        self._preload_task: asyncio.Task | None = None

    # ---------------------------------------------------------------- 计时/审计
    def _elapsed_ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000.0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _record_attempt(self, *, target_type: str, target: str, phase: str,
                        quota_charged: bool, ok: bool, start_offset_ms: float,
                        duration_ms: float, error: str | None) -> None:
        self.attempts.append(AttemptEvent(
            seq=self._next_seq(),
            target_type=target_type,
            target=target,
            phase=phase,  # type: ignore[arg-type]
            quota_charged=quota_charged,
            ok=ok,
            start_offset_ms=round(start_offset_ms, 2),
            duration_ms=round(duration_ms, 2),
            error=error,
        ))

    # ------------------------------------------------------------ 明细读取（每店一次）
    def _start_detail_read(self, store_id: str, phase: str,
                           charge_quota: bool) -> DetailOutcome:
        """发起某店的唯一一次明细读取；若已发起过则复用既有 outcome/task。

        调用方在预读路径上需持有 self._lock，以保证“选店 + 扣额度 + 登记”原子。
        """
        existing = self.outcomes.get(store_id)
        if existing is not None:
            return existing

        outcome = DetailOutcome(
            store_id=store_id,
            phase=phase,
            quota_charged=charge_quota,
            started_offset_ms=self._elapsed_ms(),
        )
        if charge_quota:
            self.quota_used += 1
        outcome.task = asyncio.create_task(self._run_detail_read(outcome))
        self.outcomes[store_id] = outcome
        return outcome

    async def _run_detail_read(self, outcome: DetailOutcome) -> DetailOutcome:
        start_perf = time.perf_counter()
        start_offset = outcome.started_offset_ms
        try:
            agg = await sales_mod.read_sales_detail(outcome.store_id, self.registry)
            outcome.agg = agg
            outcome.ok = True
        except asyncio.CancelledError:
            outcome.error = "读取被取消（查询因维表失败而中止）"
            raise
        except Exception as exc:  # 任何读取失败都固化到 outcome，由最终判定决定是否报错
            outcome.ok = False
            outcome.error = f"{type(exc).__name__}: {exc}"
        finally:
            outcome.duration_ms = (time.perf_counter() - start_perf) * 1000.0
            self._record_attempt(
                target_type="detail", target=outcome.store_id,
                phase=outcome.phase, quota_charged=outcome.quota_charged,
                ok=outcome.ok, start_offset_ms=start_offset,
                duration_ms=outcome.duration_ms, error=outcome.error,
            )
        return outcome

    # ---------------------------------------------------------------- 维表分片
    async def _load_and_apply_shard(self, shard_id: int) -> list[dict[str, str]]:
        start_perf = time.perf_counter()
        start_offset = self._elapsed_ms()
        try:
            rows = await dim_mod.load_dim_shard(shard_id, self.registry)
        except Exception as exc:
            duration = (time.perf_counter() - start_perf) * 1000.0
            self._record_attempt(
                target_type="dim_shard", target=str(shard_id), phase="dim",
                quota_charged=False, ok=False, start_offset_ms=start_offset,
                duration_ms=duration, error=f"{type(exc).__name__}: {exc}",
            )
            raise

        duration = (time.perf_counter() - start_perf) * 1000.0
        self._record_attempt(
            target_type="dim_shard", target=str(shard_id), phase="dim",
            quota_charged=False, ok=True, start_offset_ms=start_offset,
            duration_ms=duration, error=None,
        )
        await self._apply_shard_rows(rows)
        return rows

    async def _apply_shard_rows(self, rows: list[dict[str, str]]) -> None:
        """分片到达后一次性更新该片所有门店状态，并为入选店立即发起确认读取。"""
        async with self._lock:
            for row in rows:
                sid = (row.get("store_id") or "").strip()
                if not sid:
                    continue
                self.dim_meta[sid] = row
                if sid not in self.status:
                    # 维表中存在但磁盘上没有明细文件的门店：先登记，后续按无明细处理。
                    self.status[sid] = STATUS_UNKNOWN

                if (row.get("region") or "").strip() == self.region:
                    self.status[sid] = STATUS_SELECTED
                    # 已被预读发起过则复用；否则立即发起确认后读取（不占额度）。
                    self._start_detail_read(sid, phase="confirmed", charge_quota=False)
                else:
                    self.status[sid] = STATUS_REJECTED

    # ---------------------------------------------------------------- 预读循环
    def _pick_candidate_locked(self) -> str | None:
        """按文件名确定性顺序挑选一个“未确认且尚未发起读取”的门店。"""
        for sid in sorted(self.status):
            if self.status[sid] == STATUS_UNKNOWN and sid not in self.outcomes:
                return sid
        return None

    async def _preload_loop(self) -> None:
        # 串行扫描模型：一个预读 worker 逐份打开文件；额度按发起份数计。
        start_perf = time.perf_counter()
        try:
            while True:
                async with self._lock:
                    if self.dims_done:
                        return
                    if self.quota_used >= self.quota_limit:
                        return
                    candidate = self._pick_candidate_locked()
                    if candidate is None:
                        return
                    outcome = self._start_detail_read(
                        candidate, phase="preload", charge_quota=True
                    )
                # 等待本次 speculative 读取结束后再 claim 下一份（失败也已扣额度）。
                await outcome.task
        finally:
            # 只统计预读循环自身的运行时长（不含主流程等待两片维表屏障的时间）。
            self.preload_wall_ms = (time.perf_counter() - start_perf) * 1000.0

    # ---------------------------------------------------------------- 主流程
    async def run(self) -> QueryResponse:
        self._dim_tasks = [
            asyncio.create_task(self._load_and_apply_shard(shard_id))
            for shard_id in SHARD_IDS
        ]
        self._preload_task = asyncio.create_task(self._preload_loop())

        # 两片维表都等待（return_exceptions 保证失败时另一片也走完，审计完整）。
        dim_results = await asyncio.gather(*self._dim_tasks, return_exceptions=True)
        self.dim_barrier_ms = self._elapsed_ms()
        dim_errors = [r for r in dim_results if isinstance(r, Exception)]
        self.dims_done = True

        if self._preload_task is not None:
            await self._preload_task

        if dim_errors:
            # 维表失败：取消在途明细读取，整次查询报错。
            for outcome in self.outcomes.values():
                if outcome.task is not None and not outcome.task.done():
                    outcome.task.cancel()
            await asyncio.gather(
                *(o.task for o in self.outcomes.values() if o.task is not None),
                return_exceptions=True,
            )
            failed_targets = [
                a.target for a in self.attempts
                if not a.ok and a.target_type == "dim_shard"
            ]
            body = self._error_body(
                message="维表分片读取失败，整次查询中止："
                        + "；".join(str(e) for e in dim_errors),
                failed_targets=failed_targets or ["dim_shard"],
            )
            raise QueryFailed(body)

        # 维表已齐：维表中从未出现的明细店无法入选，按未入选处理（不会再发起读取）。
        async with self._lock:
            for sid, status in list(self.status.items()):
                if status == STATUS_UNKNOWN:
                    self.status[sid] = STATUS_REJECTED

        # 等待所有已发起的明细读取结束（含未入选店的预读，用于审计）。
        if self.outcomes:
            await asyncio.gather(
                *(o.task for o in self.outcomes.values() if o.task is not None),
                return_exceptions=True,
            )

        selected_ids = sorted(
            sid for sid, status in self.status.items() if status == STATUS_SELECTED
        )

        # 入选门店必须有一次成功读取，否则整次查询报错。
        failed_selected: list[str] = []
        stores: list[StoreSales] = []
        for sid in selected_ids:
            outcome = self.outcomes.get(sid)
            if outcome is None or not outcome.ok or outcome.agg is None:
                failed_selected.append(sid)
                continue
            meta = self.dim_meta.get(sid, {})
            stores.append(StoreSales(
                store_id=sid,
                store_name=meta.get("store_name", sid),
                region=self.region,
                sales_amount=outcome.agg.sales_amount,
                order_count=outcome.agg.order_count,
                detail_file=outcome.agg.path,
                file_name=outcome.agg.file_name,
                read_phase=outcome.phase,  # type: ignore[arg-type]
                quota_charged=outcome.quota_charged,
                read_duration_ms=round(outcome.duration_ms, 2),
                cache_hit=(outcome.phase == "preload" and outcome.ok),
                read_mode=outcome.agg.read_mode,  # type: ignore[arg-type]
                bytes_read=outcome.agg.bytes_read,
            ))

        if failed_selected:
            body = self._error_body(
                message=f"入选门店明细读取失败，整次查询报错：{', '.join(failed_selected)}",
                failed_targets=failed_selected,
            )
            raise QueryFailed(body)

        return self._build_success(stores, selected_ids)

    # ---------------------------------------------------------------- 结果组装
    def _detail_read_infos(self) -> list[DetailReadInfo]:
        infos: list[DetailReadInfo] = []
        for sid in sorted(self.outcomes):
            outcome = self.outcomes[sid]
            infos.append(DetailReadInfo(
                store_id=sid,
                file_name=sales_mod.detail_path(sid).name,
                detail_file=str(sales_mod.detail_path(sid)),
                phase=outcome.phase,  # type: ignore[arg-type]
                quota_charged=outcome.quota_charged,
                ok=outcome.ok,
                selected_after_dim=(self.status.get(sid) == STATUS_SELECTED),
                duration_ms=round(outcome.duration_ms, 2),
                error=outcome.error,
                read_mode=(outcome.agg.read_mode  # type: ignore[arg-type]
                           if outcome.agg is not None else None),
                bytes_read=outcome.agg.bytes_read if outcome.agg is not None else 0,
            ))
        return infos

    def _preload_summary(self) -> PreloadSummary:
        preload_outcomes = [o for o in self.outcomes.values() if o.phase == "preload"]
        preload_ok = sum(1 for o in preload_outcomes if o.ok)
        preload_failed = len(preload_outcomes) - preload_ok
        useful = sum(
            1 for o in preload_outcomes
            if o.ok and self.status.get(o.store_id) == STATUS_SELECTED
        )
        wasted = sum(
            1 for o in preload_outcomes
            if self.status.get(o.store_id) != STATUS_SELECTED
        )
        return PreloadSummary(
            quota_limit=self.quota_limit,
            quota_used=self.quota_used,
            preload_attempts=len(preload_outcomes),
            preload_ok=preload_ok,
            preload_failed=preload_failed,
            useful_preloads=useful,
            wasted_attempts=wasted,
            quota_remaining=max(0, self.quota_limit - self.quota_used),
        )

    def _build_success(self, stores: list[StoreSales],
                       selected_ids: list[str]) -> QueryResponse:
        detail_infos = self._detail_read_infos()
        total = round(sum(s.sales_amount for s in stores), 2)
        return QueryResponse(
            query_id=self.query_id,
            region=self.region,
            preload_quota=self.quota_limit,
            elapsed_ms=round(self._elapsed_ms(), 2),
            dim_barrier_ms=round(self.dim_barrier_ms, 2),
            preload_wall_ms=round(self.preload_wall_ms, 2),
            selected_count=len(selected_ids),
            total_sales_amount=total,
            stores=stores,
            read_files=sorted({d.file_name for d in detail_infos}),
            total_bytes_read=sum(d.bytes_read for d in detail_infos),
            detail_reads=detail_infos,
            attempts=self.attempts,
            preload_summary=self._preload_summary(),
        )

    def _error_body(self, message: str, failed_targets: list[str]) -> QueryErrorResponse:
        return QueryErrorResponse(
            query_id=self.query_id,
            region=self.region,
            preload_quota=self.quota_limit,
            elapsed_ms=round(self._elapsed_ms(), 2),
            error=message,
            failed_targets=failed_targets,
            attempts=self.attempts,
            detail_reads=self._detail_read_infos(),
            quota_used=self.quota_used,
        )
