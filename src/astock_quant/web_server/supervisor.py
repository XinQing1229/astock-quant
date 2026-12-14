from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astock_quant.config import load_infra_config
from astock_quant.jobs.handlers import execute_job
from astock_quant.jobs.queue import JobQueue
from astock_quant.jobs.registry import JobType, resolve_job_spec
from astock_quant.models import AsyncJobRecord, JobLockClass
from astock_quant.storage.maintenance import (
    acquire_maintenance_lock,
    pid_is_alive,
    validate_backup_file,
)

logger = logging.getLogger(__name__)

_LOCAL_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
_MAX_WORKER_RESTARTS = 5
_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0, 8.0)


class SupervisorLockError(RuntimeError):
    """Raised when another astock ui supervisor instance already holds data/.supervisor.lock."""


class ProcessSupervisor:
    """Single-command dual-subprocess supervisor managing Uvicorn API + async Worker."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8000,
        db_path: Path | str | None = None,
        ops_db_path: Path | str | None = None,
        allow_non_local: bool = False,
        shutdown_timeout_sec: float = 10.0,
    ) -> None:
        if not allow_non_local and host not in _LOCAL_ALLOWED_HOSTS:
            raise ValueError(
                f"安全限制：仅允许监听本机回环地址 ({', '.join(sorted(_LOCAL_ALLOWED_HOSTS))})，拒绝绑定 {host!r}"
            )
        self.infra_config = load_infra_config()
        self.host = host
        self.port = int(port)
        self.db_path = Path(db_path) if db_path is not None else self.infra_config.resolve_db_path()
        self.ops_db_path = (
            Path(ops_db_path) if ops_db_path is not None else (self.db_path.parent / "ops.db")
        )
        self.lock_path = self.db_path.parent / ".supervisor.lock"
        self.shutdown_timeout_sec = float(shutdown_timeout_sec)

        self._lock_fh: Any = None
        self._api_proc: subprocess.Popen[Any] | None = None
        self._worker_proc: subprocess.Popen[Any] | None = None
        self._stop_requested = False
        self._worker_restarts = 0
        self._last_wall = time.time()
        self._last_mono = time.monotonic()

    def acquire_singleton_lock(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            fh.seek(0)
            info = fh.read().strip()
            fh.close()
            raise SupervisorLockError(
                f"已有 astock ui 实例正在运行（锁文件 {self.lock_path}，内容={info or 'unknown'}）。"
            ) from exc
        fh.seek(0)
        fh.truncate()
        fh.write(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "host": self.host,
                    "port": self.port,
                    "started_at": time.time(),
                }
            )
        )
        fh.flush()
        os.fsync(fh.fileno())
        self._lock_fh = fh

    def release_singleton_lock(self) -> None:
        if self._lock_fh is not None:
            try:
                self._lock_fh.seek(0)
                self._lock_fh.truncate()
                self._lock_fh.flush()
            except OSError:
                pass
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._lock_fh.close()
            except OSError:
                pass
            self._lock_fh = None

    def _build_child_env(self) -> dict[str, str]:
        env = os.environ.copy()
        src_dir = str(Path(__file__).resolve().parents[2])
        existing_pypath = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
        if src_dir not in existing_pypath:
            env["PYTHONPATH"] = os.pathsep.join([src_dir, *existing_pypath])
        env["ASTOCK_WEB_DB_PATH"] = str(self.db_path)
        env["ASTOCK_WEB_OPS_DB_PATH"] = str(self.ops_db_path)
        return env

    def _spawn_api(self) -> subprocess.Popen[Any]:
        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "astock_quant.web_server.app:create_app",
            "--factory",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--log-level",
            "info",
        ]
        logger.info("Spawning FastAPI Uvicorn server on http://%s:%d", self.host, self.port)
        return subprocess.Popen(cmd, env=self._build_child_env(), start_new_session=True)

    def _spawn_worker(self) -> subprocess.Popen[Any]:
        cmd = [
            sys.executable,
            "-m",
            "astock_quant.jobs.worker",
            "--db",
            str(self.db_path),
            "--ops-db",
            str(self.ops_db_path),
            "--poll-interval",
            "0.2",
            "--managed-by-supervisor",
        ]
        logger.info("Spawning async JobWorker (db=%s, ops_db=%s)", self.db_path, self.ops_db_path)
        return subprocess.Popen(cmd, env=self._build_child_env(), start_new_session=True)

    @staticmethod
    def _terminate_proc_group(proc: subprocess.Popen[Any] | None, timeout_sec: float = 10.0) -> None:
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
            time.sleep(0.1)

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

    def _check_clock_jump(
        self,
        queue: JobQueue | None = None,
        *,
        now_dt: datetime | None = None,
    ) -> bool:
        """Detect macOS sleep/wake wall-clock jumps (> 60s drift vs monotonic clock)."""
        now_wall = time.time()
        now_mono = time.monotonic()
        drift = abs((now_wall - self._last_wall) - (now_mono - self._last_mono))
        self._last_wall = now_wall
        self._last_mono = now_mono
        if drift > 60.0:
            refreshed = 0
            expired: list[str] = []
            if queue is not None:
                refreshed = queue.refresh_active_heartbeats(now_dt=now_dt)
                expired = queue.expire_stale_preclose_jobs(now_dt=now_dt)
            logger.warning(
                "Detected system sleep/wake clock jump (drift=%.1fs); refreshed_heartbeats=%d expired_preclose_jobs=%s",
                drift,
                refreshed,
                expired,
            )
            return True
        return False

    def orchestrate_pending_maintenance(self, queue: JobQueue) -> AsyncJobRecord | None:
        """Execute at most one MAINTENANCE_EXCLUSIVE job out-of-process with 503 guard & process restarts."""
        job = queue.claim_next_job(
            worker_pid=os.getpid(),
            lock_classes=[JobLockClass.MAINTENANCE_EXCLUSIVE],
        )
        if job is None:
            return None

        spec = resolve_job_spec(job.job_type)
        if spec is not None and spec.canonical_type == JobType.DATA_RESTORE:
            backup_path = str((job.payload or {}).get("backup_path") or "").strip()
            if not backup_path:
                queue.fail_job(job.job_id, f"{job.job_type} 作业缺少 backup_path 参数")
                return queue.get_job(job.job_id) or job
            try:
                validate_backup_file(backup_path, require_schema_compatible=True)
            except (FileNotFoundError, ValueError, OSError) as exc:
                queue.fail_job(job.job_id, str(exc))
                return queue.get_job(job.job_id) or job

        queue.set_maintenance_mode(True, reason=f"supervisor:{job.job_type}:{job.job_id}")
        try:
            if self._worker_proc is not None:
                self._terminate_proc_group(self._worker_proc, timeout_sec=self.shutdown_timeout_sec)
                self._worker_proc = None

            def _progress(pct: int, stage: str) -> None:
                queue.update_progress(job.job_id, pct, stage)

            with acquire_maintenance_lock(self.db_path, exclusive=True):
                result = execute_job(
                    job,
                    db_path=self.db_path,
                    ops_db_path=self.ops_db_path,
                    infra_config=self.infra_config,
                    progress_cb=_progress,
                )
            queue.complete_job(job.job_id, result_ref=result)
        except Exception as exc:
            logger.exception("Supervisor maintenance job %s (%s) failed: %s", job.job_id, job.job_type, exc)
            queue.fail_job(job.job_id, str(exc))
        finally:
            try:
                if not self._stop_requested:
                    if self._api_proc is not None:
                        self._terminate_proc_group(self._api_proc, timeout_sec=self.shutdown_timeout_sec)
                        self._api_proc = self._spawn_api()
                    self._worker_proc = self._spawn_worker()
                    self._worker_restarts = 0
            finally:
                queue.set_maintenance_mode(False, reason="")

        return queue.get_job(job.job_id) or job

    def stop(self) -> None:
        self._stop_requested = True
        self._terminate_proc_group(self._worker_proc, timeout_sec=self.shutdown_timeout_sec)
        self._terminate_proc_group(self._api_proc, timeout_sec=self.shutdown_timeout_sec)
        self._worker_proc = None
        self._api_proc = None

    def run(self) -> int:
        self.acquire_singleton_lock()
        from astock_quant.storage.db import QuantDB
        from astock_quant.storage.migrations import bootstrap_initial_release

        db = QuantDB(
            self.db_path,
            busy_timeout_ms=self.infra_config.database.busy_timeout_ms,
            synchronous=self.infra_config.database.synchronous,
        )
        boot_rel = bootstrap_initial_release(db)
        logger.info(
            "Active release ready: %s (#%d, universe=%d)",
            boot_rel.version_tag,
            boot_rel.release_id,
            len(boot_rel.resolved_universe_json),
        )
        queue = JobQueue(self.ops_db_path, busy_timeout_ms=self.infra_config.database.busy_timeout_ms)
        queue.reclaim_stale_jobs(timeout_sec=60.0)

        def _handle_signal(signum: int, _frame: Any) -> None:
            logger.info("Supervisor received signal %d, initiating graceful shutdown...", signum)
            self._stop_requested = True

        prev_int = signal.signal(signal.SIGINT, _handle_signal)
        prev_term = signal.signal(signal.SIGTERM, _handle_signal)

        try:
            self._api_proc = self._spawn_api()
            self._worker_proc = self._spawn_worker()

            while not self._stop_requested:
                self._check_clock_jump(queue)
                self.orchestrate_pending_maintenance(queue)

                if self._api_proc is not None and self._api_proc.poll() is not None:
                    rc = self._api_proc.returncode
                    logger.error("API server exited unexpectedly with code %s", rc)
                    break

                if self._worker_proc is not None and self._worker_proc.poll() is not None:
                    rc = self._worker_proc.returncode
                    queue.reclaim_stale_jobs(timeout_sec=60.0)
                    if self._stop_requested:
                        break
                    if self._worker_restarts >= _MAX_WORKER_RESTARTS:
                        logger.error(
                            "Worker exited with code %s and reached max restarts (%d).",
                            rc,
                            _MAX_WORKER_RESTARTS,
                        )
                        break
                    delay = _BACKOFF_SECONDS[min(self._worker_restarts, len(_BACKOFF_SECONDS) - 1)]
                    self._worker_restarts += 1
                    logger.warning(
                        "Worker exited with code %s; restarting in %.1fs (attempt %d/%d)...",
                        rc,
                        delay,
                        self._worker_restarts,
                        _MAX_WORKER_RESTARTS,
                    )
                    sleep_end = time.monotonic() + delay
                    while time.monotonic() < sleep_end and not self._stop_requested:
                        time.sleep(0.1)
                    if not self._stop_requested:
                        self._worker_proc = self._spawn_worker()

                time.sleep(0.5)
            return 0
        finally:
            self.stop()
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
            self.release_singleton_lock()


def run_supervisor(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Path | str | None = None,
    ops_db_path: Path | str | None = None,
) -> int:
    sup = ProcessSupervisor(host=host, port=port, db_path=db_path, ops_db_path=ops_db_path)
    return sup.run()


def is_supervisor_running(db_path: Path | str) -> bool:
    lock_path = Path(db_path).parent / ".supervisor.lock"
    if not lock_path.exists():
        return False
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        return pid_is_alive(int(data.get("pid", 0)))
    except Exception:
        return False
