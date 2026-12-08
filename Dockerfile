FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PAGE_SPOOL_DIR=/data/spool \
    PAGE_SEGMENT_LIMIT_BYTES=4096 \
    PAGE_PENDING_LIMIT_BYTES=16384 \
    PAGE_PORT=8000

WORKDIR /app

# 先装依赖以利用层缓存
COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

# 应用代码（样本与脚本通过仓库挂载/在宿主机运行，不打入镜像）
COPY app ./app

RUN mkdir -p /data/spool

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2); sys.exit(0 if r.status == 200 else 1)"

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PAGE_PORT}"]
