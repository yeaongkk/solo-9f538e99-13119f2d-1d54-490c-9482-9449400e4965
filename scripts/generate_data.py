#!/usr/bin/env python3
"""生成演练用的本地数据。

布局：
  data/dim_store_shard_0.csv   门店维表分片 0（奇数编号门店 S001/S003/...）
  data/dim_store_shard_1.csv   门店维表分片 1（偶数编号门店 S002/S004/...）
  data/sales/S001.csv ...      每家门店一份销售明细
  data/catalog.json            门店/分片/地区目录
  data/expected_totals.json    由生成过程直接算出的各店销售额（核对用地面真值）

数据是确定性的（固定随机种子），重复运行结果一致。
用法：python scripts/generate_data.py [--out data] [--rows 2000] [--seed 20261206]
"""
from __future__ import annotations

import argparse
import csv
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 固定的门店主数据。分片规则：编号为奇数 -> shard 0，偶数 -> shard 1。
# 华东入选门店为 S001 / S003 / S005（均在迟到的 shard 0）与 S008（在 shard 1）。
STORES: list[tuple[str, str, str]] = [
    ("S001", "华东-上海静安寺店", "华东"),
    ("S002", "华北-北京望京店", "华北"),
    ("S003", "华东-杭州西湖店", "华东"),
    ("S004", "华南-广州天河店", "华南"),
    ("S005", "华东-南京新街口店", "华东"),
    ("S006", "华北-天津和平路店", "华北"),
    ("S007", "华南-深圳福田店", "华南"),
    ("S008", "华东-苏州工业园店", "华东"),
]

ORDER_DATES = [f"2026-11-{d:02d}" for d in range(1, 31)]
PRODUCTS = ["拿铁", "美式", "生椰拿铁", "巴斯克", "可颂", "三明治", "冷萃", "芝士蛋糕"]


def shard_index(store_id: str) -> int:
    # 奇数编号归入分片 0，偶数编号归入分片 1。
    return 0 if int(store_id.removeprefix("S")) % 2 == 1 else 1


def generate(out_dir: Path, rows_per_store: int, seed: int) -> dict:
    rng = random.Random(seed)
    out_dir.mkdir(parents=True, exist_ok=True)
    sales_dir = out_dir / "sales"
    sales_dir.mkdir(parents=True, exist_ok=True)

    catalog = {"sharding_rule": "store_id 数字部分为奇数 -> shard_0，偶数 -> shard_1",
               "seed": seed, "rows_per_store": rows_per_store, "stores": []}
    expected: dict[str, dict[str, float]] = {}

    # 1) 维表两片
    shard_rows: dict[int, list[dict[str, str]]] = {0: [], 1: []}
    for store_id, name, region in STORES:
        shard_id = shard_index(store_id)
        row = {
            "store_id": store_id,
            "store_name": name,
            "region": region,
            "shard": str(shard_id),
            "status": "active",
        }
        shard_rows[shard_id].append(row)
        catalog["stores"].append(row)

    for shard_id in (0, 1):
        path = out_dir / f"dim_store_shard_{shard_id}.csv"
        with path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(
                f, fieldnames=["store_id", "store_name", "region", "shard", "status"]
            )
            writer.writeheader()
            writer.writerows(shard_rows[shard_id])

    # 2) 每店一份销售明细
    for store_id, name, region in STORES:
        total = 0.0
        path = sales_dir / f"{store_id}.csv"
        with path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["order_id", "store_id", "order_date", "product", "quantity", "amount"])
            for i in range(rows_per_store):
                order_id = f"{store_id}-O{i + 1:06d}"
                date = rng.choice(ORDER_DATES)
                product = rng.choice(PRODUCTS)
                qty = rng.randint(1, 4)
                unit = round(rng.uniform(9.9, 68.0), 2)
                amount = round(unit * qty, 2)
                total += amount
                writer.writerow([order_id, store_id, date, product, qty, f"{amount:.2f}"])
        expected[region] = expected.get(region, {})
        expected[region][store_id] = round(total, 2)

    (out_dir / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "expected_totals.json").write_text(
        json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return {"stores": len(STORES), "rows_per_store": rows_per_store,
            "dim_files": 2, "sales_files": len(STORES)}


def main() -> None:
    parser = argparse.ArgumentParser(description="生成预读演练数据")
    parser.add_argument("--out", type=Path, default=ROOT / "data", help="数据输出目录")
    parser.add_argument("--rows", type=int, default=2000, help="每店明细行数")
    parser.add_argument("--seed", type=int, default=20261206)
    args = parser.parse_args()
    info = generate(args.out, args.rows, args.seed)
    print(f"数据已生成到 {args.out}: {info}")
    print("地区门店分布:")
    for sid, name, region in STORES:
        print(f"  shard {shard_index(sid)}  {sid}  {region}  {name}")


if __name__ == "__main__":
    main()
