"""FastAPI 端到端测试：真实路由 + TestClient，覆盖分片回包、结束结论、撤回与指标。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "SPOOL_DIR", str(tmp_path / "spool"))
    with TestClient(app) as c:
        yield c


def _create(client: TestClient) -> str:
    r = client.post("/api/pages")
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


def _semantic_chunks(data: bytes) -> list[bytes]:
    anchor = b"<TextRegion "
    positions = []
    start = 0
    while True:
        pos = data.find(anchor, start)
        if pos < 0:
            break
        positions.append(pos)
        start = pos + 1
    edges = [0, *positions, len(data)]
    return [data[a:b] for a, b in zip(edges, edges[1:])]


def test_health_and_metrics(client: TestClient):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["limits"]["segment_max_utf8_bytes"] == 4096
    assert r.json()["limits"]["pending_max_utf8_bytes"] == 16384

    m = client.get("/api/metrics")
    assert m.status_code == 200
    assert "temp_spool" in m.json() and "peak_bytes" in m.json()["temp_spool"]


def test_shuffled_full_flow_over_http(client: TestClient):
    sid = _create(client)
    data = (SAMPLES / "page_shuffled.xml").read_bytes()
    chunks = _semantic_chunks(data)
    assert len(chunks) == 4

    batch_indices = []
    for seq, chunk in enumerate(chunks):
        r = client.post(f"/api/pages/{sid}/chunks?seq={seq}", content=chunk,
                       headers={"Content-Type": "application/octet-stream"})
        assert r.status_code == 200, r.text
        body = r.json()
        batch_indices.append(body["new_indices"])
        assert body["storage"]["temp_global_peak_bytes"] >= len(chunk)

    # 乱序 staging：前两批没有连续段，第三批仍空，最后一批补齐 [0,1,2]
    assert batch_indices[0] == []
    assert batch_indices[1] == []
    assert batch_indices[2] == []
    assert batch_indices[3] == [0, 1, 2]

    r = client.post(f"/api/pages/{sid}/finish")
    assert r.status_code == 200, r.text
    finished = r.json()
    assert finished["readable"] is True
    assert [p["region_ref"] for p in finished["paragraphs"]] == [
        "region-a", "region-b", "region-c",
    ]
    assert finished["stats"]["temp_spool_peak_bytes"] == len(data)

    # 预览端点返回完整已确认页
    p = client.get(f"/api/pages/{sid}/preview")
    assert p.status_code == 200
    assert len(p.json()["paragraphs"]) == 3

    # 状态端点
    s = client.get(f"/api/pages/{sid}")
    assert s.status_code == 200 and s.json()["status"] == "confirmed"

    # 重复 finish 幂等：返回同一份可朗读结论（200）
    again = client.post(f"/api/pages/{sid}/finish")
    assert again.status_code == 200
    assert again.json()["readable"] is True
    assert [p["index"] for p in again.json()["paragraphs"]] == [0, 1, 2]

    # 删除清理
    d = client.delete(f"/api/pages/{sid}")
    assert d.status_code == 200
    assert client.get(f"/api/pages/{sid}").status_code == 404


def test_bad_tail_finish_withdraws_preview(client: TestClient):
    sid = _create(client)
    data = (SAMPLES / "page_bad_tail.xml").read_bytes()
    # 故意按 200 字节硬切（任意字节边界）
    chunks = [data[i:i + 200] for i in range(0, len(data), 200)]
    for seq, chunk in enumerate(chunks):
        r = client.post(f"/api/pages/{sid}/chunks?seq={seq}", content=chunk)
        assert r.status_code == 200, r.text

    r = client.post(f"/api/pages/{sid}/finish")
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["readable"] is False
    assert body["preview_withdrawn"] is True
    codes = [x["code"] for x in body["reasons"]]
    assert "XML_TRUNCATED" in codes

    # 预览被撤回：410 且无正文
    p = client.get(f"/api/pages/{sid}/preview")
    assert p.status_code == 410
    assert p.json()["preview_withdrawn"] is True
    assert "paragraphs" not in p.json()

    # 失败后继续传分片 -> 409
    more = client.post(f"/api/pages/{sid}/chunks", content=b"<x/>")
    assert more.status_code == 409


@pytest.mark.parametrize("sample,expected_code", [
    ("page_duplicate_index.xml", "DUPLICATE_INDEX"),
    ("page_missing_index.xml", "INDEX_GAP"),
    ("page_ref_mismatch.xml", "MISSING_BODY_REGION"),
])
def test_validation_cases_over_http(client: TestClient, sample: str, expected_code: str):
    sid = _create(client)
    data = (SAMPLES / sample).read_bytes()
    r = client.post(f"/api/pages/{sid}/chunks", content=data)
    assert r.status_code == 200, r.text
    f = client.post(f"/api/pages/{sid}/finish")
    assert f.status_code == 422
    codes = [x["code"] for x in f.json()["reasons"]]
    assert expected_code in codes, (sample, codes)
    assert f.json()["preview_withdrawn"] is True


def test_unknown_session_404(client: TestClient):
    assert client.get("/api/pages/nope").status_code == 404
    r = client.post("/api/pages/nope/chunks", content=b"x")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "SESSION_NOT_FOUND"


def test_chunk_seq_mismatch_409(client: TestClient):
    sid = _create(client)
    data = (SAMPLES / "page_shuffled.xml").read_bytes()
    r1 = client.post(f"/api/pages/{sid}/chunks?seq=0", content=data[:50])
    assert r1.status_code == 200
    r2 = client.post(f"/api/pages/{sid}/chunks?seq=9", content=data[50:100])
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "CHUNK_SEQUENCE"
    # 会话已撤回
    assert client.get(f"/api/pages/{sid}/preview").status_code == 410


def test_oversized_segment_returns_413_and_withdraws(client: TestClient):
    sid = _create(client)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?><PcGts xmlns="x"><Page>'
        '<ReadingOrder><OrderedGroup index="0">'
        '<RegionRefIndexed index="0" regionRef="r1"/></OrderedGroup></ReadingOrder>'
        f'<TextRegion id="r1"><TextEquiv><Unicode>{"z" * 5000}</Unicode></TextEquiv></TextRegion>'
        '</Page></PcGts>'
    ).encode()
    r = client.post(f"/api/pages/{sid}/chunks", content=xml)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "SEGMENT_TOO_LARGE"
    assert r.json()["preview_withdrawn"] is True


def test_failed_finish_repeat_is_idempotent(client: TestClient):
    sid = _create(client)
    data = (SAMPLES / "page_missing_index.xml").read_bytes()
    client.post(f"/api/pages/{sid}/chunks", content=data)
    r1 = client.post(f"/api/pages/{sid}/finish")
    assert r1.status_code == 422
    codes1 = [x["code"] for x in r1.json()["reasons"]]
    # 失败会话重复 finish 幂等：同样 422 + 同样原因码
    r2 = client.post(f"/api/pages/{sid}/finish")
    assert r2.status_code == 422
    codes2 = [x["code"] for x in r2.json()["reasons"]]
    assert codes2 == codes1
    assert r2.json()["preview_withdrawn"] is True
