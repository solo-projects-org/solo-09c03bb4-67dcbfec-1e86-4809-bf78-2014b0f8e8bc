# PAGE XML 分片朗读校对服务（FastAPI）

校对员接收单页 OCR 的 UTF-8 PAGE XML 时，可在**上传结束前**按朗读顺序核对已经齐备的段落。
服务以分片方式接收 XML 字节流，增量解析其中的 `ReadingOrder/OrderedGroup/RegionRefIndexed`
与 `Page/TextRegion/TextEquiv/Unicode`，按 `RegionRefIndexed@index` 升序推进连续段：

- 高序号段先到、低序号缺口未补时，先齐备的段进入内存待发缓冲并等待；
- 缺口一旦在某个分片补齐，**当次回包**立即给出所有新齐备的连续段（可能一次多段）；
- 客户端声明结束（`POST /finish`）时，只有 XML 完整、`index` 唯一且连续、
  引用区号与 `TextRegion` 一一对应、每个 `TextRegion` 恰有一个 `TextEquiv/Unicode`，
  才返回 `readable=true` 的完整朗读序列；
- 缺段（`INDEX_GAP`）、重号（`DUPLICATE_INDEX`）、截断/坏尾（`XML_TRUNCATED`）等
  一律返回 422 + 原因列表 + `preview_withdrawn=true`，`GET /preview` 返回 410，
  即**撤回整页预览**。

限额（均按 UTF-8 字节计，可用环境变量覆盖）：单段正文 ≤ **4 KiB**；
被缺口挡住、暂存在内存中的待发正文合计 ≤ **16 KiB**；XML 原始字节落临时文件，
每个回包与 `/api/metrics` 都报告临时文件占用与进程峰值。

## 目录结构

```
app/
  main.py        FastAPI 路由：建会话 / 分片 / 结束 / 状态 / 预览 / 指标 / 删除
  engine.py      纯标准库增量解析器（expat）+ 序号缺口缓冲 + 连续段投递状态机 + 结束校验
  spool.py       分片 XML 临时文件池与占用峰值统计
  config.py      环境变量与限额
samples/         演示/测试用 PAGE XML（乱序、坏尾、重号、缺段、引用失配）
scripts/
  demo.sh              乱序 + 坏尾的完整 curl API 调用演示（含断言）
  make_chunks.py       把样本切成语义/固定字节分片
  check_splits.py      任意字节切分一致性核对（全切点 + 随机多分片，可选 --http）
  run_selftest.sh      一键自测：pytest + 切分核对 + 起服务跑 demo
tests/           pytest：引擎状态机/限额/校验 + FastAPI TestClient 端到端
Dockerfile       python:3.12-slim + uvicorn + 健康检查
docker-compose.yml   启动服务并挂载临时文件卷
```

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
docker compose up --build -d
docker compose ps          # 健康检查通过后
bash scripts/demo.sh       # 对 http://127.0.0.1:8000 跑乱序/坏尾两组 API 调用
```

服务监听 `http://127.0.0.1:8000`，交互文档在 `http://127.0.0.1:8000/docs`，
健康检查 `GET /health`，指标 `GET /api/metrics`。

> 容器内临时分片目录为 `/data/spool`（命名卷 `page_spool`），限额由 compose
> 环境变量显式设为 4096 / 16384。

### 方式二：本地直接运行（Python 3.11+）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另开终端
bash scripts/demo.sh http://127.0.0.1:8000
```

## API 契约

所有接口返回 JSON。会话 ID 由 `POST /api/pages` 创建。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/pages` | 创建上传会话，返回 `session_id` 与端点 |
| `POST` | `/api/pages/{sid}/chunks?seq=N` | 上传一个按序字节分片；body 为 XML 原始字节（`application/octet-stream`）；`seq` 可选，从 0 递增，用于检测分片乱序/重复 |
| `POST` | `/api/pages/{sid}/finish` | 声明上传结束；成功 200 + 完整段落，校验失败 422 + 原因 + 撤回标记（幂等，重复调用返回同一结论） |
| `GET` | `/api/pages/{sid}` | 会话状态、已投递/等待序号、原因、统计与临时文件峰值 |
| `GET` | `/api/pages/{sid}/preview` | 已投递连续预览；`failed` 后返回 **410** 且不含正文 |
| `DELETE` | `/api/pages/{sid}` | 关闭并删除该会话临时文件 |
| `GET` | `/api/metrics` | 进程级临时文件当前/峰值字节、会话数、限额 |
| `GET` | `/health` | 健康检查 |

### 分片回包（关键）

```json
{
  "session_id": "b91e…",
  "seq": 3,
  "chunk_count": 4,
  "bytes_received": 2415,
  "new_indices": [0, 1, 2],
  "new_paragraphs": [
    {"index": 0, "region_ref": "region-a", "text": "第一段……"},
    {"index": 1, "region_ref": "region-b", "text": "第二段……"},
    {"index": 2, "region_ref": "region-c", "text": "第三段……"}
  ],
  "next_index": 3,
  "pending_indices": [],
  "pending_utf8_bytes": 0,
  "limits": {"segment_max_utf8_bytes": 4096, "pending_max_utf8_bytes": 16384},
  "storage": {"spool_bytes": 2415, "spool_peak_bytes": 2415,
               "temp_active_bytes": 2415, "temp_global_peak_bytes": 2415}
}
```

- `new_paragraphs` 是**本次分片导致缺口补齐后新可投递的连续段**，按 index 升序；
  没有新补齐时为空数组，`pending_indices` 列出仍在等待的高序号段。
- 客户端把每个回包的 `new_paragraphs` 顺序追加到本地预览即可。

