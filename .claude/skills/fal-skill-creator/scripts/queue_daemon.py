#!/usr/bin/env python3
"""
fal Queue Daemon
Manages job queue with rate limiting and concurrency control for fal.ai API.

Features:
- Unix Domain Socket server
- asyncio-based event loop
- Semaphore-based concurrency limiting
- Token bucket rate limiting
- termux-wake-lock support for Android
- PID/socket file management

Platform note: --background uses os.fork() (POSIX only, not available on Windows).
On Windows, run the daemon in foreground or use a process manager.

Usage:
    python queue_daemon.py                  # Start daemon (foreground)
    python queue_daemon.py --background     # Start daemon (background, POSIX only)
    python queue_daemon.py --status         # Show queue status
    python queue_daemon.py --shutdown       # Shutdown daemon
"""

import argparse
import asyncio
import errno
import json
import logging
import multiprocessing
import os
import queue
import re
import signal
import shutil
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    yaml = None

# Add script directory to path for imports
sys.path.insert(0, os.path.dirname(__file__))

from queue_protocol import (
    MessageType,
    async_send_message,
    async_recv_message,
    make_job_completed_payload,
    make_status_response_payload,
    HEADER_SIZE,
)

# Default paths
DEFAULT_RUNTIME_DIR = Path.home() / ".cache" / "fal-queue"
DEFAULT_SOCKET_NAME = "fal-queue.sock"
DEFAULT_PID_NAME = "fal-queue.pid"
DEFAULT_CONFIG_NAME = "queue_config.yaml"

# Default configuration
DEFAULT_CONFIG = {
    "max_concurrent": 2,
    "start_interval": 1.0,
    "poll_interval": 5.0,
    "global_rate_per_min": 10,
    "global_burst": 5,
    "job_timeout": 600,
    "client_idle_timeout": 0,
    "model_rates": {},
}

# model_id validation pattern
MODEL_ID_SEGMENT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
MODEL_ID_PATTERN = re.compile(rf"^{MODEL_ID_SEGMENT_PATTERN}(/{MODEL_ID_SEGMENT_PATTERN})*$")

# Completed job TTL: purge after this many seconds
COMPLETED_JOB_TTL = 3600  # 1 hour
JOB_PURGE_INTERVAL = 300  # Check every 5 minutes
JOB_PROCESS_TERMINATE_TIMEOUT = 5.0

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("fal-queue-daemon")


def _validate_model_id(model_id: str) -> None:
    """Validate model_id format to prevent ambiguous/unsafe IDs."""
    if not MODEL_ID_PATTERN.fullmatch(model_id):
        raise ValueError(
            f"Invalid model_id format: {model_id!r}. "
            "Use slash-separated segments with letters/digits/._- (no empty, '.' or '..' segments)."
        )


def _ensure_secure_runtime_dir(runtime_dir: Path) -> None:
    """
    Ensure runtime directory is safe for local socket IPC.

    Security expectations:
    - must not be a symlink
    - must be a directory owned by current user
    - must not be group/world accessible
    """
    if runtime_dir.exists():
        if runtime_dir.is_symlink():
            raise RuntimeError(f"Runtime directory must not be a symlink: {runtime_dir}")
        if not runtime_dir.is_dir():
            raise RuntimeError(f"Runtime directory path must be a directory: {runtime_dir}")
    else:
        runtime_dir.mkdir(parents=True, exist_ok=True)

    # Best effort tighten permissions first.
    try:
        os.chmod(runtime_dir, 0o700)
    except OSError as e:
        logger.warning(f"Failed to set runtime dir mode 0700: {runtime_dir} ({e})")

    st = runtime_dir.stat()
    if hasattr(os, "getuid"):
        current_uid = os.getuid()
        if st.st_uid != current_uid:
            raise PermissionError(
                f"Runtime directory must be owned by current user: {runtime_dir} "
                f"(owner uid={st.st_uid}, current uid={current_uid})"
            )

    if st.st_mode & 0o077:
        raise PermissionError(
            f"Runtime directory must not be group/world accessible: {runtime_dir} "
            f"(mode={oct(st.st_mode & 0o777)})"
        )


def _safe_remove_stale_socket_path(socket_path: Path) -> None:
    """Remove stale socket path only when it is a socket or symlink."""
    if not socket_path.exists() and not socket_path.is_symlink():
        return

    try:
        st = os.lstat(socket_path)
    except FileNotFoundError:
        return

    if stat.S_ISSOCK(st.st_mode) or stat.S_ISLNK(st.st_mode):
        socket_path.unlink(missing_ok=True)
        return

    raise RuntimeError(
        f"Refusing to remove non-socket path at daemon socket location: {socket_path}"
    )


