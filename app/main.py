"""FastAPI 入口：分片接收单页 UTF-8 PAGE XML 并按朗读顺序回传齐备段落。

路由总览
--------
* ``POST /api/pages``                创建上传会话（返回 session_id）
* ``POST /api/pages/{sid}/chunks``   上传一个按序字节分片（raw body，可选 ?seq=）
* ``POST /api/pages/{sid}/finish``   客户端声明结束，返回可朗读结论或撤回原因
* ``GET  /api/pages/{sid}``          查询会话状态 / 原因 / 临时文件峰值
* ``GET  /api/pages/{sid}/preview``  已投递连续预览（失败后 410 且内容撤回）
* ``DELETE /api/pages/{sid}``       关闭并删除临时文件
* ``GET  /api/metrics``              进程级临时文件占用峰值等指标
* ``GET  /health``                   健康检查
"""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import config
from .engine import PageError, PageSession, SESSION_NOT_FOUND
from .spool import SpoolFile, TempUsageTracker

_sessions: dict[str, PageSession] = {}
_sessions_guard = threading.Lock()
_tracker = TempUsageTracker()


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    # 进程退出时清理所有临时分片文件
    with _sessions_guard:
        for session in list(_sessions.values()):
            try:
                session.close()
            except Exception:  # noqa: BLE001 - 退出清理尽力而为
                pass
        _sessions.clear()


app = FastAPI(
    title="PAGE XML 分片朗读校对服务",
    version="1.0.0",
    description=(
        "分片接收单页 UTF-8 PAGE XML；按 RegionRefIndexed 的 index 升序回传"
        "新齐备的连续段落；结束时校验完整性、序号唯一与引用/正文一一对应。"
    ),
    lifespan=lifespan,
)

# 方便浏览器校对页 / 本地前端直接调用
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _limits() -> dict[str, int]:
    return {
        "segment_max_utf8_bytes": config.SEGMENT_LIMIT_BYTES,
        "pending_max_utf8_bytes": config.PENDING_LIMIT_BYTES,
    }


def _get_session(sid: str) -> PageSession:
    with _sessions_guard:
        session = _sessions.get(sid)
    if session is None:
        raise PageError(
            SESSION_NOT_FOUND,
            f"会话 {sid} 不存在或已被清理，请先 POST /api/pages 创建",
            http_status=404,
        )
    return session


def _error_response(session: Optional[PageSession], exc: PageError) -> JSONResponse:
    body: dict = {
        "error": {"code": exc.code, "message": exc.message, "details": exc.details},
        "preview_withdrawn": False,
    }
    if session is not None:
        body["session_id"] = session.id
        body["status"] = session.status
        body["preview_withdrawn"] = session.status == "failed"
        body["reasons"] = [r.to_dict() for r in session.reasons]
        body["storage"] = session.storage_dict()
    return JSONResponse(status_code=exc.http_status, content=body)


@app.exception_handler(PageError)
async def page_error_handler(_request: Request, exc: PageError) -> JSONResponse:
    """路由未自行捕获的 PageError（如未知会话 404）统一为结构化错误体。"""
    return _error_response(None, exc)


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "page-ocr-reader",
        "version": app.version,
        "limits": _limits(),
        "temp_spool": _tracker.snapshot().to_dict(),
    }


@app.get("/api/metrics")
def metrics() -> dict:
    with _sessions_guard:
        active_sessions = len(_sessions)
    return {
        "temp_spool": _tracker.snapshot().to_dict(),
        "sessions": {"active": active_sessions},
        "limits": _limits(),
    }


@app.post("/api/pages", status_code=201)
def create_page() -> JSONResponse:
    spool = SpoolFile(config.SPOOL_DIR)
    _tracker.file_opened()
    session = PageSession(
        spool=spool,
        tracker=_tracker,
        segment_limit=config.SEGMENT_LIMIT_BYTES,
        pending_limit=config.PENDING_LIMIT_BYTES,
    )
    with _sessions_guard:
        _sessions[session.id] = session
    return JSONResponse(
        status_code=201,
        content={
            "session_id": session.id,
            "status": session.status,
            "chunk_endpoint": f"/api/pages/{session.id}/chunks",
            "finish_endpoint": f"/api/pages/{session.id}/finish",
            "preview_endpoint": f"/api/pages/{session.id}/preview",
            "upload": {
                "content_type": "application/octet-stream",
                "note": "请求体为 XML 字节的按序分片；可选 query 参数 seq 从 0 递增",
            },
            "limits": _limits(),
            "storage": session.storage_dict(),
        },
    )


@app.post("/api/pages/{sid}/chunks")
async def upload_chunk(sid: str, request: Request, seq: Optional[int] = None) -> JSONResponse:
    session = _get_session(sid)
    data = await request.body()
    try:
        payload = session.feed(data, seq=seq)
    except PageError as exc:
        return _error_response(session, exc)
    return JSONResponse(status_code=200, content=payload)


@app.post("/api/pages/{sid}/finish")
def finish_page(sid: str) -> JSONResponse:
    session = _get_session(sid)
    try:
        result = session.finish()
    except PageError as exc:
        return _error_response(session, exc)
    # 校验不通过是业务结论：HTTP 422 + 结构化原因 + preview_withdrawn=true
    return JSONResponse(status_code=200 if result["readable"] else 422, content=result)


@app.get("/api/pages/{sid}")
def get_page(sid: str) -> JSONResponse:
    session = _get_session(sid)
    return JSONResponse(status_code=200, content=session.status_payload())


@app.get("/api/pages/{sid}/preview")
def get_preview(sid: str) -> JSONResponse:
    session = _get_session(sid)
    with session.lock:
        if session.status == "failed":
            # 失败即撤回整页预览：不再返回任何已投递正文
            return JSONResponse(
                status_code=410,
                content={
                    "session_id": sid,
                    "status": "withdrawn",
                    "preview_withdrawn": True,
                    "message": "结束校验未通过，整页预览已撤回，请按 reasons 修正后重新上传",
                    "reasons": [r.to_dict() for r in session.reasons],
                    "storage": session.storage_dict(),
                },
            )
        return JSONResponse(status_code=200, content=session.preview_payload())


@app.delete("/api/pages/{sid}")
def delete_page(sid: str) -> JSONResponse:
    with _sessions_guard:
        session = _sessions.pop(sid, None)
    if session is None:
        raise PageError(SESSION_NOT_FOUND, f"会话 {sid} 不存在", http_status=404)
    session.close()
    return JSONResponse(status_code=200, content={"session_id": sid, "deleted": True})


@app.get("/")
def root() -> dict:
    return {
        "service": "page-ocr-reader",
        "docs": "/docs",
        "health": "/health",
        "metrics": "/api/metrics",
        "endpoints": [
            "POST /api/pages",
            "POST /api/pages/{sid}/chunks?seq=N",
            "POST /api/pages/{sid}/finish",
            "GET  /api/pages/{sid}",
            "GET  /api/pages/{sid}/preview",
            "DELETE /api/pages/{sid}",
        ],
    }
