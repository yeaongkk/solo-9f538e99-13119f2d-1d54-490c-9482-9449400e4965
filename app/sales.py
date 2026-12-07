"""门店销售明细读取与汇总（带跨查询增量汇总缓存）。

每家门店对应 data/sales/<store_id>.csv 一个文件。明细只按既有单行 CSV 格式
追加（补录流水）；更正由上游整份原子替换（先写临时文件再 rename 换档）。

增量汇总规则（与需求逐条对应）：

- 进程级缓存记录每份明细的「文件版本 + 已汇总字节偏移 + 累计聚合（整数分）」；
- 首次查询或换档后全量汇总；同一文件版本续查只读
  ``[已汇总偏移, 起读时文件长度)`` 区间里尚未汇总的字节；
- 文件版本 = ``(st_dev, st_ino)``：追加不改变版本（续读）；原子替换换 inode，
  即使同名等长也视为新版本，整份重算；
- 末尾一行写出换行符后才计入：每次只汇总到最后一个 ``\\n`` 为止的完整行，
  未换行的半截行留在原偏移之后，等下次续读；
- 每次汇总以起读时 stat 到的版本与字节长度为准；读完后复核 stat，读取期间
  文件被改/换档则本次作废重读（限 3 次）；缓存世代单调递增，旧世代读取
  晚完成的提交一律拒绝，不覆盖新版汇总；
- 坏行或读盘失败时不提交、缓存偏移保持不动（保留原续读位置）；故障注入
  （延迟/失败）语义与原来一致。
"""
from __future__ import annotations

import asyncio
import csv
import io
import threading
from dataclasses import dataclass
from pathlib import Path

from .config import SALES_DIR
from .faults import FaultRegistry

EXPECTED_COLS = 6
AMOUNT_COL = 5
MAX_REREAD_ATTEMPTS = 3


class DetailReadError(RuntimeError):
    """单店明细文件读取失败（含故障注入、文件缺失、坏行、读盘错误）。"""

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
    bytes_read: int         # 本次实读字节数（含尚未计入的半截行字节）
    read_mode: str          # full=首次/换档后全量；incremental=从已汇总偏移续读
    file_size: int          # 起读时 stat 到的文件字节长度
    aggregated_offset: int  # 本次汇总到的字节位置（<= file_size，半截行不计）


def detail_path(store_id: str) -> Path:
    return SALES_DIR / f"{store_id}.csv"


def list_detail_store_ids() -> list[str]:
    """磁盘上实际存在明细文件的门店（预读候选全集），按文件名排序。"""
    if not SALES_DIR.exists():
        return []
    return sorted(p.stem for p in SALES_DIR.glob("*.csv") if p.is_file())


# ---------------------------------------------------------------- 增量汇总缓存
@dataclass(frozen=True)
class FileVersion:
    """文件版本：设备号 + inode。追加不变；原子替换（rename）换 inode -> 新版本。"""

    dev: int
    ino: int


@dataclass
class _FileState:
    version: FileVersion
    generation: int          # 该版本的世代号（单调递增，换档即 +1）
    offset: int = 0          # 已汇总到的字节偏移（只含完整行）
    amount_cents: int = 0    # 截至 offset 的销售额累计（整数分，避免浮点漂移）
    order_count: int = 0


@dataclass(frozen=True)
class ReadBase:
    """一次读取的起点：从哪个偏移、基于什么累计值、属于哪个世代。"""

    offset: int
    amount_cents: int
    order_count: int
    generation: int


