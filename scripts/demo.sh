#!/usr/bin/env bash
#
# 乱序 + 坏尾 API 调用演示（配套 FastAPI 服务）。
#
# 用法：
#   1) 启动服务：docker compose up --build   （或本地：python3 -m uvicorn app.main:app --port 8000）
#   2) 运行本脚本：bash scripts/demo.sh [BASE_URL]
#      默认 BASE_URL=http://127.0.0.1:8000
#
# 脚本会：
#   场景一 上传 samples/page_shuffled.xml（语义分片，复现“后段先到、缺口补齐当次回包”），
#          声明结束并断言得到 index 0,1,2 的完整朗读序列；
#   场景二 上传 samples/page_bad_tail.xml（固定字节硬切，切点可能在 UTF-8 字符中间），
#          声明结束并断言 422 + XML_TRUNCATED + preview_withdrawn=true，预览端点返回 410。
#   最后打印 /api/metrics 的临时文件占用峰值。
# 仅依赖 bash + curl + python3（标准库）。
set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d -t page-demo-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

say() { printf '\n\033[1;36m========== %s ==========\033[0m\n' "$*"; }

# 分片回包紧凑视图：突出本次新齐备的连续段、等待序号与临时文件峰值
summarize_chunk() {
  python3 -c '
import sys, json
d = json.load(sys.stdin)
print(json.dumps({
    "seq": d.get("seq"),
    "chunk_count": d.get("chunk_count"),
    "bytes_received": d.get("bytes_received"),
    "new_indices": d.get("new_indices"),
    "new_paragraphs": [
        {"index": p["index"], "region_ref": p["region_ref"], "text": p["text"]}
        for p in d.get("new_paragraphs", [])
    ],
    "next_index": d.get("next_index"),
    "pending_indices": d.get("pending_indices"),
    "pending_utf8_bytes": d.get("pending_utf8_bytes"),
    "spool_peak_bytes": d["storage"]["spool_peak_bytes"],
    "temp_global_peak_bytes": d["storage"]["temp_global_peak_bytes"],
}, ensure_ascii=False, indent=2))
'
}

say "等待服务就绪 $BASE_URL/health（最多 40 秒）"
ready=0
for _ in $(seq 1 40); do
  if curl -fsS --max-time 2 "$BASE_URL/health" -o "$WORK/health.json" 2>/dev/null; then
    ready=1; break
  fi
  python3 -c 'import time; time.sleep(1)'
done
if [ "$ready" -ne 1 ]; then
  echo "服务在 40 秒内未就绪：$BASE_URL/health" >&2
  echo "请先执行 docker compose up --build -d 或启动 uvicorn" >&2
  exit 2
fi
python3 -m json.tool "$WORK/health.json"

# ---------------------------------------------------------------------------
# 场景一：乱序 PAGE XML
# ---------------------------------------------------------------------------
say "场景一【乱序】page_shuffled.xml 按 TextRegion 语义切成 4 片"
python3 "$ROOT/scripts/make_chunks.py" "$ROOT/samples/page_shuffled.xml" "$WORK/shuffled" --strategy semantic

CREATE1="$(curl -sS -X POST "$BASE_URL/api/pages" -H 'Content-Type: application/json')"
echo "$CREATE1" | python3 -m json.tool
SID1="$(printf '%s' "$CREATE1" | python3 -c 'import sys,json; print(json.load(sys.stdin)["session_id"])')"
echo "SESSION1=$SID1"

i=0
for f in "$WORK"/shuffled/chunk-*.bin; do
  size="$(wc -c < "$f")"
  echo
  echo "--- 分片 seq=$i : $(basename "$f") ($size bytes) -> POST /api/pages/$SID1/chunks?seq=$i ---"
  curl -sS -X POST --data-binary @"$f" \
    -H 'Content-Type: application/octet-stream' \
    "$BASE_URL/api/pages/$SID1/chunks?seq=$i" | summarize_chunk
  i=$((i + 1))
done

