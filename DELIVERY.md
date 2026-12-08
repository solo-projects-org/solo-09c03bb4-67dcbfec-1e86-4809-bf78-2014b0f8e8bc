# 交付说明：PAGE XML 分片朗读校对服务

日期：2026-12-08　分支：`main`（工作区新增交付物，未提交 commit）

## 1. 交付内容

| 路径 | 说明 |
| --- | --- |
| `app/main.py` | FastAPI 应用与全部路由（建会话、分片上传、结束声明、状态、预览、指标、删除、健康检查、CORS、统一错误体） |
| `app/engine.py` | 纯标准库核心：expat 增量解析、PAGE 结构事实累积、`index` 缺口缓冲与连续段投递状态机、结束校验与全部原因码 |
| `app/spool.py` | 每会话临时文件落盘 + 线程安全的临时文件当前/峰值字节统计 |
| `app/config.py` | 限额与目录的环境变量配置（默认 4096 / 16384 / `/tmp/page-ocr-spool`） |
| `Dockerfile` / `docker-compose.yml` / `.dockerignore` | `python:3.12-slim` 镜像、8000 端口、健康检查、`/data/spool` 命名卷、限额环境变量 |
| `requirements.txt` / `requirements-dev.txt` | 运行依赖（fastapi 0.165.2、uvicorn 0.56.0）与测试依赖（pytest、httpx） |
| `samples/page_shuffled.xml` | **乱序主样本**：3 段，`RegionRefIndexed` 顺序为 index 2,0,1，`TextRegion` 物理顺序为 region-c(2), region-b(1), region-a(0)，含 XML 实体 |
| `samples/page_bad_tail.xml` | **坏尾样本**：第二段 Unicode 中途截断、标签未闭合、index=1 引用无正文 |
| `samples/page_duplicate_index.xml` / `page_missing_index.xml` / `page_ref_mismatch.xml` | 重号 / 缺段（缺 index=1）/ 引用失配样本 |
| `scripts/demo.sh` | 乱序 + 坏尾的完整 curl API 调用脚本，带 HTTP 状态与断言（`bash scripts/demo.sh [BASE_URL]`） |
| `scripts/make_chunks.py` | 样本切分工具（`semantic` 按 TextRegion 边界 / `fixed` 按字节硬切） |
| `scripts/check_splits.py` | 任意字节切分一致性核对（枚举全部二分切点 + 随机多分片，`--http` 可走真实服务） |
| `scripts/run_selftest.sh` | 一键自测编排：pytest → 切分核对 → 起 uvicorn → 跑 demo |
| `tests/test_engine.py`（16 个用例）/ `tests/test_api.py`（10 个用例） | 引擎与 HTTP 端到端测试 |
| `README.md` | 运行手册与 API 契约 |

## 2. 需求逐条对照

