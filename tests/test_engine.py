"""核心引擎测试：乱序投递、任意切分一致性、限额、结束校验原因。"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from app.engine import (
    DUPLICATE_INDEX,
    INDEX_GAP,
    MISSING_BODY_REGION,
    PENDING_BUFFER_EXCEEDED,
    SEGMENT_TOO_LARGE,
    PageError,
    PageSession,
)
from app.spool import SpoolFile, TempUsageTracker

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"


def make_session(tmp_path: Path, name: str = "spool") -> PageSession:
    spool = SpoolFile(str(tmp_path / name))
    return PageSession(spool, TempUsageTracker())


def load(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


def semantic_chunks(data: bytes) -> list[bytes]:
    anchor = b"<TextRegion "
    positions: list[int] = []
    start = 0
    while True:
        pos = data.find(anchor, start)
        if pos < 0:
            break
        positions.append(pos)
        start = pos + 1
    edges = [0, *positions, len(data)]
    return [data[a:b] for a, b in zip(edges, edges[1:])]


def test_shuffled_semantic_batches_wait_then_catch_up(tmp_path: Path):
    """按语义分片：高序号先齐备时回包为空，缺口补齐当次给出 0,1,2。"""
    data = load("page_shuffled.xml")
    chunks = semantic_chunks(data)
    assert len(chunks) == 4

    s = make_session(tmp_path, "sem")

    r0 = s.feed(chunks[0], seq=0)
    assert [p["index"] for p in r0["new_paragraphs"]] == []
    assert r0["pending_indices"] == []

    r1 = s.feed(chunks[1], seq=1)  # region-c -> index 2 先齐备
    assert [p["index"] for p in r1["new_paragraphs"]] == []
    assert r1["pending_indices"] == [2]

    r2 = s.feed(chunks[2], seq=2)  # region-b -> index 1 齐备
    assert [p["index"] for p in r2["new_paragraphs"]] == []
    assert r2["pending_indices"] == [1, 2]

    r3 = s.feed(chunks[3], seq=3)  # region-a -> index 0 补齐，连续段一次性给出
    assert [p["index"] for p in r3["new_paragraphs"]] == [0, 1, 2]
    assert [p["region_ref"] for p in r3["new_paragraphs"]] == [
        "region-a", "region-b", "region-c",
    ]
    assert "A&B" in r3["new_paragraphs"][0]["text"]
    assert "<标签>" in r3["new_paragraphs"][0]["text"]
    assert r3["next_index"] == 3

    result = s.finish()
    assert result["readable"] is True
    assert [p["index"] for p in result["paragraphs"]] == [0, 1, 2]
    assert [p["region_ref"] for p in result["paragraphs"]] == [
        "region-a", "region-b", "region-c",
    ]


@pytest.mark.parametrize("cut", [1, 7, 100, 512, 1024, 1500])
def test_arbitrary_two_byte_split_matches_whole(tmp_path: Path, cut: int):
    data = load("page_shuffled.xml")
    if cut >= len(data):
        pytest.skip("cut beyond sample")
    baseline_s = make_session(tmp_path, "base")
    baseline_s.feed(data)
    baseline = baseline_s.finish()

    s = make_session(tmp_path, f"cut{cut}")
    s.feed(data[:cut], seq=0)
    s.feed(data[cut:], seq=1)
    result = s.finish()

    assert result["readable"] is True
    assert [(p["index"], p["region_ref"], p["text"]) for p in result["paragraphs"]] == \
           [(p["index"], p["region_ref"], p["text"]) for p in baseline["paragraphs"]]
    assert [r["code"] for r in result["reasons"]] == [r["code"] for r in baseline["reasons"]]


def test_random_multi_splits_consistent(tmp_path: Path):
    data = load("page_shuffled.xml")
    baseline_s = make_session(tmp_path, "base")
    baseline_s.feed(data)
    baseline = baseline_s.finish()

    rng = random.Random(42)
    for trial in range(60):
        piece_count = rng.randint(2, 8)
        cuts = sorted(rng.sample(range(1, len(data)), piece_count - 1))
        edges = [0, *cuts, len(data)]
        s = make_session(tmp_path, f"rand{trial}")
        for seq, (a, b) in enumerate(zip(edges, edges[1:])):
            s.feed(data[a:b], seq=seq)
        result = s.finish()
        assert result["readable"] is True
        assert [p["text"] for p in result["paragraphs"]] == [p["text"] for p in baseline["paragraphs"]]
        assert [p["index"] for p in result["paragraphs"]] == [0, 1, 2]


def test_bad_tail_all_splits_report_truncated_and_withdraw(tmp_path: Path):
    data = load("page_bad_tail.xml")
    s0 = make_session(tmp_path, "tail0")
    s0.feed(data)
    r0 = s0.finish()
    assert r0["readable"] is False
    assert r0["preview_withdrawn"] is True
    codes0 = [r["code"] for r in r0["reasons"]]
    assert "XML_TRUNCATED" in codes0

    for cut in [1, 37, 120, len(data) - 1]:
        s = make_session(tmp_path, f"tail{cut}")
        s.feed(data[:cut])
        s.feed(data[cut:])
        r = s.finish()
        assert r["preview_withdrawn"] is True
        assert "XML_TRUNCATED" in [x["code"] for x in r["reasons"]]
        assert [x["code"] for x in r["reasons"]] == codes0


def test_duplicate_index_rejected(tmp_path: Path):
    s = make_session(tmp_path, "dup")
    s.feed(load("page_duplicate_index.xml"))
    result = s.finish()
    assert result["readable"] is False
    assert result["preview_withdrawn"] is True
    assert DUPLICATE_INDEX in [r["code"] for r in result["reasons"]]


def test_missing_index_rejected(tmp_path: Path):
    s = make_session(tmp_path, "gap")
    s.feed(load("page_missing_index.xml"))
    result = s.finish()
    codes = [r["code"] for r in result["reasons"]]
    assert INDEX_GAP in codes
    gap = next(r for r in result["reasons"] if r["code"] == INDEX_GAP)
    assert gap["details"]["missing"] == [1]


def test_ref_mismatch_rejected(tmp_path: Path):
    s = make_session(tmp_path, "mismatch")
    s.feed(load("page_ref_mismatch.xml"))
    result = s.finish()
    codes = [r["code"] for r in result["reasons"]]
    assert MISSING_BODY_REGION in codes


def test_segment_over_4kiB_rejected(tmp_path: Path):
    # 恰好 4096 字节允许；4097 拒绝
    ok_xml = (
        '<?xml version="1.0" encoding="UTF-8"?><PcGts xmlns="x"><Page>'
        '<ReadingOrder><OrderedGroup index="0">'
        '<RegionRefIndexed index="0" regionRef="r1"/></OrderedGroup></ReadingOrder>'
        f'<TextRegion id="r1"><TextEquiv><Unicode>{"x" * 4096}</Unicode></TextEquiv></TextRegion>'
        '</Page></PcGts>'
    ).encode()
    s = make_session(tmp_path, "seg-ok")
    s.feed(ok_xml)
    assert s.finish()["readable"] is True

    bad_xml = (
        '<?xml version="1.0" encoding="UTF-8"?><PcGts xmlns="x"><Page>'
        '<ReadingOrder><OrderedGroup index="0">'
        '<RegionRefIndexed index="0" regionRef="r1"/></OrderedGroup></ReadingOrder>'
        f'<TextRegion id="r1"><TextEquiv><Unicode>{"x" * 4097}</Unicode></TextEquiv></TextRegion>'
        '</Page></PcGts>'
    ).encode()
    s2 = make_session(tmp_path, "seg-bad")
    with pytest.raises(PageError) as ei:
        s2.feed(bad_xml)
    assert ei.value.code == SEGMENT_TOO_LARGE
    assert ei.value.http_status == 413
    assert s2.status == "failed"


def test_pending_buffer_16kiB_cap(tmp_path: Path):
    # 5 个被缺口挡住（没有 index=0 引用）的段，每段恰好 4096 UTF-8 字节：
    # 前 4 个合计 16384 刚好达上限，第 5 个触发 PENDING_BUFFER_EXCEEDED。
    refs = "".join(
        f'<RegionRefIndexed index="{i}" regionRef="r{i}"/>' for i in range(1, 6)
    )
    regions = "".join(
        f'<TextRegion id="r{i}"><TextEquiv><Unicode>{"y" * 4096}</Unicode></TextEquiv></TextRegion>'
        for i in range(1, 6)
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?><PcGts xmlns="x"><Page>'
        f'<ReadingOrder><OrderedGroup index="0">{refs}</OrderedGroup></ReadingOrder>'
        f"{regions}</Page></PcGts>"
    ).encode()
    s = make_session(tmp_path, "pending")
    with pytest.raises(PageError) as ei:
        s.feed(xml)
    assert ei.value.code == PENDING_BUFFER_EXCEEDED
    assert ei.value.http_status == 413
    assert s.pending_bytes == 16384


def test_chunk_seq_mismatch_fatal(tmp_path: Path):
    s = make_session(tmp_path, "seq")
    data = load("page_shuffled.xml")
    s.feed(data[:100], seq=0)
    with pytest.raises(PageError) as ei:
        s.feed(data[100:200], seq=5)
    assert ei.value.http_status == 409
    assert s.status == "failed"


def test_temp_peak_reported(tmp_path: Path):
    s = make_session(tmp_path, "peak")
    data = load("page_shuffled.xml")
    r = s.feed(data)
    assert r["storage"]["spool_bytes"] == len(data)
    assert r["storage"]["spool_peak_bytes"] == len(data)
    assert r["storage"]["temp_global_peak_bytes"] >= len(data)
