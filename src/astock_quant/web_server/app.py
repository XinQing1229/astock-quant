from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from astock_quant.config import PROJECT_ROOT, AppConfig, load_infra_config
from astock_quant.jobs.queue import JobQueue
from astock_quant.storage.db import QuantDB
from astock_quant.web_server.routes_admin import router as admin_router
from astock_quant.web_server.routes_front import router as front_router

_MAINTENANCE_BYPASS_PATHS = {"/api/admin/health"}
logger = logging.getLogger(__name__)


def create_app(
    *,
    db_path: Path | str | None = None,
    ops_db_path: Path | str | None = None,
    infra_config: AppConfig | None = None,
    frontend_dist_dir: Path | str | None = None,
) -> FastAPI:
    """Create the AStock Quant FastAPI application with maintenance middleware and SPA hosting."""
    cfg = infra_config or load_infra_config()
    env_db = os.environ.get("ASTOCK_WEB_DB_PATH")
    env_ops = os.environ.get("ASTOCK_WEB_OPS_DB_PATH")
    eff_db_path = Path(db_path or env_db) if (db_path or env_db) else cfg.resolve_db_path()
    eff_ops_path = Path(ops_db_path or env_ops) if (ops_db_path or env_ops) else (eff_db_path.parent / "ops.db")
    eff_dist = (
        Path(frontend_dist_dir)
        if frontend_dist_dir is not None
        else (PROJECT_ROOT / "frontend" / "dist")
    )

    @asynccontextmanager
    async def _lifespan(application: FastAPI):
        try:
            yield
        finally:
            db_inst = getattr(application.state, "db", None)
            if db_inst is not None and hasattr(db_inst, "close"):
                db_inst.close()
            jq_inst = getattr(application.state, "job_queue", None)
            if jq_inst is not None and hasattr(jq_inst, "close"):
                jq_inst.close()

    app = FastAPI(
        title="AStock Quant Local API",
        version="1.0.0",
        description="AStock Quant 本地前后台双端 REST + SSE API（仅限 127.0.0.1 本机访问）",
        lifespan=_lifespan,
    )
    app.state.infra_config = cfg
    app.state.db_path = eff_db_path
    app.state.ops_db_path = eff_ops_path
    app.state.frontend_dist_dir = eff_dist
    app.state.db = QuantDB(
        eff_db_path,
        busy_timeout_ms=cfg.database.busy_timeout_ms,
        synchronous=cfg.database.synchronous,
        pool_read_conns=True,
    )
    app.state.job_queue = JobQueue(
        eff_ops_path,
        busy_timeout_ms=cfg.database.busy_timeout_ms,
        pool_read_conns=True,
    )

    # Strict local-only CORS for Vite dev server
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-Truncated", "X-Error-Code"],
    )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        req_id = (request.headers.get("X-Request-ID") or "").strip() or f"req-{uuid.uuid4().hex[:12]}"
        request.state.request_id = req_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = req_id
        return response

    @app.middleware("http")
    async def maintenance_mode_guard(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and path not in _MAINTENANCE_BYPASS_PATHS:
            maint = await run_in_threadpool(request.app.state.job_queue.get_maintenance_state)
            if maint.get("in_maintenance"):
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": "系统正在执行排他数据库维护，请稍后重试。",
                        "maintenance": maint,
                    },
                )
        return await call_next(request)

    app.include_router(front_router)
    app.include_router(admin_router)

    assets_dir = eff_dist / "assets"
    app.mount(
        "/assets",
        StaticFiles(directory=str(assets_dir), check_dir=False),
        name="frontend-assets",
    )

    @app.get("/", include_in_schema=False)
    def root_redirect():
        return RedirectResponse(url="/front", status_code=307)

    @app.get("/front/{full_path:path}", include_in_schema=False)
    @app.get("/front", include_in_schema=False)
    @app.get("/admin/{full_path:path}", include_in_schema=False)
    @app.get("/admin", include_in_schema=False)
    def serve_spa(full_path: str = ""):
        _ = full_path
        index_file = app.state.frontend_dist_dir / "index.html"
        if index_file.exists():
            return FileResponse(
                str(index_file),
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )
        return HTMLResponse(
            status_code=200,
            content=(
                "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>"
                "<title>AStock Quant 前端未构建</title></head>"
                "<body style='font-family:system-ui;padding:32px;max-width:680px;margin:auto'>"
                "<h2>AStock Quant 前端静态产物尚未构建</h2>"
                "<p>后端 API 已正常就绪，请先执行 <code>cd frontend &amp;&amp; npm install &amp;&amp; npm run build</code> "
                "或运行 Vite 开发服务 <code>npm run dev</code>。</p>"
                "<p><a href='/docs'>查看 OpenAPI 文档 (/docs)</a> · "
                "<a href='/api/admin/health'>查看系统健康 (/api/admin/health)</a></p>"
                "</body></html>"
            ),
        )

    return app
