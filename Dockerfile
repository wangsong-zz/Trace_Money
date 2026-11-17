# syntax=docker/dockerfile:1
# ---- Stage 1: 构建前端静态资源 ----
FROM node:22-alpine AS web-build
WORKDIR /web
COPY frontend/ ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi && npm run build

# ---- Stage 2: Python 运行环境 ----
FROM python:3.12-slim AS runtime
# 构建期开关：ENABLE_OCR=1 时把可选 OCR 依赖固化进镜像（由 compose 的 build.args 传入）
# 默认 0 保持轻量镜像；截图 OCR 自动降级为手工录入，详见 README 第 9 章
ARG ENABLE_OCR=0
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/app/data \
    STATIC_DIR=/app/static \
    TZ=Asia/Shanghai
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && if [ "$ENABLE_OCR" = "1" ]; then \
         apt-get install -y --no-install-recommends \
           tesseract-ocr tesseract-ocr-chi-sim libgl1 libglib2.0-0; \
       fi \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt /app/requirements.txt
COPY backend/requirements-ocr.txt /app/requirements-ocr.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && if [ "$ENABLE_OCR" = "1" ]; then \
         pip install --no-cache-dir -r /app/requirements-ocr.txt; \
       else \
         echo "ENABLE_OCR=0: skip optional OCR extras (screenshots fall back to manual entry)"; \
       fi

COPY backend/app /app/app
COPY --from=web-build /web/dist /app/static

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data/uploads /app/data/exports /app/data/logs /app/data/models \
    && chown -R appuser:appuser /app/data /app

USER appuser
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
