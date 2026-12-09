"""FastAPI backend server, REST/SSE routes, and dual-subprocess supervisor for AStock Quant."""

from astock_quant.web_server.app import create_app

__all__ = ["create_app"]
