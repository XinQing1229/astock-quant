from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from astock_quant.config import AppConfig, load_infra_config
from astock_quant.core.process_utils import terminate_process_group
from astock_quant.jobs.handlers import TradingWindowYield, execute_job
from astock_quant.jobs.queue import (
    JobQueue,
    is_in_trading_yield_window,
    next_post_window_iso,
)
from astock_quant.models import AsyncJobRecord, JobLockClass
from astock_quant.storage.maintenance import acquire_maintenance_lock

logger = logging.getLogger(__name__)


class JobWorker:
    """Dedicated background worker executing queued jobs from `ops.db`."""

    def __init__(
        self,
        ops_db_path: Path | str,
        *,
        db_path: Path | str | None = None,
        infra_config: AppConfig | None = None,
        stale_timeout_sec: float = 60.0,
        use_subprocess_for_cpu: bool = False,
        managed_by_supervisor: bool = False,
        cpu_job_timeout_sec: float = 1800.0,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.infra_config = infra_config or load_infra_config()
        self.db_path = Path(db_path) if db_path is not None else self.infra_config.resolve_db_path()
        self.queue = JobQueue(ops_db_path, busy_timeout_ms=self.infra_config.database.busy_timeout_ms)
        self.stale_timeout_sec = float(stale_timeout_sec)
        self.use_subprocess_for_cpu = bool(use_subprocess_for_cpu)
        self.managed_by_supervisor = bool(managed_by_supervisor)
        self.cpu_job_timeout_sec = float(cpu_job_timeout_sec)
        self.now_fn = now_fn
        self._active_procs: dict[str, subprocess.Popen[Any]] = {}

    def _resolve_cpu_timeout_sec(self, job: AsyncJobRecord) -> float:
        base = max(0.0, float(self.cpu_job_timeout_sec))
        raw = (job.payload or {}).get("job_timeout_sec")
        if raw is None:
            return base
        try:
            req = float(raw)
        except (TypeError, ValueError):
            return base
        if req <= 0.0:
            return base
        return min(base, req) if base > 0.0 else req

    def _run_cpu_in_subprocess(self, job: AsyncJobRecord) -> None:
        cmd = [
            sys.executable,
            "-m",
            "astock_quant.jobs.worker",
            "--run-job-id",
            job.job_id,
            "--ops-db",
            str(self.queue.ops_db_path),
            "--db",
            str(self.db_path),
        ]
        proc = subprocess.Popen(cmd, start_new_session=True)
        self._active_procs[job.job_id] = proc
        eff_timeout = self._resolve_cpu_timeout_sec(job)
        deadline = (time.monotonic() + eff_timeout) if eff_timeout > 0.0 else None
        terminated_already = False
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    if rc != 0:
                        cur_after = self.queue.get_job(job.job_id)
                        if cur_after is not None and cur_after.status.value == "running":
                            self.queue.fail_job(
                                job.job_id,
                                f"子进程异常退出 (exit_code={rc})",
                            )
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    self._terminate_process_group(proc)
                    terminated_already = True
                    cur_timeout = self.queue.get_job(job.job_id)
                    if cur_timeout is not None and cur_timeout.status.value == "running":
                        self.queue.fail_job(
                            job.job_id,
                            f"CPU 异步任务执行超时（>{eff_timeout:.1f}s），已强制终止",
                        )
                    break
                self.queue.heartbeat(job.job_id)
                cur = self.queue.get_job(job.job_id)
                if cur is not None and cur.status.value == "cancelled":
                    self._terminate_process_group(proc)
                    terminated_already = True
                    break
                time.sleep(0.5)
        finally:
            if not terminated_already and proc.poll() is None:
                self._terminate_process_group(proc)
            self._active_procs.pop(job.job_id, None)

    @staticmethod
    def _terminate_process_group(proc: subprocess.Popen[Any], timeout_sec: float = 5.0) -> None:
        terminate_process_group(proc, timeout_sec=timeout_sec)

    def execute_claimed_job(self, job: AsyncJobRecord) -> AsyncJobRecord:
        """Execute an already-claimed job with lock discipline and window-yield handling."""
        cur_dt = self.now_fn() if self.now_fn else None

        force_in_window = bool((job.payload or {}).get("force_in_window", False))
        if (
            job.lock_class == JobLockClass.DATA_WRITE
            and job.job_type != "preclose_refresh"
            and not force_in_window
            and is_in_trading_yield_window(cur_dt)
        ):
            nb = next_post_window_iso(cur_dt)
            self.queue.requeue_with_not_before(job.job_id, nb, stage="yielded_for_trading_window")
            return self.queue.get_job(job.job_id) or job

        def _progress(pct: int, stage: str) -> None:
            self.queue.update_progress(job.job_id, pct, stage)

        try:
            if job.lock_class == JobLockClass.MAINTENANCE_EXCLUSIVE:
                self.queue.set_maintenance_mode(True, reason=f"job:{job.job_type}:{job.job_id}")
                try:
                    with acquire_maintenance_lock(self.db_path, exclusive=True):
                        result = execute_job(
                            job,
                            db_path=self.db_path,
                            infra_config=self.infra_config,
                            progress_cb=_progress,
                            now_fn=self.now_fn,
                        )
                finally:
                    self.queue.set_maintenance_mode(False, reason="")
                self.queue.complete_job(job.job_id, result_ref=result)
            elif job.lock_class == JobLockClass.DATA_WRITE:
                with acquire_maintenance_lock(self.db_path, exclusive=False):
                    result = execute_job(
                        job,
                        db_path=self.db_path,
                        infra_config=self.infra_config,
                        progress_cb=_progress,
                        now_fn=self.now_fn,
                    )
                self.queue.complete_job(job.job_id, result_ref=result)
            else:
                result = execute_job(
                    job,
                    db_path=self.db_path,
                    infra_config=self.infra_config,
                    progress_cb=_progress,
                    now_fn=self.now_fn,
                )
                self.queue.complete_job(job.job_id, result_ref=result)
        except TradingWindowYield as yld:
            self.queue.requeue_with_not_before(
                job.job_id,
                yld.not_before_iso,
                stage="yielded_for_trading_window",
                payload_update={"remaining_codes": yld.remaining_codes} if yld.remaining_codes else None,
            )
        except Exception as exc:
            logger.exception("Async job %s (%s) failed: %s", job.job_id, job.job_type, exc)
            self.queue.fail_job(job.job_id, str(exc))

        return self.queue.get_job(job.job_id) or job

    def run_once(self) -> AsyncJobRecord | None:
        """Reclaim stale jobs, claim at most one queued job, and execute it."""
        cur_dt = self.now_fn() if self.now_fn else None
        self.queue.reclaim_stale_jobs(timeout_sec=self.stale_timeout_sec, now_dt=cur_dt)
        claim_classes = (
            [JobLockClass.CPU_READONLY, JobLockClass.DATA_WRITE]
            if self.managed_by_supervisor
            else None
        )
        job = self.queue.claim_next_job(
            worker_pid=os.getpid(),
            lock_classes=claim_classes,
            now_dt=cur_dt,
        )
        if job is None:
            return None
        if job.lock_class == JobLockClass.CPU_READONLY and self.use_subprocess_for_cpu:
            self._run_cpu_in_subprocess(job)
            return self.queue.get_job(job.job_id)
        return self.execute_claimed_job(job)

    def run_forever(self, poll_interval: float = 1.0) -> None:
        logger.info("JobWorker started (ops_db=%s, db=%s)", self.queue.ops_db_path, self.db_path)
        while True:
            ran = self.run_once()
            if ran is None:
                time.sleep(max(0.2, float(poll_interval)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AStock Quant Async Job Worker")
    parser.add_argument("--ops-db", type=str, default=None, help="Path to ops.db")
    parser.add_argument("--db", type=str, default=None, help="Path to main quant.db")
    parser.add_argument("--once", action="store_true", help="Run at most one queued job and exit")
    parser.add_argument("--run-job-id", type=str, default=None, help="Execute a specific claimed job ID")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="Polling interval in seconds")
    parser.add_argument(
        "--managed-by-supervisor",
        action="store_true",
        help="Delegate MAINTENANCE_EXCLUSIVE jobs to parent ProcessSupervisor",
    )
    args = parser.parse_args(argv)

    infra_cfg = load_infra_config()
    db_path = Path(args.db) if args.db else infra_cfg.resolve_db_path()
    ops_db_path = Path(args.ops_db) if args.ops_db else (db_path.parent / "ops.db")

    worker = JobWorker(
        ops_db_path=ops_db_path,
        db_path=db_path,
        infra_config=infra_cfg,
        use_subprocess_for_cpu=(args.run_job_id is None),
        managed_by_supervisor=bool(
            args.managed_by_supervisor or os.environ.get("ASTOCK_MANAGED_BY_SUPERVISOR") == "1"
        ),
    )

    if args.run_job_id:
        job = worker.queue.get_job(args.run_job_id)
        if job is None:
            return 1
        worker.execute_claimed_job(job)
        return 0

    if args.once:
        worker.run_once()
        return 0

    worker.run_forever(poll_interval=args.poll_interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