say "场景一：客户端声明结束 POST /api/pages/$SID1/finish（期望 200 readable=true）"
HTTP1="$(curl -sS -o "$WORK/finish1.json" -w '%{http_code}' -X POST "$BASE_URL/api/pages/$SID1/finish")"
echo "HTTP $HTTP1"
python3 -m json.tool "$WORK/finish1.json"
[ "$HTTP1" = "200" ]
python3 - "$WORK/finish1.json" <<'PYEOF'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["readable"] is True, d
assert d["preview_withdrawn"] is False
assert [p["index"] for p in d["paragraphs"]] == [0, 1, 2]
assert [p["region_ref"] for p in d["paragraphs"]] == ["region-a", "region-b", "region-c"]
assert "A&B" in d["paragraphs"][0]["text"], d["paragraphs"][0]["text"]
assert "<标签>" in d["paragraphs"][0]["text"]
print("ASSERT 场景一通过：结束结论为可朗读，序列 =",
      [(p["index"], p["region_ref"]) for p in d["paragraphs"]])
print("临时文件峰值 stats =", d["stats"])
PYEOF

say "场景一：GET /api/pages/$SID1/preview（已确认，返回整页 3 段）"
HTTP_P1="$(curl -sS -o "$WORK/preview1.json" -w '%{http_code}' "$BASE_URL/api/pages/$SID1/preview")"
echo "HTTP $HTTP_P1"
python3 -m json.tool "$WORK/preview1.json"
[ "$HTTP_P1" = "200" ]

# ---------------------------------------------------------------------------
# 场景二：坏尾 / 截断
# ---------------------------------------------------------------------------
say "场景二【坏尾】page_bad_tail.xml 按 300 字节硬切（任意字节边界）"
python3 "$ROOT/scripts/make_chunks.py" "$ROOT/samples/page_bad_tail.xml" "$WORK/badtail" --strategy fixed --size 300

CREATE2="$(curl -sS -X POST "$BASE_URL/api/pages" -H 'Content-Type: application/json')"
SID2="$(printf '%s' "$CREATE2" | python3 -c 'import sys,json; print(json.load(sys.stdin)["session_id"])')"
echo "SESSION2=$SID2"

i=0
for f in "$WORK"/badtail/chunk-*.bin; do
  size="$(wc -c < "$f")"
  echo
  echo "--- 坏尾分片 seq=$i : $(basename "$f") ($size bytes) ---"
  curl -sS -X POST --data-binary @"$f" \
    -H 'Content-Type: application/octet-stream' \
    "$BASE_URL/api/pages/$SID2/chunks?seq=$i" | summarize_chunk
  i=$((i + 1))
done

say "场景二：客户端声明结束 POST /finish（期望 422 + 原因 + 撤回预览）"
HTTP2="$(curl -sS -o "$WORK/finish2.json" -w '%{http_code}' -X POST "$BASE_URL/api/pages/$SID2/finish")"
echo "HTTP $HTTP2"
python3 -m json.tool "$WORK/finish2.json"
[ "$HTTP2" = "422" ]
python3 - "$WORK/finish2.json" <<'PYEOF'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["readable"] is False, d
assert d["preview_withdrawn"] is True, d
codes = [r["code"] for r in d["reasons"]]
assert "XML_TRUNCATED" in codes, codes
print("ASSERT 场景二通过：结束结论为不可朗读，原因码 =", codes)
for r in d["reasons"]:
    print("  -", r["code"], ":", r["message"])
print("临时文件峰值 stats =", d["stats"])
PYEOF

say "场景二：GET /preview（失败后整页预览已撤回，期望 410 且不返回正文）"
HTTP_P2="$(curl -sS -o "$WORK/preview2.json" -w '%{http_code}' "$BASE_URL/api/pages/$SID2/preview")"
echo "HTTP $HTTP_P2"
python3 -m json.tool "$WORK/preview2.json"
[ "$HTTP_P2" = "410" ]
python3 - "$WORK/preview2.json" <<'PYEOF'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["preview_withdrawn"] is True
assert not d.get("paragraphs")
print("ASSERT 预览撤回通过：服务端不再提供任何已投递正文")
PYEOF

# ---------------------------------------------------------------------------
# 临时文件峰值
# ---------------------------------------------------------------------------
say "临时文件占用峰值 GET /api/metrics"
curl -sS "$BASE_URL/api/metrics" | python3 -m json.tool

say "全部 API 调用演示与断言通过。会话保留在服务端：$SID1 / $SID2"
echo "清理命令：curl -X DELETE $BASE_URL/api/pages/$SID1 ; curl -X DELETE $BASE_URL/api/pages/$SID2"
