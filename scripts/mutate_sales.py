#!/usr/bin/env python3
"""门店明细补录 / 换档 / 坏行工具（演示与试跑增量汇总用，仅依赖标准库）。

子命令（每个命令 stdout 输出一行 JSON，含新文件大小与该店最新销售额真值）：

  append    --store S001 --rows 3 [--seed 991]
      按现有单行 CSV 格式追加 rows 条完整流水（order_id 顺延续编，行尾带换行）。
      若文件末尾存在未换行的半截行则报错退出（需先用 partial 补全）。
  partial   --store S001 --text "S001-O002001,S001,2026-12-07,拿铁,2,33.30"
      原样写入一段文本（不自动补换行），用于模拟“只写了一半的行”；
      再写 "\\n" 即把半截行补成完整行（写出换行符后才被汇总计入）。
  replace   --store S001 [--keep-size] [--rows 2000] [--seed 20261207]
      整份原子替换（先写同目录临时文件再 os.replace 换档）：
      --keep-size 对现有每行 amount 做等长数字旋转变换（同名等长、内容不同），
      否则按 --rows/--seed 重新生成整份明细。
  bad-line  --store S001
      追加一行坏 CSV（列数不足），用于验证坏行不推进续读位置。

用法：python3 scripts/mutate_sales.py <子命令> [--data-dir data] ...
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PRODUCTS = ["拿铁", "美式", "生椰拿铁", "巴斯克", "可颂", "三明治", "冷萃", "芝士蛋糕"]
ORDER_DATES = [f"2026-12-{d:02d}" for d in range(1, 8)]
HEADER = "order_id,store_id,order_date,product,quantity,amount"


def store_path(data_dir: Path, store_id: str) -> Path:
    return data_dir / "sales" / f"{store_id}.csv"


def read_bytes(path: Path) -> bytes:
    with path.open("rb") as f:
        return f.read()


def complete_lines(raw: bytes) -> list[str]:
    """已写出换行符的完整行（与汇总口径一致：末尾半截行不算）。"""
    text = raw.decode("utf-8")
    if not text.endswith("\n"):
        text = text[: text.rfind("\n") + 1] if "\n" in text else ""
    return [ln for ln in text.splitlines() if ln]


def store_total_cents(path: Path) -> tuple[int, int]:
    """重新全量计算该店当前完整行的销售额（整数分）与行数。

    只统计列数齐全、金额合法的完整行；坏行（若刚由 bad-line 写入）不计入，
    与服务端“坏行整次读取失败、缓存不推进”的口径分开：这里仅用于真值台账。
    """
    lines = complete_lines(read_bytes(path))
    total = 0
    count = 0
    for ln in lines[1:]:  # 跳过表头
        row = next(csv.reader([ln]))
        if len(row) != 6:
            continue
        amount = row[5]
        int_part, dot, frac = amount.partition(".")
        if not int_part.isdigit() or (dot and not frac.isdigit()):
            continue
        frac = (frac + "00")[:2] if dot else "00"
        total += int(int_part) * 100 + int(frac)
        count += 1
    return total, count


def emit(path: Path, **extra: object) -> None:
    cents, count = store_total_cents(path)
    print(json.dumps({
        "file": str(path),
        "file_size": path.stat().st_size,
        "ino": path.stat().st_ino,
        "order_count": count,
        "store_total": round(cents / 100.0, 2),
        **extra,
    }, ensure_ascii=False))


def make_row(store_id: str, seq: int, rng: random.Random) -> str:
    order_id = f"{store_id}-O{seq:06d}"
    date = rng.choice(ORDER_DATES)
    product = rng.choice(PRODUCTS)
    qty = rng.randint(1, 4)
    unit = round(rng.uniform(9.9, 68.0), 2)
    amount = round(unit * qty, 2)
    return f"{order_id},{store_id},{date},{product},{qty},{amount:.2f}"


def detect_terminator(raw: bytes) -> str:
    """沿用在产文件的行尾格式（生成器 csv.writer 产出 \\r\\n）。"""
    return "\r\n" if b"\r\n" in raw else "\n"


def cmd_append(args: argparse.Namespace) -> int:
    path = store_path(args.data_dir, args.store)
    raw = read_bytes(path)
    if raw and not raw.endswith(b"\n"):
        print(f"error: {path} 末尾存在未换行的半截行，请先用 partial 补全换行符",
              file=sys.stderr)
        return 2
    lines = complete_lines(raw)
    next_seq = len(lines)  # 表头占 1 行，下一条数据序号 = 现有完整行数
    term = detect_terminator(raw)
    rng = random.Random(args.seed)
    appended: list[str] = []
    with path.open("a", encoding="utf-8", newline="") as f:
        for i in range(args.rows):
            row = make_row(args.store, next_seq + i, rng)
            f.write(row + term)
            appended.append(row)
    emit(path, appended_rows=len(appended), appended_lines=appended)
    return 0


def cmd_partial(args: argparse.Namespace) -> int:
    path = store_path(args.data_dir, args.store)
    text = args.text.replace("\\r", "\r").replace("\\n", "\n")
    with path.open("a", encoding="utf-8", newline="") as f:
        f.write(text)
    emit(path, wrote_bytes=len(text.encode("utf-8")))
    return 0


def rotate_amounts(text: str) -> str:
    """对每行 amount 字段做等长数字旋转（d -> (d+1)%10）：同名等长、内容不同。

    用 splitlines(keepends=True) 保留原有行尾（\\r\\n），保证字节长度不变。
    """
    out: list[str] = []
    for piece in text.splitlines(keepends=True):
        body = piece.rstrip("\r\n")
        term = piece[len(body):]
        if not body or body == HEADER:
            out.append(piece)
            continue
        cols = body.split(",")
        cols[5] = "".join(
            str((int(ch) + 1) % 10) if ch.isdigit() else ch for ch in cols[5]
        )
        out.append(",".join(cols) + term)
    return "".join(out)


def atomic_replace(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".rotate-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)  # 原子换档：同路径、新 inode
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def cmd_replace(args: argparse.Namespace) -> int:
    path = store_path(args.data_dir, args.store)
    if args.keep_size:
        old_text = read_bytes(path).decode("utf-8")
        old_size = len(old_text.encode("utf-8"))
        content = rotate_amounts(old_text)
        assert len(content.encode("utf-8")) == old_size, "等长变换后长度不一致"
        atomic_replace(path, content)
        emit(path, mode="keep_size_rotate", old_size=old_size)
        return 0
    rng = random.Random(args.seed)
    lines = [HEADER]
    for i in range(args.rows):
        lines.append(make_row(args.store, i + 1, rng))
    atomic_replace(path, "\r\n".join(lines) + "\r\n")  # 与生成器 csv.writer 行尾一致
    emit(path, mode="regenerate", rows=args.rows, seed=args.seed)
    return 0


def cmd_bad_line(args: argparse.Namespace) -> int:
    path = store_path(args.data_dir, args.store)
    raw = read_bytes(path)
    if raw and not raw.endswith(b"\n"):
        print(f"error: {path} 末尾存在未换行的半截行", file=sys.stderr)
        return 2
    with path.open("a", encoding="utf-8", newline="") as f:
        f.write("BROKEN,LINE\n")
    emit(path, appended_rows=1, bad_line="BROKEN,LINE")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data",
                        help="数据目录（默认 <repo>/data）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("append", help="追加完整流水行（行尾带换行）")
    p.add_argument("--store", required=True)
    p.add_argument("--rows", type=int, default=3)
    p.add_argument("--seed", type=int, default=991)
    p.set_defaults(func=cmd_append)

    p = sub.add_parser("partial", help="原样写入文本（不补换行，模拟半截行）")
    p.add_argument("--store", required=True)
    p.add_argument("--text", required=True)
    p.set_defaults(func=cmd_partial)

    p = sub.add_parser("replace", help="整份原子替换（换档）")
    p.add_argument("--store", required=True)
    p.add_argument("--keep-size", action="store_true",
                   help="同名等长替换：对 amount 做等长数字旋转")
    p.add_argument("--rows", type=int, default=2000)
    p.add_argument("--seed", type=int, default=20261207)
    p.set_defaults(func=cmd_replace)

    p = sub.add_parser("bad-line", help="追加一行坏 CSV")
    p.add_argument("--store", required=True)
    p.set_defaults(func=cmd_bad_line)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
