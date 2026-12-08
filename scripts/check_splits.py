#!/usr/bin/env python3
"""任意字节切分一致性核对（需求中的硬指标）。

对同一份 PAGE XML：
  * 以“整份单次喂入”的结束结论为基准签名；
  * 枚举所有二分切点 k=1..n-1（任意字节切分，含切开 UTF-8 多字节字符）；
  * 再用固定随机种子做数百组 2~8 分片的随机切分；
  要求每一种切分得到的 可读结论、有序段落序列（index/region_ref/text）、
  原因码序列 与基准完全一致。

对坏尾样本，要求所有切分都判定失败、preview_withdrawn=true，且原因码与基准一致。

默认直接调用 app.engine（只需标准库 + 本仓库代码）；加 ``--http BASE_URL``
时额外通过真实 FastAPI 接口抽样核对若干切分。
"""

from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.engine import PageSession  # noqa: E402
from app.spool import SpoolFile, TempUsageTracker  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
SHUFFLED = SAMPLES_DIR / "page_shuffled.xml"
BAD_TAIL = SAMPLES_DIR / "page_bad_tail.xml"
RANDOM_TRIALS = 400
SEED = 20261208


def signature(result: dict) -> tuple:
    return (
        bool(result.get("readable")),
        tuple(
            (p["index"], p["region_ref"], p["text"])
            for p in result.get("paragraphs", [])
        ),
        tuple(r["code"] for r in result.get("reasons", [])),
        bool(result.get("preview_withdrawn")),
    )


def run_engine(data: bytes, boundaries: list[int]) -> dict:
    """按给定内部切点 boundaries（升序）把 data 切成若干片依次喂入并 finish。"""
    workdir = tempfile.mkdtemp(prefix="split-check-")
    spool = SpoolFile(workdir)
    tracker = TempUsageTracker()
    session = PageSession(spool, tracker)
    edges = [0, *boundaries, len(data)]
    for seq, (left, right) in enumerate(zip(edges, edges[1:])):
        session.feed(data[left:right], seq=seq)
    return session.finish()


