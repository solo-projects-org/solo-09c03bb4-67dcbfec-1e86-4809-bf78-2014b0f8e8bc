"""分片 XML 的临时文件池与占用峰值统计。

每个上传会话把按序到达的字节追加到一个独立的临时文件中；
``TempUsageTracker`` 同时记录当前占用与进程级峰值（字节），
用于 API 回包 /metrics 中“另报临时文件占用峰值”的要求。
"""

from __future__ import annotations

import os
import tempfile
import threading
from dataclasses import dataclass


class SpoolFile:
    """单会话的追加式临时文件。"""

    def __init__(self, directory: str, prefix: str = "pagexml-") -> None:
        os.makedirs(directory, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix=prefix, suffix=".xml", dir=directory)
        # fdopen 接管文件描述符；close 时会一并关闭 fd
        self._fh = os.fdopen(fd, "wb")
        self.path = path
        self.bytes_written = 0

    def write(self, data: bytes) -> None:
        if data:
            self._fh.write(data)
            # 每个分片后刷新到 OS，使临时文件的磁盘占用（ls/du/容器卷）
            # 与统计的 bytes_written 保持一致，也便于异常排查
            self._fh.flush()
            self.bytes_written += len(data)

    def flush(self) -> None:
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self, unlink: bool = True) -> None:
        try:
            self._fh.close()
        finally:
            if unlink:
                try:
                    os.unlink(self.path)
                except FileNotFoundError:
                    pass


@dataclass
class TempSnapshot:
    active_bytes: int
    peak_bytes: int
    active_files: int
    total_files: int

    def to_dict(self) -> dict:
        return {
            "active_bytes": self.active_bytes,
            "peak_bytes": self.peak_bytes,
            "active_files": self.active_files,
            "total_files": self.total_files,
        }


class TempUsageTracker:
    """线程安全的临时文件占用/峰值统计。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_bytes = 0
        self._peak_bytes = 0
        self._active_files = 0
        self._total_files = 0

    def file_opened(self) -> None:
        with self._lock:
            self._active_files += 1
            self._total_files += 1

    def note_write(self, nbytes: int) -> None:
        if nbytes <= 0:
            return
        with self._lock:
            self._active_bytes += nbytes
            if self._active_bytes > self._peak_bytes:
                self._peak_bytes = self._active_bytes

    def file_closed(self, nbytes: int) -> None:
        with self._lock:
            self._active_bytes -= nbytes
            self._active_files = max(0, self._active_files - 1)
            if self._active_bytes < 0:  # 防御
                self._active_bytes = 0

    def snapshot(self) -> TempSnapshot:
        with self._lock:
            return TempSnapshot(
                active_bytes=self._active_bytes,
                peak_bytes=self._peak_bytes,
                active_files=self._active_files,
                total_files=self._total_files,
            )
