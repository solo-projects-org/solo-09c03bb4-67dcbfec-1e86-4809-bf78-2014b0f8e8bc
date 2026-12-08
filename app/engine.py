"""单页 UTF-8 PAGE XML 的分片接收、增量解析与朗读顺序组装。

设计要点
--------
1. 每个上传会话持有一个 ``xml.parsers.expat`` 增量解析器；HTTP 分片按序喂入，
   expat 自身会缓冲被字节边界切开的标记 / 多字节 UTF-8 字符，因此任意字节切分
   都不影响解析结果（由 scripts/check_splits.py 逐切点验证）。
2. PAGE 中 ``ReadingOrder/OrderedGroup/RegionRefIndexed`` 给出 index -> regionRef
   的朗读顺序；``Page/TextRegion`` 给出 region id -> TextEquiv/Unicode 正文。
   两类元素在 XML 中都允许乱序出现，因此解析期只累积事实，投递期按 index 做
   连续前缀推进。
3. 序号 ``cursor`` 从 0 开始：只有 index==cursor 的段落“引用+正文”都齐备才投递；
   更高序号先齐备时进入内存待发缓冲（受 16 KiB UTF-8 上限约束），缺口补齐后的
   同一次 ``feed`` 回包会一次性给出所有新补齐的连续段。
4. 客户端声明结束时调用 :meth:`PageSession.finish`：先 finalize XML（截断/坏尾
   会在此报错），再校验序号唯一、0..n-1 连续、引用与 TextRegion 一一对应、
   每个 TextRegion 恰有一个 TextEquiv/Unicode。任何不满足都把会话置为
   ``failed`` 并标记 ``preview_withdrawn``，同时返回全部原因。

本模块只依赖标准库，便于在没有 FastAPI 的环境中直接做切分一致性核对。
"""

from __future__ import annotations

import threading
import uuid
import xml.parsers.expat as expat
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Optional

from .spool import SpoolFile, TempUsageTracker

# ---- 限额（默认值与 app.config 一致，会话可注入） ----
DEFAULT_SEGMENT_LIMIT = 4 * 1024       # 单段正文 4 KiB（UTF-8）
DEFAULT_PENDING_LIMIT = 16 * 1024      # 待发正文内存上限 16 KiB（UTF-8）

# ---- 原因码 ----
XML_TRUNCATED = "XML_TRUNCATED"                    # XML 截断 / 未闭合（坏尾）
XML_MALFORMED = "XML_MALFORMED"                    # XML 格式错误
NO_ORDERED_GROUP = "NO_ORDERED_GROUP"              # 缺少单层 OrderedGroup
MULTIPLE_ORDERED_GROUPS = "MULTIPLE_ORDERED_GROUPS"  # OrderedGroup 多于一个/嵌套
BAD_GROUP_CHILD = "BAD_GROUP_CHILD"                # OrderedGroup 直接子元素不是 RegionRefIndexed
BAD_REF_ENTRY = "BAD_REF_ENTRY"                   # RegionRefIndexed 缺 index/regionRef 或 index 非法
DUPLICATE_INDEX = "DUPLICATE_INDEX"                # 序号重号
INDEX_GAP = "INDEX_GAP"                            # 序号缺段（不连续 / 缺 0）
EMPTY_ORDER = "EMPTY_ORDER"                        # OrderedGroup 中没有任何 RegionRefIndexed
DUPLICATE_REGION_ID = "DUPLICATE_REGION_ID"        # TextRegion id 重复
MISSING_REGION_ID = "MISSING_REGION_ID"            # TextRegion 缺少 id
MISSING_BODY_REGION = "MISSING_BODY_REGION"        # 引用的正文区号不存在
UNREFERENCED_REGION = "UNREFERENCED_REGION"        # 正文区块未被任何引用指向
REGION_REF_MULTIPLE = "REGION_REF_MULTIPLE"        # 同一正文区号被多次引用（非一一对应）
TEXTEQUIV_COUNT = "TEXTEQUIV_COUNT"                # TextEquiv 数量不为 1
UNICODE_COUNT = "UNICODE_COUNT"                    # Unicode 数量不为 1
SEGMENT_TOO_LARGE = "SEGMENT_TOO_LARGE"            # 单段超过 4 KiB
PENDING_BUFFER_EXCEEDED = "PENDING_BUFFER_EXCEEDED"  # 待发缓冲超过 16 KiB
CHUNK_SEQUENCE = "CHUNK_SEQUENCE"                  # 分片序号不连续/重复
SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
SESSION_FINISHED = "SESSION_FINISHED"              # 会话已终结，拒绝继续写入
SPOOL_IO_ERROR = "SPOOL_IO_ERROR"


