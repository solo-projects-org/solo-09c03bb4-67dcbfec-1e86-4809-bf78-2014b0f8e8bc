#!/usr/bin/env python3
"""把 PAGE XML 样本切成演示用的字节分片文件。

两种策略：
  semantic : 在每个 ``<TextRegion`` 起始处切分（第一个分片含 XML 头与
             OrderedGroup/RegionRefIndexed 列表），用于稳定复现
             “高序号正文先齐备、低序号缺口后补齐”的乱序场景。
  fixed    : 按固定字节数硬切，切点可能落在多字节 UTF-8 字符或标记中间，
             用于验证任意字节切分下解析与结束结论一致。

输出目录中生成 ``chunk-000.bin ...`` 与 ``manifest.json``。
仅使用标准库。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def split_semantic(data: bytes) -> list[bytes]:
    anchor = b"<TextRegion "
    positions: list[int] = []
    start = 0
    while True:
        pos = data.find(anchor, start)
        if pos < 0:
            break
        positions.append(pos)
        start = pos + 1
    if not positions:
        return [data]
    bounds = [0, *positions, len(data)]
    return [data[bounds[i]:bounds[i + 1]] for i in range(len(bounds) - 1)]


def split_fixed(data: bytes, size: int) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", type=Path, help="输入 PAGE XML 文件")
    parser.add_argument("outdir", type=Path, help="分片输出目录（会创建）")
    parser.add_argument("--strategy", choices=["semantic", "fixed"], default="semantic")
    parser.add_argument("--size", type=int, default=256, help="fixed 策略的分片字节数")
    args = parser.parse_args()

    data = args.sample.read_bytes()
    chunks = split_semantic(data) if args.strategy == "semantic" else split_fixed(data, args.size)

    args.outdir.mkdir(parents=True, exist_ok=True)
    for old in args.outdir.glob("chunk-*.bin"):
        old.unlink()

    manifest = {"sample": args.sample.name, "strategy": args.strategy, "total_bytes": len(data), "chunks": []}
    for i, chunk in enumerate(chunks):
        path = args.outdir / f"chunk-{i:03d}.bin"
        path.write_bytes(chunk)
        manifest["chunks"].append({"seq": i, "file": path.name, "bytes": len(chunk)})
    (args.outdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{args.sample.name}: {len(data)} bytes -> {len(chunks)} chunks ({args.strategy})")
    for item in manifest["chunks"]:
        print(f"  seq={item['seq']:>3} {item['file']} {item['bytes']} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
