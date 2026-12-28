"""FastAPI 应用工厂：生命周期、中间件、静态托管与全局异常处理。

四种运行模式共用同一个 ``app.main:app``；静态目录缺失时 ``/`` 返回降级提示页，
``/api/*``（含 ``/api/health``）仍完整可用，保证「不构建前端也能自测接口」。
"""

from __future__ import annotations

import importlib.util
import logging
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from app import __version__, access, config, db
from app.api import api_router
from app.schemas import BizError, ErrorCode, HealthOut, fail, ok

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.main")

DEGRADED_HTML: str = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Trace_Money · 前端未构建</title>
  <style>
    body { margin: 0; font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
           background: #f6f7f9; color: #1f2937; }
    main { max-width: 760px; margin: 10vh auto; padding: 32px; background: #fff;
           border-radius: 12px; box-shadow: 0 2px 18px rgba(0,0,0,.08); }
    h1 { font-size: 22px; margin: 0 0 8px; }
    p { line-height: 1.8; }
    code { background: #f1f5f9; padding: 2px 6px; border-radius: 4px; }
    a { color: #2563eb; }
    .tag { display: inline-block; background: #fff7ed; color: #c2410c;
           padding: 4px 10px; border-radius: 999px; font-size: 13px; }
  </style>
</head>
<body>
  <main>
    <span class="tag">模式 D · 仅后端 API</span>
    <h1>前端静态资源尚未构建，但后端服务运行正常</h1>
    <p>当前静态目录 <code>STATIC_DIR</code> 下没有 <code>index.html</code>，因此首页显示本提示页。
       <strong>所有 /api/* 接口（含健康检查、导入、设置、元数据）均完整可用。</strong></p>
    <p>构建前端后刷新即可看到完整 Web 界面：</p>
    <p><code>cd frontend &amp;&amp; npm install &amp;&amp; npm run build</code></p>
    <p>或者用开发模式：<code>cd frontend &amp;&amp; npm run dev</code>（Vite 已配置 /api 代理到 127.0.0.1:8000）。</p>
    <p>接口自检：<a href="/api/health">/api/health</a> · <a href="/api/meta/enums">/api/meta/enums</a> · <a href="/docs">/docs</a></p>
  </main>
</body>
</html>
"""


def _start_optional_services(app: FastAPI) -> dict[str, bool]:
    """按需启动可选后台能力（进程内邮件调度 / OCR 引擎探测）。

    OCR 只做依赖探测，**不加载模型**（A4：模型仅调用时加载、空闲卸载）。
    """
    status: dict[str, bool] = {"scheduler": False, "ocr": False}
    if importlib.util.find_spec("app.channels") is None:
        app.state.optional_services = status
        return status
    try:
        from app import channels

        status["scheduler"] = bool(channels.start_scheduler())
        status["ocr"] = bool(channels.prepare_engine())
    except Exception as exc:  # 可选能力失败不影响主服务
        LOGGER.warning("启动可选后台能力失败（已跳过）：%s", exc)
    app.state.optional_services = status
    return status


def _stop_optional_services(app: FastAPI) -> None:
    """关闭定时调度并释放全部 OCR 引擎缓存。"""
    if importlib.util.find_spec("app.channels") is None:
        return
    try:
        from app import channels

        channels.stop_scheduler()
        channels.release_engine()
    except Exception as exc:
        LOGGER.warning("关闭可选后台能力失败：%s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：日志 -> 建库迁移 -> 口令播种/校验器换装 -> 可选后台服务 -> 关闭。

    口令播种必须在 ``db.init_database()`` 之后：全新空库此时才有 ``settings`` 表。
    Starlette 在 lifespan startup 完成后才开始接受连接，因此播种前短暂的 env
    明文校验器（``StaticTokenVerifier``）不会暴露给任何真实请求。
    """
    config.install_logging()
    db.init_database()
    LOGGER.info("数据库就绪：%s（schema v%s）", config.db_path(), db.SCHEMA_VERSION)
    # 一次性修复历史数据：旧版本把中行「本人账户互转」的正数转入记成了收入
    try:
        from app.self_transfer import repair_legacy_self_transfers

        repair_legacy_self_transfers()
    except Exception as exc:  # 修复失败绝不影响主服务启动
        LOGGER.warning("历史本人账户互转修复失败（已跳过）：%s", exc)

    store: access.AccessCredentialStore | None = getattr(app.state, "access_store", None)
    guard: config.AccessGuard | None = getattr(app.state, "access_guard", None)
    if store is not None:
        store.bootstrap()
        if guard is not None:
            guard.replace_verifier(store.verifier())
        app.state.access_required = guard.required if guard is not None else False

    _start_optional_services(app)
    try:
        yield
    finally:
        _stop_optional_services(app)


def _frontend_available() -> bool:
    """判断前端构建产物是否存在。"""
    return (config.static_dir() / "index.html").is_file()


def _optional_capabilities() -> tuple[bool, bool]:
    """返回 ``(ocr_available, mail_configured)``；可选模块缺失时安全降级。"""
    ocr_ready = config.ocr_engines_available() and config.ocr_enabled()
    mail_ready = False
    try:
        with closing(db.connect()) as connection:
            row = connection.execute(
                "SELECT host, username, secret_cipher FROM mail_config WHERE id = 1"
            ).fetchone()
            mail_ready = bool(row and row[0] and row[1] and row[2])
    except sqlite3.Error:
        mail_ready = False
    if importlib.util.find_spec("app.channels") is not None:
        try:
            from app import channels

            ocr_ready = bool(channels.ocr_available())
            mail_ready = bool(channels.mail_configured())
        except Exception as exc:
            LOGGER.warning("可选能力探测失败（沿用静态判定）：%s", exc)
    return ocr_ready, mail_ready


def create_app() -> FastAPI:
    """创建并配置 FastAPI 应用。"""
    application = FastAPI(
        title="Trace_Money",
        description="个人账单汇聚、去重与统计分析（本地优先 / 零云上传）",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    # 同一 guard 实例被 middleware 与 health() 闭包共同持有；原地替换校验器
    # 即可让 /api/health.access_required 与 app.state.access_required 自动同值。
    store = access.AccessCredentialStore()
    guard = config.AccessGuard(store.verifier())
    application.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    application.state.access_store = store
    application.state.access_guard = guard
    application.state.access_required = guard.required

    application.include_router(api_router)

    @application.get("/api/health", tags=["meta"], include_in_schema=True)
    def health() -> dict[str, Any]:
        """健康检查：不依赖前端构建产物，始终返回 200。"""
        ocr_ready, mail_ready = _optional_capabilities()
        payload = HealthOut(
            status="ok",
            version=__version__,
            storage_path=str(config.db_path()),
            ocr_available=ocr_ready,
            mail_configured=mail_ready,
            access_required=guard.required,
            schema_version=db.SCHEMA_VERSION,
            frontend_available=_frontend_available(),
            timezone=str(config.get_setting("timezone", config.DEFAULT_TIMEZONE)),
        )
        body = ok(payload)
        body["status"] = "ok"  # 兼容直接读取顶层 status 的健康检查脚本
        return body

    @application.exception_handler(BizError)
    async def biz_error_handler(request: Request, exc: BizError) -> JSONResponse:
        """业务异常 -> 统一响应。"""
        return JSONResponse(status_code=exc.http_status, content=fail(exc.code, exc.message))

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        """参数校验异常 -> 1001。"""
        detail = "; ".join(
            f"{'.'.join(str(part) for part in error.get('loc', ()))}: {error.get('msg', '')}"
            for error in exc.errors()
        )
        return JSONResponse(
            status_code=422,
            content=fail(int(ErrorCode.INVALID_PARAM), f"参数校验失败：{detail}"),
        )

    @application.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """HTTP 异常统一为 {code,data,message}（404 归 3001）。"""
        code = int(ErrorCode.RESOURCE_NOT_FOUND) if exc.status_code == 404 else int(ErrorCode.INVALID_PARAM)
        return JSONResponse(status_code=exc.status_code, content=fail(code, str(exc.detail)))

    @application.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        """未预期异常 -> 9000，并记录脱敏后的堆栈。"""
        LOGGER.exception("未预期异常：%s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content=fail(int(ErrorCode.INTERNAL_ERROR), "服务内部错误，请查看服务端日志"),
        )

    assets_dir: Path = config.static_dir() / "assets"
    if assets_dir.is_dir():
        application.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    def serve_static(full_path: str) -> Any:
        """静态资源 / SPA fallback / 降级提示页。"""
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse(
                status_code=404,
                content=fail(int(ErrorCode.RESOURCE_NOT_FOUND), f"接口不存在：/{full_path}"),
            )
        root = config.static_dir().resolve()
        index = root / "index.html"
        if not index.is_file():
            return HTMLResponse(content=DEGRADED_HTML, status_code=200)
        if full_path:
            candidate = (root / full_path).resolve()
            if candidate.is_file() and (candidate == root or root in candidate.parents):
                return FileResponse(candidate)
        return FileResponse(index)

    @application.get("/", include_in_schema=False)
    def index_page() -> Any:
        """首页。"""
        return serve_static("")

    @application.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str) -> Any:
        """SPA 路由回退（非 /api 路径）。"""
        return serve_static(full_path)

    return application


app: FastAPI = create_app()