def _safe_write_pid_file(pid_path: Path, pid: int) -> None:
    """Write PID file without following symlinks."""
    parent = pid_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if pid_path.is_symlink():
        raise RuntimeError(f"Refusing to write PID through symlink: {pid_path}")

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(pid_path, flags, 0o600)
    except OSError as e:
        if e.errno == getattr(errno, "ELOOP", None):
            raise RuntimeError(f"Refusing to write PID through symlink: {pid_path}") from e
        raise

    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(str(pid))

    try:
        os.chmod(pid_path, 0o600)
    except OSError:
        pass


def _safe_remove_pid_file(pid_path: Path) -> None:
    """Remove PID file only when it is a regular file or symlink."""
    if not pid_path.exists() and not pid_path.is_symlink():
        return
    try:
        st = os.lstat(pid_path)
    except FileNotFoundError:
        return

    if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        pid_path.unlink(missing_ok=True)
        return

    logger.warning(f"Refusing to remove unexpected PID path type: {pid_path}")


class JobStatus(Enum):
    """Job status enumeration."""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Job:
    """Job representation for fal.ai API."""
    job_id: str
    model_id: str
    submit_args: dict
    api_key: str | None = None
    poll_interval: float = 5.0
    max_polls: int = 120
    output_dir: str | None = None
    output_file: str | None = None
    auto_filename: bool = False
    save_logs_to_dir: bool = False
    save_logs_inline: bool = False
    sync_only: bool = False
    status: JobStatus = JobStatus.PENDING
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    completed_at: float | None = None
    result: dict | None = None
    error: str | None = None
    client_writer: asyncio.StreamWriter | None = field(default=None, repr=False)

    def to_dict(self) -> dict:
        """Convert to dict (excluding non-serializable fields and secrets)."""
        return {
            "job_id": self.job_id,
            "model_id": self.model_id,
            "submit_args": self.submit_args,
            # api_key intentionally excluded from serialization
            "poll_interval": self.poll_interval,
            "max_polls": self.max_polls,
            "output_dir": self.output_dir,
            "output_file": self.output_file,
            "auto_filename": self.auto_filename,
            "save_logs_to_dir": self.save_logs_to_dir,
            "save_logs_inline": self.save_logs_inline,
            "sync_only": self.sync_only,
            "status": self.status.value,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "result": self.result,
            "error": self.error,
        }


def _run_fal_api_job_subprocess(payload: dict, result_queue: multiprocessing.Queue) -> None:
    """Worker process entrypoint for a single fal job."""
    try:
        # Import here to keep daemon startup lightweight and avoid cycles.
        from fal_api_call import run_fal_api_job

        result = run_fal_api_job(
            model_id=payload["model_id"],
            submit_args=payload["submit_args"],
            api_key=payload.get("api_key"),
            output_dir=payload.get("output_dir"),
            output_file=payload.get("output_file"),
            auto_filename=bool(payload.get("auto_filename", False)),
            poll_interval=float(payload.get("poll_interval", 5.0)),
            max_polls=int(payload.get("max_polls", 120)),
            save_logs_to_dir=bool(payload.get("save_logs_to_dir", False)),
            save_logs_inline=bool(payload.get("save_logs_inline", False)),
            sync_only=bool(payload.get("sync_only", False)),
        )
        result_queue.put({"ok": True, "result": result})
    except Exception as e:
        try:
            result_queue.put({"ok": False, "error": str(e)})
        except Exception:
            pass


class TokenBucket:
    """Token bucket rate limiter."""

    def __init__(self, rate_per_min: float, burst: int):
        self.rate_per_sec = rate_per_min / 60.0
        self.burst = burst
        self.tokens = float(burst)
        self.last_update = time.time()
        self._lock = asyncio.Lock()

    async def acquire(self) -> float:
        if self.rate_per_sec <= 0:
            return 0.0

        total_wait = 0.0
        while True:
            async with self._lock:
                now = time.time()
                elapsed = now - self.last_update
                self.tokens = min(self.burst, self.tokens + elapsed * self.rate_per_sec)
                self.last_update = now

                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return total_wait

                wait_time = (1.0 - self.tokens) / self.rate_per_sec

            await asyncio.sleep(wait_time)
            total_wait += wait_time