class PageError(Exception):
    """可直接映射为 HTTP 响应的协议错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int = 422,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}


@dataclass
class Reason:
    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


@dataclass
class RefEntry:
    index: int
    region_ref: str
    arrival: int  # 在 XML 中出现的先后，仅用于稳定排序/诊断


@dataclass
class Paragraph:
    index: int
    region_ref: str
    text: str
    utf8_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "region_ref": self.region_ref,
            "text": self.text,
            "utf8_bytes": self.utf8_bytes,
        }


def _local_name(qname: str) -> str:
    """去掉 XML 命名空间前缀（expat 未开 namespace 处理时给的是 QName）。"""
    return qname.split(":", 1)[-1]


class PageSession:
    """一个单页 XML 的分片接收会话与状态机。线程安全（路由在线程/协程中调用）。"""

    def __init__(
        self,
        spool: SpoolFile,
        tracker: TempUsageTracker,
        segment_limit: int = DEFAULT_SEGMENT_LIMIT,
        pending_limit: int = DEFAULT_PENDING_LIMIT,
    ) -> None:
        self.id = uuid.uuid4().hex
        self.lock = threading.RLock()
        self.spool = spool
        self.tracker = tracker
        self.segment_limit = segment_limit
        self.pending_limit = pending_limit

        # receiving -> confirmed | failed
        self.status = "receiving"
        self.reasons: list[Reason] = []
        self.final_result: Optional[dict[str, Any]] = None

        # 分片计数 / 客户端声明的 seq 校验
        self.chunk_count = 0
        self.expected_seq = 0

        # ---- 增量解析器与解析上下文 ----
        self._parser = expat.ParserCreate()
        self._stack: list[str] = []
        self.root_tag: Optional[str] = None
        self.root_closed = False

        self.group_count = 0
        self._group_depth: Optional[int] = None
        self.bad_group_children: list[dict[str, str]] = []

        self.refs: list[RefEntry] = []
        self.bad_ref_entries: list[dict[str, Any]] = []
        self.index_counts: dict[int, int] = Counter()
        # index -> 首个 regionRef（用于乱序投递；重号在 finish 时判失败）
        self.ref_by_index: dict[int, str] = {}

        self.region_text: dict[str, str] = {}          # region id -> 正文（首个）
        self.region_bytes: dict[str, int] = {}
        self.region_meta: dict[str, dict[str, int]] = {}
        self.duplicate_region_ids: set[str] = set()
        self.region_without_id = 0

        # 当前正在解析的 TextRegion / Unicode 累积状态
        self._cur_region_id: Optional[str] = None
        self._cur_equiv_count = 0
        self._cur_unicode_count = 0
        self._unicode_active = False
        self._unicode_parts: list[str] = []
        self._unicode_bytes = 0

        # ---- 投递状态机 ----
        self.cursor = 0                               # 下一个应投递的 index
        self.delivered: list[Paragraph] = []          # 已随回包发出的连续段
        self.pending: dict[int, Paragraph] = {}       # 已齐备但被缺口挡住的段
        self.pending_bytes = 0
        self.pending_peak_bytes = 0

        self._install_handlers()

    # ------------------------------------------------------------------
    # expat 处理器
    # ------------------------------------------------------------------
    def _install_handlers(self) -> None:
        self._parser.StartElementHandler = self._on_start
        self._parser.EndElementHandler = self._on_end
        self._parser.CharacterDataHandler = self._on_char

    def _on_start(self, qname: str, attrs: dict[str, str]) -> None:
        tag = _local_name(qname)
        self._stack.append(tag)
        depth = len(self._stack)
        if self.root_tag is None:
            self.root_tag = tag

        if tag == "OrderedGroup":
            self.group_count += 1
            self._group_depth = depth
            return

        # OrderedGroup 的直接子元素（单层）
        if self._group_depth is not None and depth == self._group_depth + 1:
            if tag == "RegionRefIndexed":
                self._handle_ref(attrs)
            else:
                self.bad_group_children.append({"tag": tag})
            return

        if tag == "TextRegion":
            rid = attrs.get("id")
            self._cur_region_id = rid
            self._cur_equiv_count = 0
            self._cur_unicode_count = 0
            self._unicode_active = False
            self._unicode_parts = []
            self._unicode_bytes = 0
            if rid is None:
                self.region_without_id += 1
            elif rid in self.region_text:
                self.duplicate_region_ids.add(rid)
            return

        if tag == "TextEquiv":
            parent = self._stack[-2] if len(self._stack) >= 2 else ""
            if parent == "TextRegion":
                self._cur_equiv_count += 1
            return

        if tag == "Unicode":
            parent = self._stack[-2] if len(self._stack) >= 2 else ""
            if parent == "TextEquiv":
                self._unicode_active = True
                self._cur_unicode_count += 1
                self._unicode_parts = []
                self._unicode_bytes = 0
            return

    def _handle_ref(self, attrs: dict[str, str]) -> None:
        raw_index = attrs.get("index")
        raw_ref = attrs.get("regionRef")
        bad: dict[str, Any] = {"raw_index": raw_index, "region_ref": raw_ref}
        try:
            index = int(raw_index)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            bad["reason"] = "index 不是整数"
            self.bad_ref_entries.append(bad)
            return
        if index < 0:
            bad["reason"] = "index 为负数"
            self.bad_ref_entries.append(bad)
            return
        if not raw_ref:
            bad["reason"] = "缺少 regionRef"
            self.bad_ref_entries.append(bad)
            return
        entry = RefEntry(index=index, region_ref=raw_ref, arrival=len(self.refs))
        self.refs.append(entry)
        self.index_counts[index] += 1
        self.ref_by_index.setdefault(index, raw_ref)

    def _on_char(self, data: str) -> None:
        if not self._unicode_active:
            return
        # 限额按逻辑正文的 UTF-8 字节计（实体由 expat 还原后再编码）
        self._unicode_bytes += len(data.encode("utf-8"))
        if self._unicode_bytes > self.segment_limit:
            raise PageError(
                SEGMENT_TOO_LARGE,
                f"单个 TextRegion 正文为 {self._unicode_bytes} UTF-8 字节，"
                f"超过单段 {self.segment_limit} 字节（4 KiB）上限",
                http_status=413,
                details={
                    "limit_bytes": self.segment_limit,
                    "observed_bytes": self._unicode_bytes,
                    "region_id": self._cur_region_id,
                },
            )
        self._unicode_parts.append(data)

    def _on_end(self, qname: str) -> None:
        tag = _local_name(qname)

        if tag == "Unicode":
            self._unicode_active = False
        elif tag == "TextRegion":
            rid = self._cur_region_id
            text = "".join(self._unicode_parts)
            size = len(text.encode("utf-8"))
            if size > self.segment_limit:
                raise PageError(
                    SEGMENT_TOO_LARGE,
                    f"单个 TextRegion 正文为 {size} UTF-8 字节，超过 {self.segment_limit} 上限",
                    http_status=413,
                    details={"limit_bytes": self.segment_limit, "observed_bytes": size, "region_id": rid},
                )
            meta = {
                "text_equiv_count": self._cur_equiv_count,
                "unicode_count": self._cur_unicode_count,
                "utf8_bytes": size,
            }
            if rid is not None:
                self.region_meta[rid] = meta
                if rid not in self.region_text:
                    self.region_text[rid] = text
                    self.region_bytes[rid] = size
                else:
                    self.duplicate_region_ids.add(rid)
            self._cur_region_id = None
            self._unicode_parts = []
            self._unicode_bytes = 0
        elif tag == "OrderedGroup":
            self._group_depth = None

        if self._stack:
            self._stack.pop()
        if not self._stack:
            self.root_closed = True

    # ------------------------------------------------------------------
    # 分片喂入与连续段投递
    # ------------------------------------------------------------------
    def feed(self, data: bytes, seq: Optional[int] = None) -> dict[str, Any]:
        """接收一个按序字节分片，返回本次回包载荷（含新齐备的连续段）。"""
        with self.lock:
            if self.status != "receiving":
                raise PageError(
                    SESSION_FINISHED,
                    f"会话 {self.id} 已处于 {self.status} 终态，不能再接收分片",
                    http_status=409,
                    details={"status": self.status, "reasons": [r.to_dict() for r in self.reasons]},
                )

            if seq is not None:
                if seq != self.expected_seq:
                    reason = Reason(
                        CHUNK_SEQUENCE,
                        f"分片序号乱序或重复：期望 seq={self.expected_seq}，实际 seq={seq}",
                        {"expected_seq": self.expected_seq, "got_seq": seq},
                    )
                    self._mark_failed([reason])
                    raise PageError(CHUNK_SEQUENCE, reason.message, 409, reason.details)
                self.expected_seq += 1
            self.chunk_count += 1

            try:
                self.spool.write(data)
                self.tracker.note_write(len(data))
            except OSError as exc:  # 磁盘等 IO 问题
                raise PageError(SPOOL_IO_ERROR, f"临时文件写入失败：{exc}", 500) from exc

            try:
                # isFinal=False：不要求文档闭合，expat 会缓存跨分片的不完整 token
                self._parser.Parse(data, False)
            except PageError as exc:
                self._mark_failed([Reason(exc.code, exc.message, exc.details)])
                raise
            except expat.ExpatError as exc:
                code, message = self._describe_expat_error(exc, final=False)
                reason = Reason(code, message, {
                    "line": exc.lineno,
                    "column": exc.offset,
                    "expat_code": exc.code,
                })
                self._mark_failed([reason])
                raise PageError(code, message, http_status=400, details=reason.details) from exc

            newly = self._pump()
            return self._chunk_payload(newly, seq)

    def _pump(self) -> list[Paragraph]:
        """推进投递状态机，返回本次回包应给出的“新齐备连续段”。

        记账语义与需求一致：
          * 从 cursor 起的连续前缀一旦引用+正文齐备就**直接随本次回包投递**，
            不进入待发内存缓冲；若该段此前已因缺口暂存在 ``pending``，则弹出复用；
          * 只有 index > cursor、已齐备但被前面的缺口挡住的段才进入 ``pending``，
            其 UTF-8 字节合计受 pending_limit（16 KiB）约束。
        """
        newly: list[Paragraph] = []

        # 1) 吐出从 cursor 开始的连续前缀（可能一次性补出多段）
        while True:
            if self.cursor in self.pending:
                para = self.pending.pop(self.cursor)
                self.pending_bytes -= para.utf8_bytes
            else:
                ref = self.ref_by_index.get(self.cursor)
                if ref is None:
                    break  # 该序号没有引用（缺号/尚未解析到）
                text = self.region_text.get(ref)
                if text is None:
                    break  # 引用在，但对应正文区块还没到
                para = Paragraph(
                    index=self.cursor,
                    region_ref=ref,
                    text=text,
                    utf8_bytes=len(text.encode("utf-8")),
                )
            self.delivered.append(para)
            newly.append(para)
            self.cursor += 1

        # 2) 收集“已齐备但被缺口挡住”的高序号段到待发缓冲，并执行 16 KiB 上限
        for index, ref in self.ref_by_index.items():
            if index < self.cursor or index in self.pending:
                continue
            text = self.region_text.get(ref)
            if text is None:
                continue
            size = len(text.encode("utf-8"))
            if self.pending_bytes + size > self.pending_limit:
                reason = Reason(
                    PENDING_BUFFER_EXCEEDED,
                    f"待发正文将达 {self.pending_bytes + size} UTF-8 字节，"
                    f"超过内存暂存上限 {self.pending_limit}（16 KiB）",
                    {
                        "pending_bytes": self.pending_bytes,
                        "segment_bytes": size,
                        "limit_bytes": self.pending_limit,
                        "index": index,
                        "region_ref": ref,
                    },
                )
                self._mark_failed([reason])
                raise PageError(PENDING_BUFFER_EXCEEDED, reason.message, 413, reason.details)
            self.pending[index] = Paragraph(index=index, region_ref=ref, text=text, utf8_bytes=size)
            self.pending_bytes += size
            if self.pending_bytes > self.pending_peak_bytes:
                self.pending_peak_bytes = self.pending_bytes

        return newly

    # ------------------------------------------------------------------
    # 结束声明与完整校验
    # ------------------------------------------------------------------
    def finish(self) -> dict[str, Any]:
        """客户端声明上传结束；返回结束结论载荷（失败时由路由映射为 422）。

        幂等：重复声明返回同一份终态结论（200 可朗读 / 422 撤回），
        便于客户端在网络重试时得到一致的结束结论。
        """
        with self.lock:
            if self.status in ("confirmed", "failed") and self.final_result is not None:
                return self.final_result
            if self.status == "failed":
                # 会话在分片阶段已因限额/解析/序号错误终止：把已记录原因汇总为结论
                result = self._build_finish_result(confirmed=False, reasons=list(self.reasons))
                self.final_result = result
                return result

            reasons: list[Reason] = []

            # 1) 收尾 XML 解析器：截断/坏尾在这里暴露
            try:
                self._parser.Parse(b"", True)
            except PageError as exc:
                reasons.append(Reason(exc.code, exc.message, exc.details))
            except expat.ExpatError as exc:
                code, message = self._describe_expat_error(exc, final=True)
                reasons.append(Reason(code, message, {
                    "line": exc.lineno,
                    "column": exc.offset,
                    "expat_code": exc.code,
                }))
            if not self.root_closed and not reasons:
                reasons.append(Reason(XML_TRUNCATED, "XML 根元素未正常闭合，文档被截断"))

            # 2) 结构 / 序号 / 一一对应校验（尽量收集全部原因）
            reasons.extend(self._validate_structure())

            if reasons:
                self._mark_failed(reasons)
                result = self._build_finish_result(confirmed=False, reasons=reasons)
                self.final_result = result
                return result

            ordered = sorted(self.refs, key=lambda e: e.index)
            paragraphs = [
                Paragraph(
                    index=e.index,
                    region_ref=e.region_ref,
                    text=self.region_text[e.region_ref],
                    utf8_bytes=self.region_bytes[e.region_ref],
                ).to_dict()
                for e in ordered
            ]
            result = {
                "session_id": self.id,
                "status": "confirmed",
                "readable": True,
                "preview_withdrawn": False,
                "paragraph_count": len(paragraphs),
                "paragraphs": paragraphs,
                "reasons": [],
                "next_index": self.cursor,
                "stats": self.stats_dict(),
                "storage": self.storage_dict(),
            }
            self.status = "confirmed"
            self.final_result = result
            return result

    def _validate_structure(self) -> list[Reason]:
        reasons: list[Reason] = []

        if self.group_count == 0:
            reasons.append(Reason(
                NO_ORDERED_GROUP,
                "未找到 ReadingOrder/OrderedGroup，无法确定朗读顺序（仅支持一个单层 OrderedGroup）",
            ))
        elif self.group_count > 1:
            reasons.append(Reason(
                MULTIPLE_ORDERED_GROUPS,
                f"发现 {self.group_count} 个 OrderedGroup，本服务仅支持一个单层 OrderedGroup",
                {"ordered_group_count": self.group_count},
            ))

        for child in self.bad_group_children:
            reasons.append(Reason(
                BAD_GROUP_CHILD,
                f"OrderedGroup 的直接子元素 <{child['tag']}> 不受支持，单层组只允许 RegionRefIndexed",
                child,
            ))

        for bad in self.bad_ref_entries:
            reasons.append(Reason(BAD_REF_ENTRY, f"非法 RegionRefIndexed：{bad}", bad))

        if not self.refs and not self.bad_ref_entries:
            reasons.append(Reason(EMPTY_ORDER, "OrderedGroup 中没有任何 RegionRefIndexed 引用"))

        # 序号唯一
        duplicates = {idx: count for idx, count in self.index_counts.items() if count > 1}
        if duplicates:
            reasons.append(Reason(
                DUPLICATE_INDEX,
                f"RegionRefIndexed 的 index 存在重号：{dict(sorted(duplicates.items()))}",
                {"duplicate_indices": duplicates},
            ))

        # 序号连续且从 0 开始（缺段）
        index_set = set(self.index_counts)
        if index_set:
            max_index = max(index_set)
            missing = [i for i in range(0, max_index + 1) if i not in index_set]
            if missing:
                reasons.append(Reason(
                    INDEX_GAP,
                    f"朗读序号缺段：index 集合为 {sorted(index_set)}，缺少 {missing}",
                    {"indices": sorted(index_set), "missing": missing},
                ))

        # TextRegion id 问题
        for rid in sorted(self.duplicate_region_ids):
            reasons.append(Reason(
                DUPLICATE_REGION_ID,
                f"TextRegion 的 id 重复：{rid!r}",
                {"region_id": rid},
            ))
        if self.region_without_id:
            reasons.append(Reason(
                MISSING_REGION_ID,
                f"有 {self.region_without_id} 个 TextRegion 缺少 id 属性",
                {"count": self.region_without_id},
            ))

        # 引用 <-> 正文区号 一一对应
        ref_counter = Counter(e.region_ref for e in self.refs if e.region_ref)
        for entry in self.refs:
            ref = entry.region_ref
            if not ref:
                continue
            if ref not in self.region_text:
                reasons.append(Reason(
                    MISSING_BODY_REGION,
                    f"index={entry.index} 的 RegionRefIndexed 引用区号 {ref!r}，"
                    "但 XML 中没有对应的 TextRegion/TextEquiv/Unicode",
                    {"index": entry.index, "region_ref": ref},
                ))
        for ref, count in ref_counter.items():
            if count > 1:
                reasons.append(Reason(
                    REGION_REF_MULTIPLE,
                    f"正文区号 {ref!r} 被 {count} 个 RegionRefIndexed 引用，"
                    "引用与正文区号不是一一对应",
                    {"region_ref": ref, "reference_count": count},
                ))
        for rid in sorted(self.region_text):
            if ref_counter.get(rid, 0) == 0:
                reasons.append(Reason(
                    UNREFERENCED_REGION,
                    f"TextRegion {rid!r} 存在正文但未被 OrderedGroup 引用，"
                    "引用与正文区号不是一一对应",
                    {"region_id": rid},
                ))

        # 每个 TextRegion 恰有一个 TextEquiv/Unicode
        for rid, meta in sorted(self.region_meta.items()):
            if meta["text_equiv_count"] != 1:
                reasons.append(Reason(
                    TEXTEQUIV_COUNT,
                    f"TextRegion {rid!r} 含 {meta['text_equiv_count']} 个 TextEquiv，"
                    "要求恰好一个 TextEquiv",
                    {"region_id": rid, **meta},
                ))
            if meta["unicode_count"] != 1:
                reasons.append(Reason(
                    UNICODE_COUNT,
                    f"TextRegion {rid!r} 含 {meta['unicode_count']} 个 Unicode，"
                    "要求每个 TextEquiv 下恰好一个 Unicode",
                    {"region_id": rid, **meta},
                ))

        return reasons

    # ------------------------------------------------------------------
    # 载荷 / 状态 / 清理
    # ------------------------------------------------------------------
    def _mark_failed(self, reasons: list[Reason]) -> None:
        if self.status != "failed":
            self.status = "failed"
        for reason in reasons:
            if not any(r.code == reason.code and r.message == reason.message for r in self.reasons):
                self.reasons.append(reason)

    def _describe_expat_error(self, exc: expat.ExpatError, final: bool) -> tuple[str, str]:
        code = exc.code  # 整数错误码，见 xml.parsers.expat.errors.codes
        text = expat.ErrorString(code)
        # 3=no element found, 5=unclosed token, 6=partial character
        truncated_codes = {3, 5, 6}
        if final and code in truncated_codes:
            return XML_TRUNCATED, f"XML 被截断或尾部不完整：{text}（line {exc.lineno}, column {exc.offset}）"
        if code == 7:  # mismatched tag
            return XML_MALFORMED, f"XML 标签不匹配（可能坏尾）：{text}（line {exc.lineno}, column {exc.offset}）"
        return XML_MALFORMED, f"XML 解析失败：{text}（line {exc.lineno}, column {exc.offset}）"

    def _chunk_payload(self, newly: list[Paragraph], seq: Optional[int]) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "status": self.status,
            "seq": seq,
            "chunk_count": self.chunk_count,
            "bytes_received": self.spool.bytes_written,
            # 本次回包新齐备的连续段（朗读顺序），客户端可直接追加到预览
            "new_paragraphs": [p.to_dict() for p in newly],
            "new_indices": [p.index for p in newly],
            "next_index": self.cursor,
            "delivered_count": len(self.delivered),
            "pending_indices": sorted(self.pending.keys()),
            "pending_utf8_bytes": self.pending_bytes,
            "pending_peak_utf8_bytes": self.pending_peak_bytes,
            "limits": {
                "segment_max_utf8_bytes": self.segment_limit,
                "pending_max_utf8_bytes": self.pending_limit,
            },
            "preview_withdrawn": False,
            "storage": self.storage_dict(),
        }

    def _build_finish_result(self, confirmed: bool, reasons: list[Reason]) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "status": "failed",
            "readable": False,
            "preview_withdrawn": True,
            "paragraph_count": len(self.delivered),
            # 已发出的临时段仅作计数；整页预览按约定撤回，不在结束包中回传
            "delivered_indices": [p.index for p in self.delivered],
            "reasons": [r.to_dict() for r in reasons],
            "next_index": self.cursor,
            "stats": self.stats_dict(),
            "storage": self.storage_dict(),
        }

    def status_payload(self) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "status": self.status,
            "readable": self.status == "confirmed",
            "preview_withdrawn": self.status == "failed",
            "chunk_count": self.chunk_count,
            "next_index": self.cursor,
            "delivered_count": len(self.delivered),
            "delivered_indices": [p.index for p in self.delivered],
            "pending_indices": sorted(self.pending.keys()),
            "pending_utf8_bytes": self.pending_bytes,
            "pending_peak_utf8_bytes": self.pending_peak_bytes,
            "reasons": [r.to_dict() for r in self.reasons],
            "stats": self.stats_dict(),
            "storage": self.storage_dict(),
        }

    def preview_payload(self) -> dict[str, Any]:
        """接收中/已确认时返回服务端保留的已投递连续预览；失败时由路由返回 410。"""
        return {
            "session_id": self.id,
            "status": self.status,
            "preview_withdrawn": self.status == "failed",
            "next_index": self.cursor,
            "paragraphs": [p.to_dict() for p in self.delivered],
            "reasons": [r.to_dict() for r in self.reasons],
            "storage": self.storage_dict(),
        }

    def stats_dict(self) -> dict[str, Any]:
        return {
            "chunks": self.chunk_count,
            "xml_bytes": self.spool.bytes_written,
            "temp_spool_peak_bytes": self.spool.bytes_written,  # 单文件只增不减
            "pending_peak_utf8_bytes": self.pending_peak_bytes,
            "delivered_paragraphs": len(self.delivered),
        }

    def storage_dict(self) -> dict[str, Any]:
        snap = self.tracker.snapshot()
        return {
            "spool_bytes": self.spool.bytes_written,
            "spool_peak_bytes": self.spool.bytes_written,
            "temp_active_bytes": snap.active_bytes,
            "temp_global_peak_bytes": snap.peak_bytes,
            "temp_active_files": snap.active_files,
        }

    def close(self) -> None:
        with self.lock:
            size = self.spool.bytes_written
            self.spool.close()
            self.tracker.file_closed(size)