def run_http(base: str, data: bytes, boundaries: list[int]) -> dict:
    def request(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        req = urllib.request.Request(base.rstrip("/") + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    _, created = request("POST", "/api/pages", b"{}", {"Content-Type": "application/json"})
    sid = created["session_id"]
    edges = [0, *boundaries, len(data)]
    for seq, (left, right) in enumerate(zip(edges, edges[1:])):
        status, _ = request(
            "POST",
            f"/api/pages/{sid}/chunks?seq={seq}",
            data[left:right],
            {"Content-Type": "application/octet-stream"},
        )
        if status != 200:
            raise AssertionError(f"chunk {seq} upload failed: HTTP {status}")
    status, result = request("POST", f"/api/pages/{sid}/finish", b"")
    result["_http_status"] = status
    return result


def check_valid_sample(path: Path, http_base: str | None, failures: list[str]) -> int:
    data = path.read_bytes()
    baseline = signature(run_engine(data, []))
    print(f"[valid] {path.name}: {len(data)} bytes, baseline readable={baseline[0]}, "
          f"paragraphs={len(baseline[1])}, codes={baseline[2]}")
    if not baseline[0] or [p[0] for p in baseline[1]] != list(range(len(baseline[1]))):
        failures.append(f"{path.name}: 基准结论不可读或 index 非连续")
        return 0

    checked = 0
    # 枚举所有二分切点
    for k in range(1, len(data)):
        sig = signature(run_engine(data, [k]))
        checked += 1
        if sig != baseline:
            failures.append(f"{path.name}: 二分切点 k={k} 结论不一致\n  baseline={baseline}\n  got={sig}")
            if len(failures) > 5:
                return checked
    # 随机多分片
    rng = random.Random(SEED)
    for _ in range(RANDOM_TRIALS):
        piece_count = rng.randint(2, 8)
        cuts = sorted(rng.sample(range(1, len(data)), min(piece_count - 1, len(data) - 1)))
        sig = signature(run_engine(data, cuts))
        checked += 1
        if sig != baseline:
            failures.append(f"{path.name}: 随机切分 {cuts} 结论不一致\n  baseline={baseline}\n  got={sig}")
            break

    if http_base:
        http_cases = [[1], [len(data) // 2], [len(data) - 1]]
        rng2 = random.Random(SEED + 1)
        for _ in range(10):
            piece_count = rng2.randint(2, 6)
            http_cases.append(sorted(rng2.sample(range(1, len(data)), piece_count - 1)))
        for cuts in http_cases:
            result = run_http(http_base, data, cuts)
            sig = signature(result)
            checked += 1
            if sig != baseline:
                failures.append(f"{path.name}: HTTP 切分 {cuts} 结论不一致 http={result.get('_http_status')}")
                break
        print(f"[valid] HTTP 抽样 {len(http_cases)} 组切分完成")

    print(f"[valid] {path.name}: 共核对 {checked} 种切分，全部与基准一致")
    return checked


def check_bad_tail(path: Path, http_base: str | None, failures: list[str]) -> int:
    data = path.read_bytes()
    baseline_result = run_engine(data, [])
    baseline = signature(baseline_result)
    print(f"[bad-tail] {path.name}: baseline readable={baseline[0]}, withdrawn={baseline[3]}, codes={baseline[2]}")
    if baseline[0] or not baseline[3] or "XML_TRUNCATED" not in baseline[2]:
        failures.append(f"{path.name}: 坏尾基准未报 XML_TRUNCATED/未撤回: {baseline}")
        return 0

    checked = 0
    for k in range(1, len(data)):
        result = run_engine(data, [k])
        sig = signature(result)
        checked += 1
        if sig != baseline:
            failures.append(f"{path.name}: 坏尾二分切点 k={k} 结论不一致\n  baseline={baseline}\n  got={sig}")
            if len(failures) > 5:
                return checked
    rng = random.Random(SEED + 2)
    for _ in range(150):
        piece_count = rng.randint(2, 6)
        cuts = sorted(rng.sample(range(1, len(data)), min(piece_count - 1, len(data) - 1)))
        sig = signature(run_engine(data, cuts))
        checked += 1
        if sig != baseline:
            failures.append(f"{path.name}: 坏尾随机切分 {cuts} 结论不一致")
            break

    if http_base:
        for cuts in ([1], [len(data) // 2], [len(data) - 1]):
            result = run_http(http_base, data, cuts)
            sig = signature(result)
            checked += 1
            if sig != baseline:
                failures.append(f"{path.name}: HTTP 坏尾切分 {cuts} 结论不一致 http={result.get('_http_status')}")
                break
        print("[bad-tail] HTTP 抽样 3 组切分完成")

    print(f"[bad-tail] {path.name}: 共核对 {checked} 种切分，失败结论与原因码全部一致")
    return checked


def check_fixed_cases(failures: list[str]) -> None:
    expected = {
        "page_duplicate_index.xml": "DUPLICATE_INDEX",
        "page_missing_index.xml": "INDEX_GAP",
        "page_ref_mismatch.xml": "MISSING_BODY_REGION",
    }
    for name, code in expected.items():
        data = (SAMPLES_DIR / name).read_bytes()
        result = run_engine(data, [len(data) // 2])
        codes = [r["code"] for r in result.get("reasons", [])]
        ok = (not result.get("readable")) and result.get("preview_withdrawn") and code in codes
        print(f"[case] {name}: codes={codes} -> {'PASS' if ok else 'FAIL'}")
        if not ok:
            failures.append(f"{name}: 期望 {code}，实际 {codes}")


def main() -> int:
    http_base = None
    if "--http" in sys.argv:
        http_base = sys.argv[sys.argv.index("--http") + 1]
    failures: list[str] = []
    total = 0
    total += check_valid_sample(SHUFFLED, http_base, failures)
    total += check_bad_tail(BAD_TAIL, http_base, failures)
    check_fixed_cases(failures)

    if failures:
        print("\n=== 一致性核对失败 ===")
        for item in failures:
            print(" -", item)
        return 1
    print(f"\n=== 全部通过：{total} 种字节切分的段落序列与结束结论一致 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