class JobDispatcher:
    """Job dispatcher with queue management."""

    def __init__(
        self,
        max_concurrent: int,
        rate_limiter: TokenBucket,
        model_rate_limiters: dict[str, TokenBucket] | None,
        job_timeout: float = 600,
        start_interval: float = 1.0,
    ):
        self.max_concurrent = max_concurrent
        self.rate_limiter = rate_limiter
        self.model_rate_limiters = model_rate_limiters or {}
        self.job_timeout = job_timeout
        self.start_interval = start_interval

        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.jobs: dict[str, Job] = {}
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.completed_count = 0
        self.failed_count = 0
        self._running = True
        self._workers: list[asyncio.Task] = []
        self._last_start_time: float = 0.0
        self._start_lock = asyncio.Lock()
        self._purge_task: asyncio.Task | None = None

    async def start(self, num_workers: int | None = None) -> None:
        num_workers = num_workers or self.max_concurrent
        for i in range(num_workers):
            task = asyncio.create_task(self._worker(i))
            self._workers.append(task)
        # M5: Start periodic job purge
        self._purge_task = asyncio.create_task(self._purge_completed_jobs())
        logger.info(f"Started {num_workers} worker(s)")

    async def stop(self, graceful_timeout: float = 30.0) -> None:
        self._running = False
        # Cancel purge task
        if self._purge_task:
            self._purge_task.cancel()
            try:
                await self._purge_task
            except asyncio.CancelledError:
                pass
        # Wait for running jobs to complete gracefully
        if self._workers:
            logger.info(f"Waiting up to {graceful_timeout}s for running jobs to finish...")
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._workers, return_exceptions=True),
                    timeout=graceful_timeout,
                )
            except asyncio.TimeoutError:
                logger.warning("Graceful timeout exceeded, cancelling remaining workers")
                for task in self._workers:
                    task.cancel()
                await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        logger.info("All workers stopped")

    async def submit(self, job: Job) -> None:
        if job.job_id in self.jobs:
            raise ValueError(f"Duplicate job_id rejected: {job.job_id}")
        self.jobs[job.job_id] = job
        await self.queue.put(job.job_id)
        logger.info(f"Job {job.job_id} submitted (queue size: {self.queue.qsize()})")

    async def _purge_completed_jobs(self) -> None:
        """M5: Periodically remove completed/failed jobs older than TTL."""
        while self._running:
            await asyncio.sleep(JOB_PURGE_INTERVAL)
            now = time.time()
            to_purge = [
                jid for jid, job in self.jobs.items()
                if job.status in (JobStatus.COMPLETED, JobStatus.FAILED)
                and job.completed_at
                and (now - job.completed_at) > COMPLETED_JOB_TTL
            ]
            if to_purge:
                for jid in to_purge:
                    del self.jobs[jid]
                logger.info(f"Purged {len(to_purge)} completed job(s)")

    async def _worker(self, worker_id: int) -> None:
        logger.info(f"Worker {worker_id} started")
        while self._running:
            try:
                try:
                    job_id = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue

                job = self.jobs.get(job_id)
                if not job:
                    logger.warning(f"Job {job_id} not found, skipping")
                    continue

                # Wait for global rate limit
                wait_time = await self.rate_limiter.acquire()
                if wait_time > 0:
                    logger.info(f"Rate limit: waiting {wait_time:.1f}s")

                # Wait for model-specific rate limit
                model_limiter = self.model_rate_limiters.get(job.model_id)
                if model_limiter:
                    ml_wait = await model_limiter.acquire()
                    if ml_wait > 0:
                        logger.info(f"Model rate limit: waiting {ml_wait:.1f}s")

                # Enforce minimum interval between job starts
                async with self._start_lock:
                    now = time.time()
                    elapsed = now - self._last_start_time
                    if elapsed < self.start_interval:
                        wait_start = self.start_interval - elapsed
                        logger.info(f"Start interval: waiting {wait_start:.2f}s")
                        await asyncio.sleep(wait_start)
                    self._last_start_time = time.time()

                async with self.semaphore:
                    await self._execute_job(job)

            except asyncio.CancelledError:
                break
            except (OSError, ValueError, RuntimeError) as e:
                logger.exception(f"Worker {worker_id} error: {e}")

        logger.info(f"Worker {worker_id} stopped")

    async def _execute_job(self, job: Job) -> None:
        """Execute a single job via fal.ai API."""
        job.status = JobStatus.RUNNING
        job.started_at = time.time()
        logger.info(f"Executing job {job.job_id} (model: {job.model_id})")

        try:
            result = await self._run_job_in_subprocess(job)

            job.status = JobStatus.COMPLETED
            job.result = result
            job.completed_at = time.time()
            # H3: Clear API key from memory after use
            job.api_key = None
            self.completed_count += 1
            logger.info(f"Job {job.job_id} completed")

            await self._notify_client(job, success=True)

        except asyncio.TimeoutError:
            job.status = JobStatus.FAILED
            job.error = f"Job timed out after {self.job_timeout}s"
            job.completed_at = time.time()
            job.api_key = None
            self.failed_count += 1
            logger.error(f"Job {job.job_id} timed out")
            await self._notify_client(job, success=False)

        except Exception as e:
            job.status = JobStatus.FAILED
            job.error = str(e)
            job.completed_at = time.time()
            job.api_key = None
            self.failed_count += 1
            logger.exception(f"Job {job.job_id} failed: {e}")
            await self._notify_client(job, success=False)

    async def _terminate_process(self, proc: multiprocessing.Process, reason: str) -> None:
        """Terminate a worker process and escalate to kill if needed."""
        if not proc.is_alive():
            return

        logger.warning(f"Terminating job process due to {reason} (pid={proc.pid})")
        proc.terminate()
        await asyncio.to_thread(proc.join, JOB_PROCESS_TERMINATE_TIMEOUT)
        if proc.is_alive() and hasattr(proc, "kill"):
            logger.warning(f"Killing unresponsive job process (pid={proc.pid})")
            proc.kill()
            await asyncio.to_thread(proc.join, JOB_PROCESS_TERMINATE_TIMEOUT)

    async def _run_job_in_subprocess(self, job: Job) -> dict:
        """Run a fal job in a dedicated process so timeout can force-stop execution."""
        # Prefer fork on POSIX for low overhead, fallback to spawn where fork is unavailable.
        ctx_name = "fork" if hasattr(os, "fork") else "spawn"
        ctx = multiprocessing.get_context(ctx_name)
        result_queue: multiprocessing.Queue = ctx.Queue(maxsize=1)

        payload = {
            "model_id": job.model_id,
            "submit_args": job.submit_args,
            "api_key": job.api_key or None,
            "output_dir": job.output_dir,
            "output_file": job.output_file,
            "auto_filename": job.auto_filename,
            "poll_interval": job.poll_interval,
            "max_polls": job.max_polls,
            "save_logs_to_dir": job.save_logs_to_dir,
            "save_logs_inline": job.save_logs_inline,
            "sync_only": job.sync_only,
        }
        proc = ctx.Process(
            target=_run_fal_api_job_subprocess,
            args=(payload, result_queue),
            daemon=True,
        )
        proc.start()

        try:
            await asyncio.to_thread(proc.join, self.job_timeout)
            if proc.is_alive():
                await self._terminate_process(proc, reason=f"timeout ({self.job_timeout}s)")
                raise asyncio.TimeoutError

            if proc.exitcode is None:
                raise RuntimeError("Job subprocess ended with unknown state")

            try:
                worker_response = result_queue.get_nowait()
            except queue.Empty:
                if proc.exitcode == 0:
                    raise RuntimeError("Job subprocess completed without returning result payload")
                raise RuntimeError(f"Job subprocess exited with code {proc.exitcode}")

            if not isinstance(worker_response, dict):
                raise RuntimeError("Invalid job subprocess payload type")

            if worker_response.get("ok") is True:
                result = worker_response.get("result")
                if isinstance(result, dict):
                    return result
                raise RuntimeError("Invalid job result payload type")

            error = worker_response.get("error")
            if error:
                raise RuntimeError(str(error))
            raise RuntimeError(f"Job subprocess exited with code {proc.exitcode}")
        except asyncio.CancelledError:
            await self._terminate_process(proc, reason="dispatcher cancellation")
            raise
        finally:
            try:
                result_queue.close()
                result_queue.join_thread()
            except Exception:
                pass

    async def _notify_client(self, job: Job, success: bool) -> None:
        if not job.client_writer:
            return

        try:
            msg_type = MessageType.JOB_COMPLETED if success else MessageType.JOB_FAILED
            payload = make_job_completed_payload(
                job_id=job.job_id,
                success=success,
                result=job.result,
                error=job.error,
            )
            await async_send_message(job.client_writer, msg_type, payload)
        except OSError as e:
            logger.warning(f"Failed to notify client for job {job.job_id}: {e}")

        # M5: Release result payload from memory after notifying client
        job.result = None

    def get_status(self) -> dict:
        running = sum(1 for j in self.jobs.values() if j.status == JobStatus.RUNNING)
        pending = sum(1 for j in self.jobs.values() if j.status == JobStatus.PENDING)

        jobs_info = []
        for job in self.jobs.values():
            jobs_info.append({
                "job_id": job.job_id,
                "status": job.status.value,
                "model_id": job.model_id,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "completed_at": job.completed_at,
            })

        return make_status_response_payload(
            running=running,
            queued=pending,
            completed=self.completed_count,
            failed=self.failed_count,
            jobs=jobs_info,
        )


