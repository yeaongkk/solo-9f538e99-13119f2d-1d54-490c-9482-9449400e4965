#!/usr/bin/env python3
"""增量汇总试跑脚本（仅依赖 Python 标准库）。

对运行中的服务依次验证：
  1. 首次全量汇总、同文件续查 0 字节；
  2. 分段补录：append 3 行 -> 只读新增字节，总额 = 旧值 + 新增行；
  3. 末尾半截行写出换行符后才计入；
  4. 同名等长原子换档 -> 整份重算；
  5. 并发换档：慢读取期间原子替换，旧版读取晚完成不覆盖新版汇总；
  6. 读盘失败（故障注入）保留原续读位置；
  7. 坏行保留原续读位置，修复换档后恢复。

会真实修改 --data-dir 下的明细文件；脚本维护各店销售额真值并逐条核对，
结束时用 scripts/generate_data.py 恢复基线数据并清空缓存。

用法：
  python3 scripts/drill_incremental.py [BASE_URL] [--data-dir data] [--out artifacts]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGION = "华东"
SELECTED = ["S001", "S003", "S005", "S008"]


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


def main() -> int:
    parser = argparse.ArgumentParser(description="增量汇总试跑：补录/换档/读失败")
    parser.add_argument("base_url", nargs="?", default="http://127.0.0.1:8000")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data",
                        help="服务实际读取的数据目录（需可写，且与服务看到的是同一份）")
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    args.data_dir = args.data_dir.resolve()  # 与服务端缓存键（绝对路径）对齐
    client = ApiClient(args.base_url)
    checks: list[dict] = []
    evidence: dict = {"started_at": datetime.now(timezone.utc).isoformat(),
                      "base_url": args.base_url, "steps": {}}

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[check] {'PASS' if ok else 'FAIL'} - {name}: {detail}")

    def query(tag: str) -> tuple[int, dict]:
        status, body = client.call("POST", "/api/query",
                                   {"region": REGION, "preload_quota": 0})
        save_json(args.out / f"incremental_{tag}.json", body)
        return status, body

    def mutate(*cli: str) -> dict:
        cmd = [sys.executable, str(ROOT / "scripts" / "mutate_sales.py"),
               "--data-dir", str(args.data_dir), *cli]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"mutate 失败: {' '.join(cmd)}\n{proc.stderr}")
        return json.loads(proc.stdout.strip())

    def cache_offset(store_id: str) -> int | None:
        status, body = client.call("GET", "/control/cache")
        entry = body.get("entries", {}).get(str(args.data_dir / "sales" / f"{store_id}.csv"))
        return entry.get("aggregated_offset") if entry else None

    def detail_of(body: dict, store_id: str) -> dict:
        return next(d for d in body["detail_reads"] if d["store_id"] == store_id)

    def store_of(body: dict, store_id: str) -> dict:
        return next(s for s in body["stores"] if s["store_id"] == store_id)

    print(f"[incremental] 等待服务 {args.base_url} ...")
    if not client.wait_health():
        print("[incremental] 服务未就绪")
        return 2

    # 真值台账：初始取地面真值，之后随每次 mutate 更新。
    expected = json.loads((args.data_dir / "expected_totals.json").read_text(encoding="utf-8"))
    truth: dict[str, float] = dict(expected[REGION])

    def region_total() -> float:
        return round(sum(truth.values()), 2)

    # ------------------------------------------------ 0. 复位
    client.call("POST", "/control/reset")
    client.call("POST", "/control/cache/reset")
    try:
        # ------------------------------------------------ 1. 首查全量 / 续查 0 字节
        size_s001 = (args.data_dir / "sales" / "S001.csv").stat().st_size
        st1, b1 = query("q1_first_full")
        d1 = detail_of(b1, "S001")
        check("首查全量汇总", st1 == 200 and d1["read_mode"] == "full"
              and d1["bytes_read"] == size_s001
              and b1["total_sales_amount"] == region_total(),
              f"http={st1}, S001 mode={d1['read_mode']} bytes={d1['bytes_read']}"
              f"（文件 {size_s001}）, total={b1.get('total_sales_amount')}")

        st2, b2 = query("q2_second_incremental")
        d2 = detail_of(b2, "S001")
        check("同文件续查 0 字节", st2 == 200 and d2["read_mode"] == "incremental"
              and d2["bytes_read"] == 0 and b2["total_bytes_read"] == 0
              and b2["total_sales_amount"] == region_total(),
              f"http={st2}, S001 mode={d2['read_mode']} bytes={d2['bytes_read']}, "
              f"total_bytes_read={b2.get('total_bytes_read')}")

        # ------------------------------------------------ 2. 分段补录：append 3 行
        info = mutate("append", "--store", "S001", "--rows", "3", "--seed", "991")
        appended_bytes = info["file_size"] - size_s001
        truth["S001"] = info["store_total"]
        st3, b3 = query("q3_after_append")
        d3 = detail_of(b3, "S001")
        check("分段补录只读新增字节", st3 == 200 and d3["read_mode"] == "incremental"
              and d3["bytes_read"] == appended_bytes
              and store_of(b3, "S001")["sales_amount"] == truth["S001"]
              and store_of(b3, "S001")["order_count"] == 2003
              and b3["total_sales_amount"] == region_total(),
              f"http={st3}, bytes={d3['bytes_read']}（新增 {appended_bytes}）, "
              f"S001={store_of(b3, 'S001')['sales_amount']}, total={b3.get('total_sales_amount')}")
        evidence["steps"]["append"] = {"mutate": info, "bytes_read": d3["bytes_read"]}

        # ------------------------------------------------ 3. 半截行：写出换行符后才计入
        partial_line = "S003-O002001,S003,2026-12-07,拿铁,2,33.30"
        info_p = mutate("partial", "--store", "S003", "--text", partial_line)
        size_s003 = info_p["file_size"]
        st4, b4 = query("q4_partial_line")
        d4 = detail_of(b4, "S003")
        check("半截行不计入（未换行）", st4 == 200
              and b4["total_sales_amount"] == region_total()
              and d4["bytes_read"] == len(partial_line.encode())
              and cache_offset("S003") == size_s003 - len(partial_line.encode()),
              f"http={st4}, bytes={d4['bytes_read']}, "
              f"cache_offset={cache_offset('S003')}（文件 {size_s003}）, total 未变")

        mutate("partial", "--store", "S003", "--text", "\\r\\n")
        truth["S003"] = round(truth["S003"] + 33.30, 2)
        st5, b5 = query("q5_newline_completed")
        d5 = detail_of(b5, "S003")
        check("补换行后整行计入", st5 == 200
              and store_of(b5, "S003")["sales_amount"] == truth["S003"]
              and store_of(b5, "S003")["order_count"] == 2001
              and b5["total_sales_amount"] == region_total()
              and d5["bytes_read"] == len(partial_line.encode()) + 2,
              f"http={st5}, bytes={d5['bytes_read']}（半截行+\\r\\n）, "
              f"S003={store_of(b5, 'S003')['sales_amount']}, total={b5.get('total_sales_amount')}")
        evidence["steps"]["partial_line"] = {"line": partial_line,
                                             "bytes_q4": d4["bytes_read"],
                                             "bytes_q5": d5["bytes_read"]}

        # ------------------------------------------------ 4. 同名等长换档 -> 重算
        size_before = (args.data_dir / "sales" / "S001.csv").stat().st_size
        info_r = mutate("replace", "--store", "S001", "--keep-size")
        truth["S001"] = info_r["store_total"]
        st6, b6 = query("q6_same_length_replace")
        d6 = detail_of(b6, "S001")
        check("同名等长换档整份重算", st6 == 200 and d6["read_mode"] == "full"
              and info_r["file_size"] == size_before
              and d6["bytes_read"] == size_before
              and store_of(b6, "S001")["sales_amount"] == truth["S001"]
              and b6["total_sales_amount"] == region_total(),
              f"http={st6}, mode={d6['read_mode']}, bytes={d6['bytes_read']}"
              f"（等长 {size_before}）, S001={store_of(b6, 'S001')['sales_amount']}")
        evidence["steps"]["same_length_replace"] = {"mutate": info_r, "bytes_read": d6["bytes_read"]}

        # ------------------------------------------------ 5. 并发换档：旧版晚完成不覆盖新版
        mutate("append", "--store", "S005", "--rows", "2", "--seed", "992")
        client.call("PUT", "/control/details/S005", {"delay_ms": 800})
        slow_result: dict = {}

        def slow_query() -> None:
            status, body = client.call("POST", "/api/query",
                                       {"region": REGION, "preload_quota": 0})
            slow_result["status"] = status
            slow_result["body"] = body

        t0 = time.perf_counter()
        thread = threading.Thread(target=slow_query, daemon=True)
        thread.start()
        time.sleep(0.3)  # 让慢查询先 begin（基于旧版本），再换档
        info_c = mutate("replace", "--store", "S005", "--rows", "2000", "--seed", "20261207")
        truth["S005"] = info_c["store_total"]
        st_fast, b_fast = query("q7_fast_after_replace")  # 同样吃 800ms 延迟，但读到的是新版
        thread.join(timeout=30)
        wall_ms = (time.perf_counter() - t0) * 1000
        save_json(args.out / "incremental_q7_slow_stale.json", slow_result.get("body", {}))
        client.call("PUT", "/control/details/S005", {"delay_ms": 0})

        ok_slow = (slow_result.get("status") == 200
                   and slow_result["body"].get("total_sales_amount") == region_total())
        ok_fast = st_fast == 200 and b_fast.get("total_sales_amount") == region_total()
        st7, b7 = query("q7_settled")
        cache_now = cache_offset("S005")
        check("并发换档：两个并发查询都按新版汇总",
              ok_slow and ok_fast,
              f"慢查询 http={slow_result.get('status')} total="
              f"{slow_result.get('body', {}).get('total_sales_amount')}, "
              f"快查询 http={st_fast} total={b_fast.get('total_sales_amount')}, "
              f"真值={region_total()}（耗时 {wall_ms:.0f}ms）")
        check("换档后缓存稳定在新版", st7 == 200
              and b7["total_sales_amount"] == region_total()
              and detail_of(b7, "S005")["bytes_read"] == 0
              and cache_now == (args.data_dir / "sales" / "S005.csv").stat().st_size,
              f"续查 bytes={detail_of(b7, 'S005')['bytes_read']}, cache_offset={cache_now}")
        evidence["steps"]["concurrent_replace"] = {
            "mutate": info_c, "slow_status": slow_result.get("status"),
            "fast_status": st_fast, "wall_ms": round(wall_ms, 1),
        }

        # ------------------------------------------------ 6. 读盘失败（故障注入）保留续读位置
        offset_before = cache_offset("S008")
        size_s008 = (args.data_dir / "sales" / "S008.csv").stat().st_size
        info_f = mutate("append", "--store", "S008", "--rows", "2", "--seed", "993")
        truth["S008"] = info_f["store_total"]
        appended_s008 = info_f["file_size"] - size_s008
        client.call("PUT", "/control/details/S008", {"fail": True})
        st8, b8 = query("q8_injected_failure")
        check("注入读失败 -> 502 且续读位置不动", st8 == 502
              and "S008" in b8.get("failed_targets", [])
              and cache_offset("S008") == offset_before,
              f"http={st8}, failed={b8.get('failed_targets')}, "
              f"cache_offset={cache_offset('S008')}（应保持 {offset_before}）")
        client.call("PUT", "/control/details/S008", {"fail": False})
        st9, b9 = query("q9_after_failure_cleared")
        d9 = detail_of(b9, "S008")
        check("故障清除后续读新增字节", st9 == 200
              and d9["read_mode"] == "incremental" and d9["bytes_read"] == appended_s008
              and b9["total_sales_amount"] == region_total(),
              f"http={st9}, bytes={d9['bytes_read']}（新增 {appended_s008}）, "
              f"total={b9.get('total_sales_amount')}")
        evidence["steps"]["read_failure"] = {"offset_kept": offset_before,
                                             "bytes_after_clear": d9["bytes_read"]}

        # ------------------------------------------------ 7. 坏行保留续读位置，换档修复
        offset_s003 = cache_offset("S003")
        mutate("bad-line", "--store", "S003")
        st10, b10 = query("q10_bad_line")
        check("坏行 -> 502 且续读位置不动", st10 == 502
              and "S003" in b10.get("failed_targets", [])
              and cache_offset("S003") == offset_s003,
              f"http={st10}, failed={b10.get('failed_targets')}, "
              f"cache_offset={cache_offset('S003')}（应保持 {offset_s003}）")
        info_fix = mutate("replace", "--store", "S003", "--rows", "2000", "--seed", "20261206")
        # 与生成器同种子同参数 -> 恢复 S003 原始真值
        truth["S003"] = info_fix["store_total"]
        st11, b11 = query("q11_fixed_by_replace")
        check("换档修复后恢复 200", st11 == 200
              and detail_of(b11, "S003")["read_mode"] == "full"
              and b11["total_sales_amount"] == region_total(),
              f"http={st11}, total={b11.get('total_sales_amount')}")
        evidence["steps"]["bad_line"] = {"offset_kept": offset_s003, "fix": info_fix}

    except Exception as exc:  # 任一步骤异常：记为失败，仍恢复基线并出报告
        check("试跑流程异常中断", False, f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------ 8. 恢复基线数据
    subprocess.run([sys.executable, str(ROOT / "scripts" / "generate_data.py"),
                    "--out", str(args.data_dir)], check=True, capture_output=True)
    client.call("POST", "/control/reset")
    client.call("POST", "/control/cache/reset")
    st12, b12 = query("q12_baseline_restored")
    base_total = round(sum(expected[REGION].values()), 2)
    check("基线数据已恢复", st12 == 200 and b12["total_sales_amount"] == base_total
          and all(s["order_count"] == 2000 for s in b12["stores"]),
          f"http={st12}, total={b12.get('total_sales_amount')}（真值 {base_total}）")

    # ------------------------------------------------ 汇总
    evidence["checks"] = checks
    evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
    save_json(args.out / "incremental_summary.json", evidence)
    write_markdown(args.out / "incremental_results.md", args, checks, evidence)

    failed = [c for c in checks if not c["ok"]]
    print(f"[incremental] 检查 {len(checks) - len(failed)}/{len(checks)} 通过；"
          f"报告: {args.out / 'incremental_results.md'}")
    return 1 if failed else 0


def write_markdown(path: Path, args: argparse.Namespace,
                   checks: list[dict], evidence: dict) -> None:
    lines: list[str] = []
    lines.append("# 增量汇总试跑实测结果（脚本自动生成）\n")
    lines.append(f"- 时间：{datetime.now(timezone.utc).isoformat()}")
    lines.append(f"- 服务地址：`{args.base_url}`；数据目录：`{args.data_dir}`；地区：{REGION}\n")
    lines.append("## 核对项\n")
    lines.append("| # | 检查项 | 结果 | 详情 |")
    lines.append("|---:|---|---|---|")
    for i, c in enumerate(checks, start=1):
        lines.append(f"| {i} | {c['name']} | {'✅ PASS' if c['ok'] else '❌ FAIL'} | {c['detail']} |")
    lines.append("")
    lines.append("## 原始证据\n")
    lines.append("- `incremental_q*.json`：每个步骤的完整 `/api/query` 响应")
    lines.append("- `incremental_summary.json`：全部结构化结果\n")
    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