| 需求 | 实现位置 | 验证方式 |
| --- | --- | --- |
| FastAPI 分片接收单页 UTF-8 PAGE XML | `POST /api/pages/{sid}/chunks`，raw octet-stream 字节片，可选 `?seq=` | `tests/test_api.py`、`demo.sh` 实跑 |
| 支持一个单层 OrderedGroup，每个 TextRegion 含一个 TextEquiv/Unicode | `engine._on_start/_on_end` 按本地标签名（兼容前缀/默认命名空间）计数；结束校验 `MULTIPLE_ORDERED_GROUPS`/`BAD_GROUP_CHILD`/`TEXTEQUIV_COUNT`/`UNICODE_COUNT` | 26 个 pytest；构造用例覆盖 |
| 正文区块 XML 中可乱序，按 `RegionRefIndexed@index` 升序回传区号与正文 | `ref_by_index` + 投递游标 `cursor`；结束包 `paragraphs` 按 index 排序 | 乱序样本断言序列 `[(0,region-a),(1,region-b),(2,region-c)]` |
| 后段先到等前段，补齐当次回包给出新齐备连续段 | `_pump`：连续前缀直接投递；被缺口挡住的段进 `pending`；缺口补齐同一次 feed 吐整个连续 run | demo 转录：seq1 回 `pending=[2]`、seq2 `pending=[1,2]`、seq3 `new_indices=[0,1,2]` |
| 结束时 XML 完整、序号唯一、引用与正文区号一一对应才确认可朗读 | `finish()`：expat 最终化 + `_validate_structure`（重号、`0..n-1` 连续、ref↔id 双射、TextEquiv/Unicode 计数） | 正常样本 200 `readable=true`；三类坏样本 422 对应原因码 |
| 缺段、重号、截断须报原因并撤回整页预览 | 原因码 `INDEX_GAP`（`details.missing`）、`DUPLICATE_INDEX`、`XML_TRUNCATED`（附 expat 码/行列）等；失败即 `preview_withdrawn=true`，`GET /preview` 返回 410 且无正文 | demo 坏尾实跑：422 + `['XML_TRUNCATED','MISSING_BODY_REGION']`，预览 410；API 测试断言 |
| 单段 ≤ 4 KiB（UTF-8） | Unicode 累积时按 `len(chunk.encode('utf-8'))` 增量计数，超限抛 `SEGMENT_TOO_LARGE`（413，会话失败）；恰好 4096 放行、4097 拒绝 | `test_segment_over_4kiB_rejected`（引擎 + HTTP 各一） |
| 待发正文内存至多暂存 16 KiB（UTF-8） | 仅被缺口挡住的 `pending` 计字节，超 16384 抛 `PENDING_BUFFER_EXCEEDED`（413）；实测 5×4096 阻塞段在第 5 段触发，触发前恰为 16384 | `test_pending_buffer_16kiB_cap`、`test_api.test_oversized_segment_returns_413...` |
| 另报临时文件占用峰值 | `SpoolFile` 每片 flush 落盘；`TempUsageTracker` 统计会话 `spool_peak_bytes` 与进程 `temp_global_peak_bytes`；每个分片/结束回包、`GET /api/metrics`、`/health` 均输出 | 实跑 `ls` 见临时文件恰为 2415 字节、metrics `peak_bytes=2415`；DELETE 后文件消失 |
| 任意字节切分的段落序列与结束结论一致 | expat 增量解析（缓冲跨片 token/多字节字符）+ 与切点无关的状态机；`check_splits.py` 全枚举 | **4152 种切分全部一致**（含每个二分切点 + 随机多分片；另对真实 HTTP 抽样 16 组，合计 4168 种） |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（端口 8000、健康检查、卷、限额环境变量） | compose YAML 经 PyYAML 解析校验；**本沙箱无 docker/podman 运行时，未实际 build/up**（见余项） |
| 附乱序和坏尾的 API 调用 | `scripts/demo.sh`（curl 建会话→分片→finish→preview→metrics，含断言） | 实跑退出码 0，三组 ASSERT 全部通过 |
| 交付前核对改动并试跑 | `compileall` 通过；`scripts/run_selftest.sh` 全链路退出码 0；服务端日志无 traceback | 见第 3 节 |

## 3. 自测结果（本环境实测）

环境：Linux x86_64，Python 3.11.2（系统），用户态安装 fastapi 0.165.2 / uvicorn 0.56.0 /
httpx 0.29.0 / pytest 9.2.0 / PyYAML 6.0.4；`curl` 可用；**无 docker CLI / daemon / podman**。

1. **单元 + API 测试**：`python3 -m pytest tests/ -q`
   → `26 passed`（16 引擎用例 + 10 FastAPI TestClient 用例），无失败。
2. **任意字节切分一致性**：`python3 scripts/check_splits.py`
   - `page_shuffled.xml`（2415 B，含中文与实体）：枚举全部 2414 个二分切点 + 400 组随机
     2–8 分片，共 **2814 种**，基准结论 `readable=True`、序列 `[(0,region-a),(1,region-b),(2,region-c)]`，
     全部与基准签名一致；
   - `page_bad_tail.xml`（1189 B）：全部 1188 个二分切点 + 150 组随机切分，共 **1338 种**，
     结论稳定为 `readable=False / withdrawn=True / codes=('XML_TRUNCATED','MISSING_BODY_REGION')`；
   - 重号 / 缺段 / 引用失配样本分别稳定报 `DUPLICATE_INDEX` / `INDEX_GAP(missing=[1])` /
     `MISSING_BODY_REGION`；
   - 合计 **4152 种切分通过**。另对运行中的 uvicorn 加 `--http` 抽样 16 组真实 HTTP 切分，
     合计 **4168 种**一致。
