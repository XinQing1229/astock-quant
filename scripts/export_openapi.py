#!/usr/bin/env python3
"""Export FastAPI OpenAPI JSON schema for frontend TypeScript contract generation."""

from __future__ import annotations

import sys
from pathlib import Path

from astock_quant.web_server.schemas import export_openapi_schema


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else repo_root / "frontend" / "openapi.json"
    target = export_openapi_schema(output)
    print(f"Exported OpenAPI schema to {target}")


if __name__ == "__main__":
    main()
