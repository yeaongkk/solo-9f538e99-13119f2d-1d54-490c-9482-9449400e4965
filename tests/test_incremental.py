"""增量汇总端到端测试：首查全量、续查增量、半截行、换档重算、失败保留续读位置。

每个用例用独立的临时明细目录（monkeypatch app.sales.SALES_DIR），不动共享数据。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import sales as sales_mod
from app.main import app

STORE_IDS = [f"S00{i}" for i in range(1, 9)]
HUADONG = ["S001", "S003", "S005", "S008"]
BASE_AMOUNTS = ["10.00", "20.00", "30.50", "40.25", "50.00"]  # 每店合计 150.75


def make_csv(store_id: str, amounts: list[str]) -> str:
    lines = ["order_id,store_id,order_date,product,quantity,amount"]
    for i, amount in enumerate(amounts, start=1):
        lines.append(f"{store_id}-O{i:06d},{store_id},2026-12-01,拿铁,2,{amount}")
    return "\n".join(lines) + "\n"


def truth_of(path: Path) -> float:
    total = 0.0
    for ln in path.read_text(encoding="utf-8").splitlines()[1:]:
        if ln:
            total += float(ln.rsplit(",", 1)[1])
    return round(total, 2)


def region_truth(sales_dir: Path) -> float:
    return round(sum(truth_of(sales_dir / f"{sid}.csv") for sid in HUADONG), 2)


def rotate_amounts(text: str) -> str:
    """等长数字旋转（d -> (d+1)%10）：同名等长、内容不同的换档内容。"""
    out: list[str] = []
    for ln in text.splitlines():
        if not ln or ln.startswith("order_id,"):
            out.append(ln)
            continue
        cols = ln.split(",")
        cols[5] = "".join(
            str((int(ch) + 1) % 10) if ch.isdigit() else ch for ch in cols[5]
        )
        out.append(",".join(cols))
    return "\n".join(out) + "\n"


def atomic_replace(path: Path, content: str) -> None:
    tmp = path.with_name(path.stem + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


@pytest.fixture()
def sales_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "sales"
    d.mkdir()
    for sid in STORE_IDS:
        (d / f"{sid}.csv").write_text(make_csv(sid, BASE_AMOUNTS), encoding="utf-8")
    monkeypatch.setattr(sales_mod, "SALES_DIR", d)
    return d


@pytest.fixture()
def client(sales_dir: Path):
    with TestClient(app) as c:
        c.post("/control/reset")
        c.post("/control/cache/reset")
        yield c
        c.post("/control/reset")
        c.post("/control/cache/reset")


def query(client: TestClient, region: str = "华东", quota: int = 0):
    return client.post("/api/query", json={"region": region, "preload_quota": quota})


def detail(body: dict, sid: str) -> dict:
    return next(d for d in body["detail_reads"] if d["store_id"] == sid)


def store(body: dict, sid: str) -> dict:
    return next(s for s in body["stores"] if s["store_id"] == sid)


def cache_entry(client: TestClient, sales_dir: Path, sid: str) -> dict:
    entries = client.get("/control/cache").json()["entries"]
    return entries[str(sales_dir / f"{sid}.csv")]


# ---------------------------------------------------------------- 基本增量语义
def test_first_full_then_incremental_zero_bytes(client: TestClient, sales_dir: Path) -> None:
    size = (sales_dir / "S001.csv").stat().st_size
    total_size = sum((sales_dir / f"{sid}.csv").stat().st_size for sid in HUADONG)

    r1 = query(client)
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    d1 = detail(b1, "S001")
    assert d1["read_mode"] == "full" and d1["bytes_read"] == size
    assert b1["total_bytes_read"] == total_size
    assert b1["total_sales_amount"] == region_truth(sales_dir)

    r2 = query(client)
    b2 = r2.json()
    d2 = detail(b2, "S001")
    assert d2["read_mode"] == "incremental" and d2["bytes_read"] == 0
    assert b2["total_bytes_read"] == 0
    assert b2["total_sales_amount"] == b1["total_sales_amount"]


def test_append_then_incremental_read_only_new_bytes(client: TestClient, sales_dir: Path) -> None:
    query(client)
    p = sales_dir / "S001.csv"
    size_before = p.stat().st_size
    with p.open("a", encoding="utf-8") as f:
        f.write("S001-O000006,S001,2026-12-02,美式,1,60.00\n")
        f.write("S001-O000007,S001,2026-12-02,可颂,1,1.25\n")
    appended = p.stat().st_size - size_before

    r = query(client)
    assert r.status_code == 200, r.text
    b = r.json()
    d = detail(b, "S001")
    assert d["read_mode"] == "incremental"
    assert d["bytes_read"] == appended
    s = store(b, "S001")
    assert s["sales_amount"] == 212.00  # 150.75 + 61.25
    assert s["order_count"] == 7
    assert b["total_sales_amount"] == region_truth(sales_dir)


def test_partial_line_counts_only_after_newline(client: TestClient, sales_dir: Path) -> None:
    query(client)
    p = sales_dir / "S001.csv"
    offset0 = cache_entry(client, sales_dir, "S001")["aggregated_offset"]

    partial = "S001-O000006,S001,2026-12-02,美式,1,9.90"  # 未写出换行符
    with p.open("a", encoding="utf-8") as f:
        f.write(partial)

    b1 = query(client).json()
    d1 = detail(b1, "S001")
    assert b1["total_sales_amount"] == 603.00  # 半截行不计入
    assert d1["bytes_read"] == len(partial.encode())  # 实读含半截行字节
    assert cache_entry(client, sales_dir, "S001")["aggregated_offset"] == offset0

    with p.open("a", encoding="utf-8") as f:
        f.write("\n")  # 补出换行符 -> 半截行成为完整行
    b2 = query(client).json()
    d2 = detail(b2, "S001")
    s2 = store(b2, "S001")
    assert s2["sales_amount"] == 160.65  # 150.75 + 9.90
    assert s2["order_count"] == 6
    assert d2["bytes_read"] == len(partial.encode()) + 1
    assert b2["total_sales_amount"] == region_truth(sales_dir)


def test_same_length_atomic_replace_recomputes(client: TestClient, sales_dir: Path) -> None:
    query(client)
    p = sales_dir / "S001.csv"
    old_text = p.read_text(encoding="utf-8")
    new_text = rotate_amounts(old_text)
    assert len(new_text.encode()) == len(old_text.encode())  # 同名等长
    atomic_replace(p, new_text)
    assert p.stat().st_size == len(old_text.encode())

    b = query(client).json()
    d = detail(b, "S001")
    s = store(b, "S001")
    assert d["read_mode"] == "full"  # 换档 -> 整份重算
    assert d["bytes_read"] == p.stat().st_size
    assert s["sales_amount"] == truth_of(p)
    assert s["sales_amount"] != 150.75
    assert b["total_sales_amount"] == region_truth(sales_dir)


# ---------------------------------------------------------------- 失败保留续读位置
def test_bad_line_keeps_resume_position(client: TestClient, sales_dir: Path) -> None:
    query(client)
    p = sales_dir / "S001.csv"
    offset0 = cache_entry(client, sales_dir, "S001")["aggregated_offset"]

    with p.open("a", encoding="utf-8") as f:
        f.write("BROKEN,LINE\n")
    r = query(client)
    assert r.status_code == 502
    assert "S001" in r.json()["failed_targets"]
    # 坏行：续读位置不动
    assert cache_entry(client, sales_dir, "S001")["aggregated_offset"] == offset0

    atomic_replace(p, make_csv("S001", BASE_AMOUNTS))  # 上游整份替换修复
    r2 = query(client)
    assert r2.status_code == 200
    assert detail(r2.json(), "S001")["read_mode"] == "full"
    assert r2.json()["total_sales_amount"] == region_truth(sales_dir)


def test_injected_read_failure_keeps_resume_position(client: TestClient, sales_dir: Path) -> None:
    query(client)
    p = sales_dir / "S001.csv"
    offset0 = cache_entry(client, sales_dir, "S001")["aggregated_offset"]
    size0 = p.stat().st_size
    with p.open("a", encoding="utf-8") as f:
        f.write("S001-O000006,S001,2026-12-02,美式,1,60.00\n")
    appended = p.stat().st_size - size0

    client.put("/control/details/S001", json={"fail": True})
    r = query(client)
    assert r.status_code == 502
    assert "S001" in r.json()["failed_targets"]
    assert cache_entry(client, sales_dir, "S001")["aggregated_offset"] == offset0

    client.put("/control/details/S001", json={"fail": False})
    r2 = query(client)
    assert r2.status_code == 200
    d2 = detail(r2.json(), "S001")
    assert d2["read_mode"] == "incremental" and d2["bytes_read"] == appended
    assert r2.json()["total_sales_amount"] == region_truth(sales_dir)


def test_response_marks_bytes_read_per_detail(client: TestClient, sales_dir: Path) -> None:
    client.put("/control/details/S003", json={"fail": True})
    r = query(client)
    assert r.status_code == 502
    reads = {d["store_id"]: d for d in r.json()["detail_reads"]}
    assert reads["S003"]["bytes_read"] == 0 and reads["S003"]["read_mode"] is None
    assert reads["S001"]["bytes_read"] == (sales_dir / "S001.csv").stat().st_size
    assert reads["S001"]["read_mode"] == "full"


# ---------------------------------------------------------------- 并发换档
def test_stale_read_finishing_late_cannot_overwrite_newer(
    client: TestClient, sales_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧版读取晚完成不能覆盖新版汇总（通过真实读取路径 + commit 关卡验证）。"""
    query(client)  # 基线：缓存 V1
    p = sales_dir / "S001.csv"
    with p.open("a", encoding="utf-8") as f:
        f.write("S001-O000006,S001,2026-12-02,美式,1,60.00\n")
    v1_region_total = region_truth(sales_dir)  # 旧版 + 补录 = 663.00

    # 卡住 S001 的第一次 commit，制造“旧版读取在途、换档先完成”的时序
    orig_commit = sales_mod.IncrementalSalesCache.commit
    commit_started = threading.Event()
    allow_commit = threading.Event()
    blocked = {"used": False}

    def slow_commit(self, path, generation, version, offset, cents, count):
        if Path(path).name == "S001.csv" and not blocked["used"]:
            blocked["used"] = True
            commit_started.set()
            allow_commit.wait(timeout=10)
        return orig_commit(self, path, generation, version, offset, cents, count)

    monkeypatch.setattr(sales_mod.IncrementalSalesCache, "commit", slow_commit)

    result_a: dict = {}

    def query_a() -> None:
        r = client.post("/api/query", json={"region": "华东", "preload_quota": 0})
        result_a["status"] = r.status_code
        result_a["body"] = r.json()

    thread = threading.Thread(target=query_a)
    thread.start()
    assert commit_started.wait(timeout=10), "慢查询未进入 commit 关卡"

    # 换档：原子替换 S001 为全新内容；另一查询按新版完成汇总
    atomic_replace(p, make_csv("S001", ["99.90", "88.80", "77.70"]))
    r_b = query(client)
    assert r_b.status_code == 200
    v2_region_total = region_truth(sales_dir)
    assert r_b.json()["total_sales_amount"] == v2_region_total

    allow_commit.set()
    thread.join(timeout=10)

    # A 的响应是它自己读到的一致性旧版快照；但其晚完成的 commit 必须被拒绝
    assert result_a["status"] == 200
    assert result_a["body"]["total_sales_amount"] == v1_region_total
    entry = cache_entry(client, sales_dir, "S001")
    assert entry["generation"] == 2
    assert entry["sales_amount"] == truth_of(p)

    # 再查：稳定在新版，续读 0 字节
    b_c = query(client).json()
    assert b_c["total_sales_amount"] == v2_region_total
    assert detail(b_c, "S001")["read_mode"] == "incremental"
    assert detail(b_c, "S001")["bytes_read"] == 0