### 结束结论

成功（HTTP 200）：

```json
{"status": "confirmed", "readable": true, "preview_withdrawn": false,
 "paragraph_count": 3,
 "paragraphs": [{"index": 0, "region_ref": "region-a", "text": "……"}]}
```

失败（HTTP 422）：

```json
{"status": "failed", "readable": false, "preview_withdrawn": true,
 "reasons": [{"code": "XML_TRUNCATED", "message": "XML 被截断或尾部不完整：……", "details": {}}],
 "stats": {"chunks": 4, "xml_bytes": 1189, "temp_spool_peak_bytes": 1189,
           "pending_peak_utf8_bytes": 57, "delivered_paragraphs": 1}}
```

主要原因码：`XML_TRUNCATED` / `XML_MALFORMED` / `NO_ORDERED_GROUP` /
`MULTIPLE_ORDERED_GROUPS` / `BAD_GROUP_CHILD` / `BAD_REF_ENTRY` /
`DUPLICATE_INDEX`（重号）/ `INDEX_GAP`（缺段，`details.missing` 给出缺号）/
`DUPLICATE_REGION_ID` / `MISSING_BODY_REGION`（引用无正文）/
`UNREFERENCED_REGION`（正文未被引用）/ `REGION_REF_MULTIPLE`（一对多）/
`TEXTEQUIV_COUNT` / `UNICODE_COUNT` / `SEGMENT_TOO_LARGE`（413）/
`PENDING_BUFFER_EXCEEDED`（413）/ `CHUNK_SEQUENCE`（409）/ `SESSION_NOT_FOUND`（404）。

### 手写 curl 调用

乱序样本（语义分片可直接用 `scripts/make_chunks.py` 生成，或先用整文件单分片）：

```bash
BASE=http://127.0.0.1:8000
SID=$(curl -sS -X POST $BASE/api/pages | python3 -c 'import sys,json;print(json.load(sys.stdin)["session_id"])')

# 任意字节切分：例如把样本切成两片
head -c 1200 samples/page_shuffled.xml > /tmp/c0.bin
tail -c +1201 samples/page_shuffled.xml > /tmp/c1.bin
curl -sS -X POST --data-binary @/tmp/c0.bin -H 'Content-Type: application/octet-stream' \
  "$BASE/api/pages/$SID/chunks?seq=0"
curl -sS -X POST --data-binary @/tmp/c1.bin -H 'Content-Type: application/octet-stream' \
  "$BASE/api/pages/$SID/chunks?seq=1"
curl -sS -X POST "$BASE/api/pages/$SID/finish" | python3 -m json.tool
```

坏尾样本：

```bash
SID2=$(curl -sS -X POST $BASE/api/pages | python3 -c 'import sys,json;print(json.load(sys.stdin)["session_id"])')
curl -sS -X POST --data-binary @samples/page_bad_tail.xml \
  -H 'Content-Type: application/octet-stream' "$BASE/api/pages/$SID2/chunks?seq=0"
curl -sS -X POST -w '\nHTTP %{http_code}\n' "$BASE/api/pages/$SID2/finish"
curl -sS -w '\nHTTP %{http_code}\n' "$BASE/api/pages/$SID2/preview"   # 期望 410
```

## 任意字节切分一致性

解析器基于 `xml.parsers.expat` 的增量模式（`Parse(data, False)` + 结束 `Parse(b"", True)`），
跨分片的不完整标记与被字节边界切开的 UTF-8 多字节字符由 expat 缓存重组；
投递状态机只依赖按序拼接后的解析事实，与切点无关。

```bash
python3 scripts/check_splits.py                 # 全枚举每个二分切点 + 400/150 组随机多分片
python3 scripts/check_splits.py --http http://127.0.0.1:8000   # 额外走真实 HTTP 抽样
bash scripts/run_selftest.sh                    # 一键：pytest + 切分核对 + 起服务跑 demo
```

## 限额与资源模型

- 每个会话的 XML 字节按序追加到一个 `tempfile.mkstemp` 临时文件（`PAGE_SPOOL_DIR`，
  容器内 `/data/spool`），每片写入后 flush，磁盘占用与统计一致；`DELETE` 或进程
  优雅退出（lifespan shutdown）会关闭并删除。
- 只有“已解析齐备但被 index 缺口挡住、尚未回传”的段落正文驻留内存 `pending`，
  其 UTF-8 字节合计超过 `PAGE_PENDING_LIMIT_BYTES`（默认 16384）即 413 并撤回会话；
  单段 Unicode 正文在累积时按 UTF-8 字节计数，超过 `PAGE_SEGMENT_LIMIT_BYTES`
  （默认 4096）即 413。
- 回包中的 `storage` 与 `/api/metrics` 报告会话 `spool_peak_bytes` 与进程级
  `temp_global_peak_bytes` / `peak_bytes`。

## 支持的 PAGE 形态

- 单页、UTF-8；根为 PAGE `PcGts`（默认命名空间或带前缀均可，按本地标签名识别）。
- **恰好一个**单层 `OrderedGroup`：其直接子元素仅为 `RegionRefIndexed`，
  每个含非负整数 `index` 与非空 `regionRef`。
- 每个 `TextRegion` 有 `id`，且恰含一个 `TextEquiv`，其下恰有一个 `Unicode`
  （实体如 `&amp;` 会被还原后再计入 UTF-8 长度）。
- `RegionRefIndexed` 与 `TextRegion` 在 XML 中的物理顺序均可乱序；
  朗读顺序一律以 `index` 升序为准，结束时要求序号恰为 `0..n-1`、引用与正文区号双射。
