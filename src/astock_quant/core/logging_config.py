from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from astock_quant.config import PROJECT_ROOT

DEFAULT_LOG_DIR = PROJECT_ROOT / "data" / "logs"
DEFAULT_LOG_FILE = DEFAULT_LOG_DIR / "astock.log"
_CONFIGURED_FLAG = "_astock_logging_configured"
_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def resolve_log_level(level: str | int | None = None, verbose: bool = False) -> int:
    """Resolve effective logging level from explicit arg, verbose flag, or ASTOCK_LOG_LEVEL."""
    if verbose:
        return logging.DEBUG
    if isinstance(level, int):
        return level
    raw = str(level or os.getenv("ASTOCK_LOG_LEVEL") or "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO)


def setup_logging(
    *,
    level: str | int | None = None,
    verbose: bool = False,
    log_file: Path | str | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
    force: bool = False,
) -> logging.Logger:
    """Initialize package-wide logging with stderr + RotatingFileHandler (R1-4)."""
    pkg_logger = logging.getLogger("astock_quant")
    eff_level = resolve_log_level(level=level, verbose=verbose)

    if getattr(pkg_logger, _CONFIGURED_FLAG, False) and not force:
        pkg_logger.setLevel(eff_level)
        for h in pkg_logger.handlers:
            h.setLevel(eff_level)
        return pkg_logger

    if force:
        for h in list(pkg_logger.handlers):
            pkg_logger.removeHandler(h)
            try:
                h.close()
            except (OSError, ValueError):
                pass

    pkg_logger.setLevel(eff_level)
    pkg_logger.propagate = False
    formatter = logging.Formatter(fmt=_LOG_FORMAT, datefmt=_DATE_FORMAT)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(eff_level)
    stream_handler.setFormatter(formatter)
    pkg_logger.addHandler(stream_handler)

    target_file = Path(log_file) if log_file is not None else DEFAULT_LOG_FILE
    try:
        target_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            filename=str(target_file),
            maxBytes=max(1024, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",
        )
        file_handler.setLevel(eff_level)
        file_handler.setFormatter(formatter)
        pkg_logger.addHandler(file_handler)
    except OSError as exc:
        pkg_logger.warning("Failed to attach log file handler at %s: %s", target_file, exc)

    setattr(pkg_logger, _CONFIGURED_FLAG, True)
    return pkg_logger
