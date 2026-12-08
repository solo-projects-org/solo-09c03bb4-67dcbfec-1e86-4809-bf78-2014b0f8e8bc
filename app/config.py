"""运行配置：所有限额均可通过环境变量覆盖（Docker Compose 已显式声明）。"""

import os

# 分片 XML 原始字节的临时落盘目录（每个上传会话一个临时文件）
SPOOL_DIR = os.environ.get("PAGE_SPOOL_DIR", "/tmp/page-ocr-spool")

# 单个 TextRegion/Unicode 正文的 UTF-8 字节上限：4 KiB
SEGMENT_LIMIT_BYTES = int(os.environ.get("PAGE_SEGMENT_LIMIT_BYTES", str(4 * 1024)))

# 已解析但因序号缺口而暂存在内存中、尚未回传的待发正文总上限：16 KiB（UTF-8）
PENDING_LIMIT_BYTES = int(os.environ.get("PAGE_PENDING_LIMIT_BYTES", str(16 * 1024)))

# 服务监听
HOST = os.environ.get("PAGE_HOST", "0.0.0.0")
PORT = int(os.environ.get("PAGE_PORT", "8000"))