3. **端到端演示**：`bash scripts/run_selftest.sh`（自动起 uvicorn:8000 → 跑 `demo.sh` → 退出清理）
   → 脚本退出码 **0**。关键实测回包：
   - 乱序场景 4 个语义分片：`new_indices` 依次为 `[] → []（pending [2], 142 B）→
     []（pending [1,2], 281 B）→ [0,1,2]（当次给出 region-a/b/c 全文，实体已还原）`；
     `finish` HTTP 200，断言序列与实体文本通过；`preview` HTTP 200 返回 3 段。
   - 坏尾场景 4 个 300 B 硬切分片：第 4 片已提前回传 index=0 完整段（校对员可先核对）；
     `finish` HTTP **422**，原因 `XML_TRUNCATED: no element found (line 25, column 0)` +
     `MISSING_BODY_REGION: index=1 → 'region-r2'`，`preview_withdrawn=true`；
     `GET /preview` HTTP **410** 且无正文；两条 ASSERT 通过。
   - `/api/metrics` 实测：`temp_spool.peak_bytes` 随上传增长（两会话合计 3604 B），
     `sessions.active=2`。
4. **临时文件峰值专项**：8011 端口单独验证，单会话整文件上传后
   `ls -la /tmp/page-ocr-verify-spool/` 见 `pagexml-*.xml` 大小恰为 **2415 B**（flush 生效），
   metrics `active_bytes=peak_bytes=2415, active_files=1`；`DELETE` 后文件被 unlink、目录清空。
5. **代码核对**：`python3 -m compileall app scripts tests` 通过；uvicorn 访问日志中
   无 Traceback/500（422/409/410 均为设计内业务状态码）；自测编排结束后端口释放、
   服务进程被 trap 回收、spool 临时文件随 lifespan 关闭清理。

复现命令：

```bash
python3 -m pytest tests/ -q
python3 scripts/check_splits.py
bash scripts/run_selftest.sh
# 或容器方式（在有 Docker 的环境）：
docker compose up --build -d && bash scripts/demo.sh
```

## 4. 余项与说明

1. **Docker 构建未在本沙箱实跑**：环境中没有 `docker`/`podman` 可执行文件或守护进程，
   因此 `docker compose build/up` 未实际执行；已用 PyYAML 校验 `docker-compose.yml` 结构，
   且镜像内依赖与本地试跑版本完全一致（`requirements.txt` 固定为实测通过的
   fastapi 0.165.2 / uvicorn[standard] 0.56.0，基础镜像 `python:3.12-slim`）。
   在具备 Docker 的机器上按 README 三条命令即可启动；如构建时 PyPI 有新版兼容问题，
   可放宽为 `fastapi>=0.115`、`uvicorn[standard]>=0.30`。
2. **会话为内存态**：会话表与解析器状态保存在进程内，服务重启后进行中的会话丢失
   （优雅退出时会删除其临时文件）；未做持久化与多副本部署。单页校对场景足够；
   若要多实例/长期留存，需把会话状态与 spool 迁到共享存储/Redis。
3. **无自动过期回收**：未调用 `DELETE` 的会话会保留临时文件直到进程优雅退出；
   已提供 `DELETE /api/pages/{sid}` 与 metrics，后续可加 TTL 后台清扫（`spool.py` 已具备统计基础）。
4. **无鉴权/限流**：按任务定位为内网校对工具，未加认证与每客户端速率限制；
   暴露到公网前应在反向代理层加鉴权与请求体大小限制。
5. **输入形态约定**：严格支持“一个单层 OrderedGroup + 每 TextRegion 一个 TextEquiv/Unicode”；
   多 OrderedGroup、嵌套组、多个 TextEquiv/Unicode、缺 id 等都会在结束时给出明确原因并撤回，
   但不会尝试“尽力而为”的宽松推断（避免朗读顺序歧义）。
6. 工作区当前为未提交的新文件（仓库仍在 `main`，最近提交为初始归档）；
   按约定未自动创建 git commit，如需入库可再执行提交。
