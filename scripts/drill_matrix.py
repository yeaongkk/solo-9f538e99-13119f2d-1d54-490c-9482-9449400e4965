#!/usr/bin/env python3
"""预读额度演练脚本（仅依赖 Python 标准库）。

对运行中的 FastAPI 服务执行：
  1. dim_late 场景下跑额度矩阵（默认 q=0..6，地区华东），记录耗时/额度/命中率；
  2. 维表迟到 + 入选明细 S003 预读失败 -> 期望 502；
  3. 未入选坏文件 S007 在预读中失败 -> 期望 200 且销售额与地面真值一致；
  4. 维表分片 1 故障 -> 期望 502；
  5. 普通无故障基线。

产物写入 --out 目录：matrix_dim_late.csv、summary.json、drill_results.md、
以及每个关键用例的完整响应 JSON。

用法：
  python3 scripts/drill_matrix.py [BASE_URL] [--region 华东] [--out artifacts]
"""
from __future__ import annotations

import argparse
import csv
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ApiClient:
    def __init__(self, base_url: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw": raw}
            return exc.code, body

    def wait_health(self, retries: int = 60, interval: float = 1.0) -> bool:
        for _ in range(retries):
            try:
                status, body = self.call("GET", "/health")
                if status == 200 and body.get("status") == "ok":
                    return True
            except Exception:
                pass
            time.sleep(interval)
        return False


def save_json(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def load_expected_totals() -> dict:
    path = ROOT / "data" / "expected_totals.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="预读额度矩阵与故障试跑")
    parser.add_argument("base_url", nargs="?", default="http://127.0.0.1:8000")
    parser.add_argument("--region", default="华东")
    parser.add_argument("--quotas", default="0,1,2,3,4,5,6")
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts")
    args = parser.parse_args()

    quotas = [int(x) for x in args.quotas.split(",") if x.strip()]
    args.out.mkdir(parents=True, exist_ok=True)
    client = ApiClient(args.base_url)

    print(f"[drill] 等待服务 {args.base_url} ...")
    if not client.wait_health():
        print("[drill] 服务健康检查失败，请先启动 API（uvicorn 或 docker compose up）")
        return 2
    print("[drill] 服务就绪")

    checks: list[dict] = []
    artifacts: dict = {"started_at": datetime.now(timezone.utc).isoformat(),
                       "base_url": args.base_url, "region": args.region, "cases": {}}

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[check] {'PASS' if ok else 'FAIL'} - {name}: {detail}")

    # ------------------------------------------------------------ 场景 1：额度矩阵
    client.call("POST", "/control/reset")
    st, scen = client.call("POST", "/control/scenarios/dim_late")
    print(f"[scenario] dim_late -> HTTP {st}: {scen.get('description', '')}")

    matrix_rows: list[dict] = []
    for q in quotas:
        t0 = time.perf_counter()
        status, body = client.call("POST", "/api/query",
                                   {"region": args.region, "preload_quota": q})
        wall = (time.perf_counter() - t0) * 1000
        save_json(args.out / f"matrix_q{q:02d}.json", body)
        ps = body.get("preload_summary", {}) if status == 200 else {}
        row = {
            "quota": q,
            "http_status": status,
            "api_elapsed_ms": body.get("elapsed_ms", ""),
            "client_wall_ms": round(wall, 1),
            "dim_barrier_ms": body.get("dim_barrier_ms", ""),
            "preload_wall_ms": body.get("preload_wall_ms", ""),
            "quota_used": ps.get("quota_used", ""),
            "preload_attempts": ps.get("preload_attempts", ""),
            "useful_preloads": ps.get("useful_preloads", ""),
            "wasted_attempts": ps.get("wasted_attempts", ""),
            "preload_failed": ps.get("preload_failed", ""),
            "selected_count": body.get("selected_count", ""),
            "total_sales": body.get("total_sales_amount", ""),
        }
        matrix_rows.append(row)
        print(f"[matrix] q={q:<2} http={status} elapsed={row['api_elapsed_ms']}ms "
              f"quota_used={row['quota_used']} useful={row['useful_preloads']} "
              f"wasted={row['wasted_attempts']}")
        artifacts["cases"][f"matrix_q{q}"] = {"status": status, "row": row}

    csv_path = args.out / "matrix_dim_late.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(matrix_rows[0].keys()))
        writer.writeheader()
        writer.writerows(matrix_rows)
    print(f"[drill] 矩阵已写入 {csv_path}")

    ok_matrix = all(r["http_status"] == 200 for r in matrix_rows)
    check("额度矩阵全部查询成功", ok_matrix,
          f"{sum(1 for r in matrix_rows if r['http_status'] == 200)}/{len(matrix_rows)} 个额度返回 200")

    # 拐点：最小的 q，使其耗时进入最优耗时 +50ms 区间（或 5%）。
    success_rows = [r for r in matrix_rows if isinstance(r["api_elapsed_ms"], (int, float))]
    knee = None
    if success_rows:
        best = min(r["api_elapsed_ms"] for r in success_rows)
        tol = max(50.0, best * 0.05)
        knee = next((r["quota"] for r in sorted(success_rows, key=lambda r: r["quota"])
                     if r["api_elapsed_ms"] <= best + tol), None)
        artifacts["knee_quota"] = knee
        artifacts["best_elapsed_ms"] = best
        print(f"[drill] 最优耗时 {best:.1f}ms，经验拐点额度 q* = {knee}（容差 {tol:.0f}ms）")

    # ------------------------------------------------------------ 场景 2：入选明细失败（维表不延迟）
    client.call("POST", "/control/reset")
    client.call("POST", "/control/scenarios/detail_selected_fail")
    status, body = client.call("POST", "/api/query",
                               {"region": args.region, "preload_quota": 0})
    save_json(args.out / "case_detail_selected_fail.json", body)
    failed_targets = body.get("failed_targets", [])
    check("入选明细 S003 失败 -> 整次查询 502",
          status == 502 and "S003" in failed_targets,
          f"http={status}, failed_targets={failed_targets}, error={body.get('error')}")
    artifacts["cases"]["detail_selected_fail"] = {"status": status, "body": body}

    # ------------------------------------------------------------ 场景 3：迟到 + 预读命中失败的入选店
    client.call("POST", "/control/reset")
    client.call("POST", "/control/scenarios/selected_fail_during_preload")
    status, body = client.call("POST", "/api/query",
                               {"region": args.region, "preload_quota": 3})
    save_json(args.out / "case_selected_fail_during_preload.json", body)
    s003_attempt = next((a for a in body.get("attempts", [])
                         if a.get("target_type") == "detail" and a.get("target") == "S003"), None)
    check("预读阶段失败的入选店 S003 -> 502 且失败尝试扣额度",
          status == 502 and "S003" in body.get("failed_targets", [])
          and s003_attempt is not None and s003_attempt.get("phase") == "preload"
          and s003_attempt.get("quota_charged") is True and s003_attempt.get("ok") is False
          and body.get("quota_used") == 3,
          f"http={status}, quota_used={body.get('quota_used')}, "
          f"S003 attempt={s003_attempt}")
    artifacts["cases"]["selected_fail_during_preload"] = {"status": status, "body": body}

    # ------------------------------------------------------------ 场景 4：未入选坏文件不影响
    client.call("POST", "/control/reset")
    client.call("POST", "/control/scenarios/bad_unselected_preload")
    status, body = client.call("POST", "/api/query",
                               {"region": args.region, "preload_quota": 4})
    save_json(args.out / "case_bad_unselected.json", body)
    selected_ids = [s["store_id"] for s in body.get("stores", [])]
    s007_read = next((d for d in body.get("detail_reads", []) if d["store_id"] == "S007"), None)
    expected = load_expected_totals().get(args.region, {})
    expected_total = round(sum(expected.values()), 2) if expected else None
    actual_total = body.get("total_sales_amount")
    totals_match = expected_total is not None and abs((actual_total or 0) - expected_total) < 0.01
    check("未入选坏文件 S007 预读失败但查询成功",
          status == 200 and selected_ids == ["S001", "S003", "S005", "S008"]
          and "S007" not in selected_ids
          and s007_read is not None and s007_read["ok"] is False
          and s007_read["phase"] == "preload" and s007_read["quota_charged"] is True
          and body.get("preload_summary", {}).get("quota_used") == 4,
          f"http={status}, selected={selected_ids}, S007_read={s007_read}")
    check("销售额与生成的地面真值一致", totals_match,
          f"api_total={actual_total}, expected_{args.region}={expected_total}")
    artifacts["cases"]["bad_unselected"] = {"status": status, "body": body}

    # ------------------------------------------------------------ 场景 5：维表分片故障
    client.call("POST", "/control/reset")
    client.call("POST", "/control/scenarios/shard_fail")
    status, body = client.call("POST", "/api/query",
                               {"region": args.region, "preload_quota": 0})
    save_json(args.out / "case_shard_fail.json", body)
    dim1_attempt = next((a for a in body.get("attempts", [])
                         if a.get("target_type") == "dim_shard" and a.get("target") == "1"), None)
    check("维表分片 1 故障 -> 整次查询 502",
          status == 502 and "1" in body.get("failed_targets", [])
          and dim1_attempt is not None and dim1_attempt.get("ok") is False,
          f"http={status}, failed_targets={body.get('failed_targets')}, "
          f"dim1_attempt_ok={dim1_attempt.get('ok') if dim1_attempt else None}")
    artifacts["cases"]["shard_fail"] = {"status": status, "body": body}

    # ------------------------------------------------------------ 基线：无故障
    client.call("POST", "/control/reset")
    status, body = client.call("POST", "/api/query",
                               {"region": args.region, "preload_quota": 3})
    save_json(args.out / "case_normal_baseline.json", body)
    check("无故障基线查询成功", status == 200 and len(body.get("stores", [])) == 4,
          f"http={status}, elapsed={body.get('elapsed_ms')}ms")
    artifacts["cases"]["normal_baseline"] = {"status": status, "body": body}

    client.call("POST", "/control/reset")

    # ------------------------------------------------------------ 汇总产物
    artifacts["checks"] = checks
    artifacts["finished_at"] = datetime.now(timezone.utc).isoformat()
    save_json(args.out / "summary.json", artifacts)

    write_markdown(args.out / "drill_results.md", args, matrix_rows, knee, best if success_rows else None, checks)

    failed_checks = [c for c in checks if not c["ok"]]
    print(f"[drill] 检查 {len(checks) - len(failed_checks)}/{len(checks)} 通过；"
          f"报告: {args.out / 'drill_results.md'}")
    return 1 if failed_checks else 0


def write_markdown(path: Path, args: argparse.Namespace, rows: list[dict],
                   knee: int | None, best: float | None, checks: list[dict]) -> None:
    lines: list[str] = []
    lines.append("# 预读额度演练实测结果（脚本自动生成）\n")
    lines.append(f"- 时间：{datetime.now(timezone.utc).isoformat()}")
    lines.append(f"- 服务地址：`{args.base_url}`；地区：`{args.region}`")
    lines.append("- 场景 `dim_late`：shard0 延迟 1500ms、shard1 延迟 200ms；每份明细注入 250ms 扫描延迟；预读器串行扫描\n")
    lines.append("## 1. 额度矩阵（维表迟到场景）\n")
    lines.append("| 预读额度 q | HTTP | API 耗时 ms | 维表屏障 ms | 实际扣额度 | 预读次数 | 有效命中 | 浪费次数 | 入选数 | 销售额合计 |")
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        lines.append(
            f"| {r['quota']} | {r['http_status']} | {r['api_elapsed_ms']} | "
            f"{r['dim_barrier_ms']} | {r['quota_used']} | {r['preload_attempts']} | "
            f"{r['useful_preloads']} | {r['wasted_attempts']} | {r['selected_count']} | "
            f"{r['total_sales']} |"
        )
    lines.append("")
    if knee is not None:
        lines.append(f"**经验拐点 q* = {knee}**（最优耗时 {best:.1f}ms，"
                     f"之后再增加额度不降低端到端耗时，只会多发起不确定门店的读取）。\n")
    lines.append("## 2. 故障语义核对\n")
    lines.append("| 检查项 | 结果 | 详情 |")
    lines.append("|---|---|---|")
    for c in checks:
        lines.append(f"| {c['name']} | {'✅ PASS' if c['ok'] else '❌ FAIL'} | {c['detail']} |")
    lines.append("")
    lines.append("## 3. 原始证据\n")
    lines.append("- `matrix_q*.json`：每个额度的完整响应（含 attempts/detail_reads 审计）")
    lines.append("- `case_detail_selected_fail.json`：入选明细失败的 502 响应")
    lines.append("- `case_selected_fail_during_preload.json`：预读失败入选店的 502 响应")
    lines.append("- `case_bad_unselected.json`：未入选坏文件不影响结果的成功响应")
    lines.append("- `case_shard_fail.json`：维表分片故障的 502 响应")
    lines.append("- `summary.json`：全部结构化结果\n")
    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