class QueueServer:
    """Unix Domain Socket server for queue management."""

    def __init__(
        self,
        socket_path: Path,
        pid_path: Path,
        dispatcher: JobDispatcher,
        poll_interval_default: float,
        job_timeout: float,
        client_idle_timeout: float,
    ):
        self.socket_path = socket_path
        self.pid_path = pid_path
        self.dispatcher = dispatcher
        self.poll_interval_default = poll_interval_default
        self.job_timeout = job_timeout
        self.client_idle_timeout = client_idle_timeout
        self.server: asyncio.Server | None = None
        self._running = True

    async def start(self) -> None:
        _safe_remove_stale_socket_path(self.socket_path)
        _safe_write_pid_file(self.pid_path, os.getpid())

        self.server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
        )

        # Restrict socket permissions to owner only
        os.chmod(self.socket_path, 0o600)

        logger.info(f"Server listening on {self.socket_path}")
        await self.dispatcher.start()

    async def stop(self) -> None:
        self._running = False

        # H6: Close server socket FIRST to reject new connections during shutdown
        if self.server:
            self.server.close()
            await self.server.wait_closed()

        await self.dispatcher.stop()

        _safe_remove_stale_socket_path(self.socket_path)
        _safe_remove_pid_file(self.pid_path)

        logger.info("Server stopped")

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = "client"
        submitted_job = False
        try:
            while self._running:
                try:
                    # Only enforce idle timeout before a job submission.
                    # After submit, client typically waits silently for completion.
                    if (
                        not submitted_job
                        and self.client_idle_timeout
                        and self.client_idle_timeout > 0
                    ):
                        msg = await asyncio.wait_for(
                            async_recv_message(reader),
                            timeout=self.client_idle_timeout,
                        )
                    else:
                        msg = await async_recv_message(reader)
                except asyncio.TimeoutError:
                    logger.warning(f"{peer}: Connection timeout")
                    break

                if not msg:
                    break

                msg_type = msg.get("type")
                logger.debug(f"{peer}: Received {msg_type}")

                if msg_type == MessageType.PING:
                    await async_send_message(writer, MessageType.PONG)

                elif msg_type == MessageType.SUBMIT_JOB:
                    model_id = msg.get("model_id")
                    if not isinstance(model_id, str) or not model_id.strip():
                        await async_send_message(
                            writer,
                            MessageType.ERROR,
                            {"error": "Invalid submit_job payload: model_id must be a non-empty string"},
                        )
                        continue
                    try:
                        _validate_model_id(model_id)
                    except ValueError as e:
                        await async_send_message(
                            writer,
                            MessageType.ERROR,
                            {"error": f"Invalid submit_job payload: {e}"},
                        )
                        continue

                    submit_args = msg.get("submit_args")
                    if not isinstance(submit_args, dict):
                        await async_send_message(
                            writer,
                            MessageType.ERROR,
                            {"error": "Invalid submit_job payload: submit_args must be a JSON object"},
                        )
                        continue

                    raw_poll_interval = msg.get("poll_interval")
                    if raw_poll_interval is None:
                        poll_interval = self.poll_interval_default
                    else:
                        try:
                            poll_interval = float(raw_poll_interval)
                        except (TypeError, ValueError):
                            poll_interval = self.poll_interval_default
                        if poll_interval <= 0:
                            poll_interval = self.poll_interval_default

                    if poll_interval > 0:
                        default_max_polls = max(1, int(self.job_timeout / poll_interval))
                    else:
                        default_max_polls = 120

                    raw_max_polls = msg.get("max_polls")
                    if raw_max_polls is None:
                        max_polls = default_max_polls
                    else:
                        try:
                            max_polls = int(raw_max_polls)
                        except (TypeError, ValueError):
                            max_polls = default_max_polls
                        if max_polls <= 0:
                            max_polls = default_max_polls

                    job_id = msg.get("job_id")
                    if not isinstance(job_id, str) or not job_id:
                        job_id = str(uuid.uuid4())
                    raw_sync_only = msg.get("sync_only", False)
                    if isinstance(raw_sync_only, bool):
                        sync_only = raw_sync_only
                    else:
                        sync_only = str(raw_sync_only).strip().lower() in ("1", "true", "yes", "on")

                    job = Job(
                        job_id=job_id,
                        model_id=model_id,
                        submit_args=submit_args,
                        api_key=msg.get("api_key"),
                        poll_interval=poll_interval,
                        max_polls=max_polls,
                        output_dir=msg.get("output_dir"),
                        output_file=msg.get("output_file"),
                        auto_filename=msg.get("auto_filename", False),
                        save_logs_to_dir=msg.get("save_logs_to_dir", False),
                        save_logs_inline=msg.get("save_logs_inline", False),
                        sync_only=sync_only,
                        client_writer=writer,
                    )
                    try:
                        await self.dispatcher.submit(job)
                    except ValueError as e:
                        await async_send_message(
                            writer,
                            MessageType.ERROR,
                            {"error": str(e)},
                        )
                        continue
                    await async_send_message(
                        writer,
                        MessageType.JOB_ACCEPTED,
                        {"job_id": job.job_id},
                    )
                    submitted_job = True

                elif msg_type == MessageType.STATUS:
                    status = self.dispatcher.get_status()
                    await async_send_message(writer, MessageType.STATUS_RESPONSE, status)

                elif msg_type == MessageType.SHUTDOWN:
                    logger.info("Shutdown requested")
                    await async_send_message(writer, MessageType.SHUTDOWN_ACK)
                    self._running = False
                    # H6: Use get_running_loop() and schedule stop
                    asyncio.get_running_loop().call_soon(
                        lambda: asyncio.create_task(self.stop())
                    )
                    break

                else:
                    await async_send_message(
                        writer,
                        MessageType.ERROR,
                        {"error": f"Unknown message type: {msg_type}"},
                    )

        except asyncio.IncompleteReadError:
            pass
        except OSError as e:
            logger.warning(f"{peer}: Connection error: {e}")
        except Exception as e:
            logger.exception(f"{peer}: Error handling client: {e}")
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass


