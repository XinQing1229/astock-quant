"""Cross-platform subprocess group termination utilities."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Any


def terminate_process_group(
    proc: subprocess.Popen[Any] | None,
    timeout_sec: float = 5.0,
) -> None:
    """Terminate a child process group with SIGTERM, escalating to SIGKILL after `timeout_sec`."""
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass

    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)

    if proc.poll() is None:
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        else:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