def test_concurrent_queries_during_replace_stay_consistent(
    client: TestClient, sales_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读取期间换档：读后复核 stat 发现版本变化，作废重读新版。"""
    query(client)
    p = sales_dir / "S001.csv"

    orig_begin = sales_mod.IncrementalSalesCache.begin
    begin_started = threading.Event()
    allow_read = threading.Event()
    blocked = {"used": False}

    def slow_begin(self, path, version, size):
        result = orig_begin(self, path, version, size)
        if Path(path).name == "S001.csv" and not blocked["used"]:
            blocked["used"] = True
            begin_started.set()
            allow_read.wait(timeout=10)  # begin 后、读盘前换档
        return result

    monkeypatch.setattr(sales_mod.IncrementalSalesCache, "begin", slow_begin)

    result_a: dict = {}

    def query_a() -> None:
        r = client.post("/api/query", json={"region": "华东", "preload_quota": 0})
        result_a["status"] = r.status_code
        result_a["body"] = r.json()

    thread = threading.Thread(target=query_a)
    thread.start()
    assert begin_started.wait(timeout=10)
    atomic_replace(p, make_csv("S001", ["1.00", "2.00", "3.00"]))
    allow_read.set()
    thread.join(timeout=10)

    # 读后复核发现换档 -> 重读新版 -> 响应与缓存都是新版真值
    assert result_a["status"] == 200
    assert result_a["body"]["total_sales_amount"] == region_truth(sales_dir)
    assert cache_entry(client, sales_dir, "S001")["sales_amount"] == truth_of(p)


# ---------------------------------------------------------------- 缓存/解析单元语义
def test_cache_rejects_stale_generation_commit(tmp_path: Path) -> None:
    cache = sales_mod.IncrementalSalesCache()
    p = tmp_path / "S001.csv"
    v1 = sales_mod.FileVersion(dev=1, ino=100)
    v2 = sales_mod.FileVersion(dev=1, ino=101)  # 换档：inode 变化

    b1 = cache.begin(p, v1, 1000)
    assert b1.generation == 1 and b1.offset == 0
    assert cache.commit(p, b1.generation, v1, 1000, 15075, 5)

    b2 = cache.begin(p, v1, 1060)  # 同版本续读
    assert b2.generation == 1 and b2.offset == 1000

    b3 = cache.begin(p, v2, 900)  # 换档 -> 新世代
    assert b3.generation == 2 and b3.offset == 0

    assert not cache.commit(p, b2.generation, v1, 1060, 15175, 6)  # 旧版晚完成被拒
    assert cache.commit(p, b3.generation, v2, 900, 26640, 3)  # 新版生效
    snap = cache.snapshot()[str(p)]
    assert snap["generation"] == 2
    assert snap["aggregated_offset"] == 900
    assert snap["sales_amount"] == 266.40
    assert not cache.commit(p, 2, v2, 500, 100, 1)  # 同世代更小进度不回退
    assert cache.snapshot()[str(p)]["aggregated_offset"] == 900


def test_amount_to_cents_exact() -> None:
    f = sales_mod._amount_to_cents
    assert f("10.00") == 1000
    assert f("0.01") == 1
    assert f("33.3") == 3330
    assert f("143.76") == 14376
    assert f("-2.50") == -250
    with pytest.raises(ValueError):
        f("abc")


def test_parse_complete_lines_skips_partial_tail() -> None:
    full = make_csv("S001", ["10.00", "20.00"])
    partial = "S001-O000003,S001,2026-12-01,美式,1,9.90"  # 无换行
    data = (full + partial).encode("utf-8")
    consumed, cents, count = sales_mod._parse_complete_lines(
        data, skip_header=True, store_id="S001"
    )
    assert consumed == len(full.encode("utf-8"))
    assert cents == 3000 and count == 2


def test_parse_bad_line_raises() -> None:
    data = make_csv("S001", ["10.00"]).encode() + b"BROKEN,LINE\n"
    with pytest.raises(sales_mod.DetailReadError):
        sales_mod._parse_complete_lines(data, skip_header=True, store_id="S001")


def test_parse_handles_crlf_lines() -> None:
    # 在产明细由 csv.writer 生成，行尾为 \r\n；解析必须剥掉 \r 再取金额
    data = ("order_id,store_id,order_date,product,quantity,amount\r\n"
            "S001-O000001,S001,2026-12-01,拿铁,2,10.00\r\n"
            "S001-O000002,S001,2026-12-01,美式,1,20.50\r\n").encode("utf-8")
    consumed, cents, count = sales_mod._parse_complete_lines(
        data, skip_header=True, store_id="S001"
    )
    assert consumed == len(data)
    assert cents == 3050 and count == 2