def _load_config_file(path: Path) -> dict | None:
    if not path.exists():
        return None

    try:
        with open(path, encoding="utf-8") as f:
            if path.suffix in (".yaml", ".yml"):
                if yaml is None:
                    logger.warning(f"pyyaml not installed, cannot read {path}")
                    return None
                return yaml.safe_load(f)
            else:
                return json.load(f)
    except (OSError, ValueError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to load config from {path}: {e}")
        return None


def load_config(config_path: Path | None = None, skill_dir: Path | None = None) -> dict:
    """
    Load configuration.

    Priority:
    1. Environment variables (FAL_QUEUE_*)
    2. Config file (specified path)
    3. Config file (skill folder)
    4. Config file (script directory)
    5. Config file (current directory)
    6. Default values
    """
    config = DEFAULT_CONFIG.copy()

    file_config = None
    config_names = ["queue_config.yaml", "queue_config.yml", "queue_config.json"]

    if config_path:
        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")
        file_config = _load_config_file(config_path)
        if file_config is None:
            raise ValueError(f"Failed to load config from explicit path: {config_path}")
        if not isinstance(file_config, dict):
            raise ValueError(
                f"Invalid config format at {config_path}: expected mapping/object, "
                f"got {type(file_config).__name__}"
            )
        logger.info(f"Loaded config from explicit path: {config_path}")
    else:
        if file_config is None and skill_dir:
            for name in config_names:
                skill_config = skill_dir / name
                file_config = _load_config_file(skill_config)
                if file_config is not None:
                    logger.info(f"Loaded config from skill dir: {skill_config}")
                    break

        if file_config is None:
            script_dir = Path(__file__).parent
            for name in config_names:
                script_config = script_dir / name
                file_config = _load_config_file(script_config)
                if file_config is not None:
                    logger.info(f"Loaded config from script dir: {script_config}")
                    break

        if file_config is None:
            skill_root = Path(__file__).parent.parent
            for name in config_names:
                root_config = skill_root / name
                file_config = _load_config_file(root_config)
                if file_config is not None:
                    logger.info(f"Loaded config from skill root: {root_config}")
                    break

        if file_config is None:
            cwd = Path.cwd()
            for name in config_names:
                cwd_config = cwd / name
                file_config = _load_config_file(cwd_config)
                if file_config is not None:
                    logger.info(f"Loaded config from cwd: {cwd_config}")
                    break

        if file_config is None:
            logger.warning("No config file found, using defaults")
        elif not isinstance(file_config, dict):
            logger.warning(
                f"Invalid config format: expected mapping/object, got {type(file_config).__name__}. "
                "Using defaults with env overrides."
            )

    if isinstance(file_config, dict):
        for k, v in file_config.items():
            if isinstance(k, str) and k.startswith("//"):
                continue
            config[k] = v

    def _set_numeric_from_env(
        env_name: str,
        config_key: str,
        cast,
        min_value: float | None = None,
    ) -> None:
        raw = os.environ.get(env_name)
        if raw is None or raw == "":
            return
        try:
            value = cast(raw)
        except ValueError:
            logger.warning(f"Ignoring invalid {env_name}={raw!r}: not a {cast.__name__}")
            return
        if min_value is not None and value < min_value:
            logger.warning(f"Ignoring invalid {env_name}={raw!r}: must be >= {min_value}")
            return
        config[config_key] = value

    # Override from environment (FAL_QUEUE_* prefix)
    _set_numeric_from_env("FAL_QUEUE_MAX_CONCURRENT", "max_concurrent", int, min_value=1)
    _set_numeric_from_env("FAL_QUEUE_RATE_PER_MIN", "global_rate_per_min", float, min_value=0)
    _set_numeric_from_env("FAL_QUEUE_BURST", "global_burst", int, min_value=1)
    _set_numeric_from_env("FAL_QUEUE_JOB_TIMEOUT", "job_timeout", float, min_value=1)
    _set_numeric_from_env("FAL_QUEUE_CLIENT_IDLE_TIMEOUT", "client_idle_timeout", float, min_value=0)

    # Final normalization to avoid invalid config from file/env combinations.
    if not isinstance(config.get("max_concurrent"), int) or config["max_concurrent"] < 1:
        logger.warning(f"Invalid max_concurrent={config.get('max_concurrent')!r}; using default {DEFAULT_CONFIG['max_concurrent']}")
        config["max_concurrent"] = DEFAULT_CONFIG["max_concurrent"]
    if not isinstance(config.get("global_burst"), int) or config["global_burst"] < 1:
        logger.warning(f"Invalid global_burst={config.get('global_burst')!r}; using default {DEFAULT_CONFIG['global_burst']}")
        config["global_burst"] = DEFAULT_CONFIG["global_burst"]
    if not isinstance(config.get("global_rate_per_min"), (int, float)) or config["global_rate_per_min"] < 0:
        logger.warning(f"Invalid global_rate_per_min={config.get('global_rate_per_min')!r}; using default {DEFAULT_CONFIG['global_rate_per_min']}")
        config["global_rate_per_min"] = DEFAULT_CONFIG["global_rate_per_min"]
    if not isinstance(config.get("job_timeout"), (int, float)) or config["job_timeout"] <= 0:
        logger.warning(f"Invalid job_timeout={config.get('job_timeout')!r}; using default {DEFAULT_CONFIG['job_timeout']}")
        config["job_timeout"] = DEFAULT_CONFIG["job_timeout"]
    if not isinstance(config.get("client_idle_timeout"), (int, float)) or config["client_idle_timeout"] < 0:
        logger.warning(
            f"Invalid client_idle_timeout={config.get('client_idle_timeout')!r}; "
            f"using default {DEFAULT_CONFIG['client_idle_timeout']}"
        )
        config["client_idle_timeout"] = DEFAULT_CONFIG["client_idle_timeout"]
    if not isinstance(config.get("start_interval"), (int, float)) or config["start_interval"] < 0:
        logger.warning(f"Invalid start_interval={config.get('start_interval')!r}; using default {DEFAULT_CONFIG['start_interval']}")
        config["start_interval"] = DEFAULT_CONFIG["start_interval"]
    if not isinstance(config.get("poll_interval"), (int, float)) or config["poll_interval"] <= 0:
        logger.warning(f"Invalid poll_interval={config.get('poll_interval')!r}; using default {DEFAULT_CONFIG['poll_interval']}")
        config["poll_interval"] = DEFAULT_CONFIG["poll_interval"]
    if not isinstance(config.get("model_rates"), dict):
        logger.warning(
            f"Invalid model_rates={config.get('model_rates')!r}; "
            f"using default {DEFAULT_CONFIG['model_rates']}"
        )
        config["model_rates"] = DEFAULT_CONFIG["model_rates"].copy()
    else:
        normalized_model_rates = {}
        for model_id, rate_cfg in config["model_rates"].items():
            if isinstance(rate_cfg, dict):
                normalized_model_rates[model_id] = rate_cfg
            else:
                logger.warning(f"Ignoring invalid model_rates[{model_id!r}]={rate_cfg!r}: expected mapping/object")
        config["model_rates"] = normalized_model_rates

    return config


def acquire_wake_lock() -> subprocess.Popen | None:
    if shutil.which("termux-wake-lock"):
        try:
            proc = subprocess.Popen(
                ["termux-wake-lock"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info("Acquired termux-wake-lock")
            return proc
        except OSError as e:
            logger.warning(f"Failed to acquire wake lock: {e}")
    return None


def release_wake_lock() -> None:
    if shutil.which("termux-wake-unlock"):
        try:
            subprocess.run(
                ["termux-wake-unlock"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info("Released termux-wake-lock")
        except OSError as e:
            logger.debug(f"Failed to release wake lock: {e}")


async def run_daemon(
    runtime_dir: Path,
    config: dict,
) -> None:
    socket_path = runtime_dir / DEFAULT_SOCKET_NAME
    pid_path = runtime_dir / DEFAULT_PID_NAME

    _ensure_secure_runtime_dir(runtime_dir)

    rate_limiter = TokenBucket(
        rate_per_min=config["global_rate_per_min"],
        burst=config["global_burst"],
    )
    model_rate_limiters = {}
    for model_id, rate_cfg in (config.get("model_rates") or {}).items():
        try:
            rate_per_min = float(rate_cfg.get("rate_per_min", config["global_rate_per_min"]))
            burst = int(rate_cfg.get("burst", config["global_burst"]))
            model_rate_limiters[model_id] = TokenBucket(rate_per_min=rate_per_min, burst=burst)
        except (ValueError, TypeError, AttributeError) as e:
            logger.warning(f"Invalid model_rates for {model_id}: {e}")

    dispatcher = JobDispatcher(
        max_concurrent=config["max_concurrent"],
        rate_limiter=rate_limiter,
        model_rate_limiters=model_rate_limiters,
        job_timeout=config["job_timeout"],
        start_interval=config.get("start_interval", 1.0),
    )

    poll_interval_default = float(config.get("poll_interval", 5.0))
    if poll_interval_default <= 0:
        poll_interval_default = 5.0

    server = QueueServer(
        socket_path=socket_path,
        pid_path=pid_path,
        dispatcher=dispatcher,
        poll_interval_default=poll_interval_default,
        job_timeout=float(config.get("job_timeout", 600)),
        client_idle_timeout=float(config.get("client_idle_timeout", 0)),
    )

    _shutdown_triggered = False

    def _signal_handler():
        nonlocal _shutdown_triggered
        if _shutdown_triggered:
            return
        _shutdown_triggered = True
        asyncio.create_task(server.stop())

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _signal_handler)

    wake_lock_proc = acquire_wake_lock()

    try:
        await server.start()
        while server._running:
            await asyncio.sleep(1)
    finally:
        release_wake_lock()
        await server.stop()


def get_runtime_dir() -> Path:
    return DEFAULT_RUNTIME_DIR


def is_daemon_running(runtime_dir: Path | None = None) -> bool:
    runtime_dir = runtime_dir or get_runtime_dir()
    pid_path = runtime_dir / DEFAULT_PID_NAME
    socket_path = runtime_dir / DEFAULT_SOCKET_NAME

    if not pid_path.exists() or not socket_path.exists():
        return False

    try:
        pid = int(pid_path.read_text().strip())
        os.kill(pid, 0)
        return True
    except (ValueError, OSError):
        return False


def main():
    parser = argparse.ArgumentParser(description="fal Queue Daemon")
    parser.add_argument("--background", "-b", action="store_true", help="Run in background (POSIX only)")
    parser.add_argument("--config", "-c", help="Config file path")
    parser.add_argument("--runtime-dir", help=f"Runtime directory (default: {DEFAULT_RUNTIME_DIR})")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")

    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    runtime_dir = Path(args.runtime_dir) if args.runtime_dir else get_runtime_dir()
    config_path = Path(args.config) if args.config else None
    try:
        config = load_config(config_path)
    except (FileNotFoundError, ValueError) as e:
        logger.error(f"Invalid --config: {e}")
        sys.exit(2)

    logger.info(f"Config: max_concurrent={config['max_concurrent']}, "
                f"start_interval={config.get('start_interval', 1.0)}s, "
                f"rate={config['global_rate_per_min']}/min, "
                f"burst={config['global_burst']}")

    if args.background:
        if not hasattr(os, 'fork'):
            logger.error("--background requires os.fork() (POSIX only, not available on Windows)")
            sys.exit(1)
        pid = os.fork()
        if pid > 0:
            print(f"Daemon started (PID: {pid})")
            sys.exit(0)
        os.setsid()
        # Redirect stdio to /dev/null to avoid pipe deadlock
        # when parent is launched via subprocess.run(capture_output=True)
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        if devnull > 2:
            os.close(devnull)

    try:
        asyncio.run(run_daemon(runtime_dir, config))
    except (PermissionError, RuntimeError) as e:
        logger.error(f"Failed to start daemon securely: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
