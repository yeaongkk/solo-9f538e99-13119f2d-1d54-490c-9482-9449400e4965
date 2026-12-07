"""端到端语义测试：通过 FastAPI TestClient 走完整 HTTP 链路。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

ROOT = Path(__file__).resolve().parent.parent
HUADONG = ["S001", "S003", "S005", "S008"]


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as c:
        c.post("/control/reset")
        yield c
        c.post("/control/reset")


def expected_region_total(region: str = "华东") -> float:
    data = json.loads((ROOT / "data" / "expected_totals.json").read_text(encoding="utf-8"))
    return round(sum(data[region].values()), 2)


def test_docs_and_openapi(client: TestClient) -> None:
    r = client.get("/docs")
    assert r.status_code == 200 and "Swagger" in r.text
    schema = client.get("/openapi.json").json()
    assert "/api/query" in schema["paths"]
    assert "preload_quota" in json.dumps(schema)


def test_health_and_catalog(client: TestClient) -> None:
    h = client.get("/health").json()
    assert h["status"] == "ok"
    assert set(h["detail_store_ids"]) == {f"S00{i}" for i in range(1, 9)}
    cat = client.get("/api/catalog").json()
    assert len(cat["dim_shards"]) == 2
    assert len(cat["sales_files"]) == 8


def test_query_huadong_matches_ground_truth(client: TestClient) -> None:
    r = client.post("/api/query", json={"region": "华东", "preload_quota": 0})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [s["store_id"] for s in body["stores"]] == HUADONG
    assert body["selected_count"] == 4
    assert body["total_sales_amount"] == expected_region_total()
    # 每店都有真实文件路径与销售额
    for store in body["stores"]:
        assert store["sales_amount"] > 0
        assert store["order_count"] == 2000
        assert store["file_name"].startswith("S") and store["file_name"].endswith(".csv")
    # quota=0：没有任何预读，入选读取全部在维表确认后发起
    ps = body["preload_summary"]
    assert ps["quota_used"] == 0 and ps["preload_attempts"] == 0
    assert all(d["phase"] == "confirmed" for d in body["detail_reads"])
    assert len(body["detail_reads"]) == 4  # 未入选店完全不发起读取
    # 两片维表各有一条成功审计
    dim_events = [a for a in body["attempts"] if a["target_type"] == "dim_shard"]
    assert {(a["target"], a["ok"]) for a in dim_events} == {("0", True), ("1", True)}


def test_quota_charged_for_failed_speculative_attempt_and_rejected_bad_file_harmless(
    client: TestClient,
) -> None:
    # 两片维表都延迟 400ms，保证查询开始后的窗口内所有店都是 unknown；
    # S002 是华北店（对华东不入选）且其明细被注入故障。
    client.put("/control/shards/0", json={"delay_ms": 400})
    client.put("/control/shards/1", json={"delay_ms": 400})
    client.put("/control/details/S002", json={"fail": True})

    r = client.post("/api/query", json={"region": "华东", "preload_quota": 5})
    assert r.status_code == 200, r.text
    body = r.json()

    assert [s["store_id"] for s in body["stores"]] == HUADONG
    assert body["total_sales_amount"] == expected_region_total()

    ps = body["preload_summary"]
    assert ps["quota_limit"] == 5
    assert ps["quota_used"] == 5  # 发起 5 次即扣 5，失败的 S002 也计入
    assert ps["preload_attempts"] == 5
    assert ps["preload_failed"] >= 1
    assert ps["wasted_attempts"] >= 1

    s002 = next(d for d in body["detail_reads"] if d["store_id"] == "S002")
    assert s002["ok"] is False
    assert s002["phase"] == "preload"
    assert s002["quota_charged"] is True
    assert s002["selected_after_dim"] is False
    assert "失败" in (s002["error"] or "")

    # 失败尝试在审计事件中同样带 quota_charged=true
    ev = next(a for a in body["attempts"]
              if a["target_type"] == "detail" and a["target"] == "S002")
    assert ev["ok"] is False and ev["quota_charged"] is True

    # 每店只有一条读取记录（只汇总一次）
    store_ids_read = [d["store_id"] for d in body["detail_reads"]]
    assert len(store_ids_read) == len(set(store_ids_read))


def test_selected_detail_failure_fails_whole_query(client: TestClient) -> None:
    client.put("/control/details/S003", json={"fail": True})
    r = client.post("/api/query", json={"region": "华东", "preload_quota": 0})
    assert r.status_code == 502
    body = r.json()
    assert body["ok"] is False
    assert "S003" in body["failed_targets"]
    assert "S003" in body["error"]
    assert any(a["target"] == "S003" and a["ok"] is False for a in body["attempts"])


def test_selected_failure_during_preload_still_502_and_quota_counted(client: TestClient) -> None:
    client.post("/control/scenarios/selected_fail_during_preload")
    r = client.post("/api/query", json={"region": "华东", "preload_quota": 3})
    assert r.status_code == 502
    body = r.json()
    assert body["quota_used"] == 3
    s003 = next(a for a in body["attempts"]
                if a["target_type"] == "detail" and a["target"] == "S003")
    assert s003["phase"] == "preload" and s003["quota_charged"] is True and s003["ok"] is False


def test_dim_shard_failure_fails_whole_query(client: TestClient) -> None:
    client.put("/control/shards/1", json={"fail": True, "delay_ms": 10})
    r = client.post("/api/query", json={"region": "华东", "preload_quota": 2})
    assert r.status_code == 502
    body = r.json()
    assert "1" in body["failed_targets"]
    dim1 = next(a for a in body["attempts"]
                if a["target_type"] == "dim_shard" and a["target"] == "1")
    assert dim1["ok"] is False


def test_bad_unselected_file_never_blocks_success(client: TestClient) -> None:
    client.post("/control/scenarios/bad_unselected_preload")
    r = client.post("/api/query", json={"region": "华东", "preload_quota": 4})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [s["store_id"] for s in body["stores"]] == HUADONG
    s007 = next(d for d in body["detail_reads"] if d["store_id"] == "S007")
    assert s007["ok"] is False and s007["selected_after_dim"] is False
    assert body["preload_summary"]["quota_used"] == 4


def test_control_validation(client: TestClient) -> None:
    assert client.put("/control/shards/3", json={"fail": True}).status_code == 404
    assert client.put("/control/details/NOPE", json={"fail": True}).status_code == 404
    assert client.post("/control/scenarios/does-not-exist").status_code == 404
    assert client.post("/api/query", json={"region": "", "preload_quota": 1}).status_code == 422
    assert client.post("/api/query", json={"region": "华东", "preload_quota": -1}).status_code == 422
    assert client.post("/api/query", json={"region": "华东", "preload_quota": 999}).status_code == 422


def test_region_with_no_matches_is_empty_success(client: TestClient) -> None:
    r = client.post("/api/query", json={"region": "火星区", "preload_quota": 2})
    assert r.status_code == 200
    body = r.json()
    assert body["stores"] == [] and body["selected_count"] == 0
    assert body["total_sales_amount"] == 0
    # 没有入选店，因此即使有预读也不应产生确认读取；预读可能扫过未知店
    assert all(not d["selected_after_dim"] for d in body["detail_reads"])
