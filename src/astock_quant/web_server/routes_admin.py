from __future__ import annotations

from fastapi import APIRouter

from astock_quant.web_server.routes_admin_config import router as config_router
from astock_quant.web_server.routes_admin_ledger import router as ledger_router
from astock_quant.web_server.routes_admin_ops import router as ops_router
from astock_quant.web_server.routes_admin_research import router as research_router

router = APIRouter(prefix="/api/admin", tags=["admin"])
router.include_router(config_router)
router.include_router(ops_router)
router.include_router(ledger_router)
router.include_router(research_router)