class IncrementalSalesCache:
    """进程级增量汇总缓存（线程安全）。

    ``begin`` 在起读时登记：版本未变且文件未变短 -> 返回既有进度（增量）；
    版本变了（换档，含同名等长）或文件变短 -> 分配新世代并立即占位（全量），
    此后旧世代读取晚完成的 ``commit`` 会被拒绝，保证不覆盖新版汇总。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, _FileState] = {}

    def begin(self, path: Path, version: FileVersion, size: int) -> ReadBase:
        key = str(path)
        with self._lock:
            state = self._states.get(key)
            if state is not None and state.version == version and size >= state.offset:
                return ReadBase(
                    offset=state.offset,
                    amount_cents=state.amount_cents,
                    order_count=state.order_count,
                    generation=state.generation,
                )
            generation = (state.generation + 1) if state is not None else 1
            self._states[key] = _FileState(version=version, generation=generation)
            return ReadBase(offset=0, amount_cents=0, order_count=0,
                            generation=generation)

    def commit(self, path: Path, generation: int, version: FileVersion,
               offset: int, amount_cents: int, order_count: int) -> bool:
        """提交一次汇总结果；仅当世代未落后且进度更新时才生效。"""
        key = str(path)
        with self._lock:
            state = self._states.get(key)
            if state is None or generation < state.generation:
                return False  # 旧版读取晚完成：不覆盖新版汇总
            if offset <= state.offset:
                return False  # 已有同世代的更新进度（并发续读），保留更远的
            state.version = version
            state.offset = offset
            state.amount_cents = amount_cents
            state.order_count = order_count
            return True

    def snapshot(self) -> dict[str, dict[str, object]]:
        with self._lock:
            return {
                path: {
                    "generation": s.generation,
                    "version": {"dev": s.version.dev, "ino": s.version.ino},
                    "aggregated_offset": s.offset,
                    "sales_amount": round(s.amount_cents / 100.0, 2),
                    "order_count": s.order_count,
                }
                for path, s in sorted(self._states.items())
            }

    def reset(self) -> None:
        with self._lock:
            self._states.clear()


# 进程级单例：所有查询共享同一份增量汇总进度。
incremental_cache = IncrementalSalesCache()


# ---------------------------------------------------------------- 解析
def _amount_to_cents(text: str) -> int:
    """把 '123.45' 精确转成整数分（不经过 float，分段累加与全量一致）。"""
    s = text.strip()
    negative = s.startswith("-")
    if negative:
        s = s[1:]
    int_part, dot, frac = s.partition(".")
    if not int_part.isdigit() or (dot and not frac.isdigit()):
        raise ValueError(f"非法金额: {text!r}")
    frac = (frac + "00")[:2] if dot else "00"
    cents = int(int_part) * 100 + int(frac)
    return -cents if negative else cents


def _parse_complete_lines(data: bytes, skip_header: bool,
                          store_id: str) -> tuple[int, int, int]:
    """解析 data 中所有以换行符结尾的完整行。

    返回 (consumed_bytes, amount_cents, order_count)：consumed 为最后一个
    ``\\n`` 之后的位置，末尾未换行的半截行不计入（留待下次续读）。
    坏行（列数不符、金额非法、空行）抛 DetailReadError，调用方不提交缓存。
    """
    last_nl = data.rfind(b"\n")
    consumed = last_nl + 1
    if consumed == 0:
        return 0, 0, 0
    text = data[:consumed].decode("utf-8")  # UnicodeDecodeError 由上层包装
    amount_cents = 0
    order_count = 0
    reader = csv.reader(io.StringIO(text))
    for lineno, row in enumerate(reader, start=1):
        if skip_header and lineno == 1:
            continue  # 全量读时首行为表头，跳过（与旧 DictReader 行为一致）
        if not row:
            raise DetailReadError(store_id, f"坏行（第 {lineno} 行）：空行")
        if len(row) != EXPECTED_COLS:
            raise DetailReadError(
                store_id,
                f"坏行（第 {lineno} 行）：列数 {len(row)} != {EXPECTED_COLS}：{row!r}",
            )
        try:
            amount_cents += _amount_to_cents(row[AMOUNT_COL])
        except ValueError as exc:
            raise DetailReadError(
                store_id, f"坏行（第 {lineno} 行）：金额非法 {row[AMOUNT_COL]!r}"
            ) from exc
        order_count += 1
    return consumed, amount_cents, order_count


def _read_exact(f, n: int) -> bytes:
    """读满 n 字节或到 EOF（EOF 提前说明文件被截短，由读后 stat 复核发现）。"""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = f.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _stat_version_size(path: Path) -> tuple[FileVersion, int]:
    st = path.stat()
    return FileVersion(dev=st.st_dev, ino=st.st_ino), st.st_size


def aggregate_sales_file(store_id: str) -> SalesAggregate:
    """读取并汇总一店明细：同版本续读增量字节，换档/首查全量。

    每次汇总以起读时 stat 的版本与字节长度为准；读后复核 stat，读取期间
    文件变化则作废重读。坏行/读盘失败抛 DetailReadError，缓存偏移不动。
    """
    path = detail_path(store_id)
    for _attempt in range(MAX_REREAD_ATTEMPTS):
        version, size = _stat_version_size(path)  # FileNotFoundError 上抛
        base = incremental_cache.begin(path, version, size)
        with path.open("rb") as f:  # OSError（读盘失败）由上层包装
            f.seek(base.offset)
            data = _read_exact(f, size - base.offset)
        version_after, size_after = _stat_version_size(path)
        if (version_after, size_after) != (version, size):
            continue  # 读取期间文件被改/换档：本次作废，按最新版本重读
        consumed, cents, count = _parse_complete_lines(
            data, skip_header=(base.offset == 0), store_id=store_id
        )
        agg_offset = base.offset + consumed
        total_cents = base.amount_cents + cents
        total_count = base.order_count + count
        incremental_cache.commit(
            path, base.generation, version, agg_offset, total_cents, total_count
        )
        return SalesAggregate(
            store_id=store_id,
            file_name=path.name,
            path=str(path),
            sales_amount=round(total_cents / 100.0, 2),
            order_count=total_count,
            bytes_read=len(data),
            read_mode="full" if base.offset == 0 else "incremental",
            file_size=size,
            aggregated_offset=agg_offset,
        )
    raise DetailReadError(
        store_id, f"明细文件 {store_id}.csv 在读取期间持续变化，放弃本次读取"
    )


async def read_sales_detail(store_id: str, registry: FaultRegistry) -> SalesAggregate:
    """按该店生效的故障配置模拟扫描延迟/失败，然后在线程池中做增量汇总。"""
    fault = registry.detail_fault(store_id)
    if fault.delay_ms > 0:
        await asyncio.sleep(fault.delay_ms / 1000.0)
    if fault.fail:
        raise DetailReadError(
            store_id, f"明细文件 {store_id}.csv 读取失败（故障注入 fail=true）"
        )
    try:
        return await asyncio.to_thread(aggregate_sales_file, store_id)
    except FileNotFoundError as exc:
        raise DetailReadError(store_id, f"明细文件不存在: {detail_path(store_id)}") from exc
    except DetailReadError:
        raise
    except (csv.Error, UnicodeDecodeError, OSError) as exc:
        raise DetailReadError(store_id, f"明细文件解析失败: {type(exc).__name__}: {exc}") from exc
