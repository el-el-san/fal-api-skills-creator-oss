#!/usr/bin/env python3
"""
fal Queue Client
Client for submitting jobs to the fal queue daemon.

Features:
- Auto-detect and start daemon if not running
- Auto-restart stale daemon when local scripts/config are newer
- submit_and_wait() API (same interface as run_fal_api_job)
- CLI for status check and shutdown

Usage:
    # As library
    from queue_client import submit_and_wait
    result = submit_and_wait(model_id="fal-ai/flux/dev", submit_args={...})

    # CLI
    python queue_client.py --status     # Show queue status
    python queue_client.py --shutdown   # Shutdown daemon
"""

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

# Force UTF-8 encoding
try:
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
except Exception as e:
    logging.debug(f"UTF-8 reconfigure failed: {e}")

# Add script directory to path for imports
sys.path.insert(0, os.path.dirname(__file__))

from queue_protocol import (
    MessageType,
    sync_send_message,
    sync_recv_message,
    make_submit_job_payload,
)

logger = logging.getLogger("fal-queue-client")

# Default paths (same as daemon)
DEFAULT_RUNTIME_DIR = Path.home() / ".cache" / "fal-queue"
DEFAULT_SOCKET_NAME = "fal-queue.sock"
DEFAULT_PID_NAME = "fal-queue.pid"

# Default job timeout for socket timeout calculation
DEFAULT_JOB_TIMEOUT = 600
SOCKET_TIMEOUT_MARGIN = 60  # Extra seconds beyond job_timeout

# Deprecated CLI compatibility flag
API_KEY_ARG_ENV = "FAL_ALLOW_API_KEY_ARG"
API_KEY_ARG_ENABLED_VALUES = ("1", "true", "yes", "on")

# Daemon script location - lazy evaluation to avoid module-load side effects
_daemon_script: Path | None = None


def _api_key_arg_enabled() -> bool:
    """Return whether deprecated --api-key CLI arg is temporarily enabled."""
    return os.environ.get(API_KEY_ARG_ENV, "").strip().lower() in API_KEY_ARG_ENABLED_VALUES


def _sanitize_runtime_component(value: str) -> str:
    """Sanitize runtime-dir path components."""
    sanitized = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in value)
    sanitized = sanitized.strip("._")
    return sanitized or "default"


def _resolve_runtime_dir(
    runtime_dir: Path | None,
    model_id: str | None = None,
    config_path: Path | None = None,
) -> Path:
    """
    Resolve runtime dir for daemon socket isolation.

    Priority:
    1) explicit runtime_dir
    2) config_path + model_id derived dir (prevents cross-skill reuse)
    3) DEFAULT_RUNTIME_DIR
    """
    if runtime_dir is not None:
        return runtime_dir

    if config_path is not None and model_id:
        skill_component = _sanitize_runtime_component(config_path.resolve().parent.name)
        model_component = _sanitize_runtime_component(model_id.replace("/", "__"))
        return DEFAULT_RUNTIME_DIR / f"{skill_component}__{model_component}"

    return DEFAULT_RUNTIME_DIR


def _find_daemon_script() -> Path:
    """Find daemon script, checking local dir first, then base skill."""
    local = Path(__file__).parent / "queue_daemon.py"
    if local.exists():
        return local
    # Try base skill (fal-skill-creator)
    base_skill = Path(__file__).parent.parent.parent / "fal-skill-creator" / "scripts" / "queue_daemon.py"
    if base_skill.exists():
        return base_skill
    return local  # Return local path for error message


def get_daemon_script() -> Path:
    """Get daemon script path (lazy evaluation)."""
    global _daemon_script
    if _daemon_script is None:
        _daemon_script = _find_daemon_script()
    return _daemon_script


def get_socket_path(runtime_dir: Path | None = None) -> Path:
    runtime_dir = runtime_dir or DEFAULT_RUNTIME_DIR
    return runtime_dir / DEFAULT_SOCKET_NAME


def get_pid_path(runtime_dir: Path | None = None) -> Path:
    runtime_dir = runtime_dir or DEFAULT_RUNTIME_DIR
    return runtime_dir / DEFAULT_PID_NAME


def is_daemon_running(runtime_dir: Path | None = None) -> bool:
    pid_path = get_pid_path(runtime_dir)
    socket_path = get_socket_path(runtime_dir)

    if not pid_path.exists() or not socket_path.exists():
        return False

    try:
        pid = int(pid_path.read_text().strip())
        os.kill(pid, 0)
        return True
    except (ValueError, OSError):
        return False


def _daemon_dependency_paths(config_path: Path | None = None) -> list[Path]:
    """Return files whose updates require daemon restart."""
    script_dir = Path(__file__).parent
    paths = [
        get_daemon_script(),
        script_dir / "fal_api_call.py",
        script_dir / "queue_protocol.py",
    ]
    if config_path is not None:
        paths.append(config_path)
    return paths


def _daemon_needs_restart(runtime_dir: Path | None = None, config_path: Path | None = None) -> bool:
    """
    Check whether running daemon is older than local scripts/config.

    Uses PID file mtime as daemon start timestamp proxy.
    """
    pid_path = get_pid_path(runtime_dir)
    if not pid_path.exists():
        return False

    try:
        daemon_started_at = pid_path.stat().st_mtime
    except OSError:
        return False

    for dep_path in _daemon_dependency_paths(config_path):
        try:
            if dep_path.exists() and dep_path.stat().st_mtime > daemon_started_at:
                return True
        except OSError:
            continue
    return False


def _wait_until_daemon_stops(runtime_dir: Path | None = None, timeout_seconds: float = 3.0) -> bool:
    """Wait until daemon is no longer running."""
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if not is_daemon_running(runtime_dir):
            return True
        time.sleep(0.1)
    return not is_daemon_running(runtime_dir)


def start_daemon(runtime_dir: Path | None = None, config_path: Path | None = None) -> bool:
    """
    Start daemon if not running.

    Returns:
        bool: True if daemon is now running
    """
    if is_daemon_running(runtime_dir):
        if not _daemon_needs_restart(runtime_dir, config_path):
            return True

        logger.info("Detected stale daemon process. Restarting to avoid mixed old/new behavior.")
        if not shutdown_daemon(runtime_dir):
            logger.warning("Failed to request shutdown for stale daemon.")
            return False
        if not _wait_until_daemon_stops(runtime_dir):
            logger.warning("Stale daemon did not stop in time.")
            return False

    daemon_script = get_daemon_script()
    if not daemon_script.exists():
        logger.warning(f"Daemon script not found: {daemon_script}")
        return False

    cmd = [sys.executable, str(daemon_script), "--background"]
    if runtime_dir:
        cmd.extend(["--runtime-dir", str(runtime_dir)])
    if config_path:
        cmd.extend(["--config", str(config_path)])

    logger.info("Starting daemon...")
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        logger.warning(f"Failed to start daemon: {e.stderr}")
        return False

    # Wait for daemon to be ready
    socket_path = get_socket_path(runtime_dir)
    for _ in range(30):
        if socket_path.exists():
            sock = None
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(1.0)
                sock.connect(str(socket_path))
                sync_send_message(sock, MessageType.PING)
                resp = sync_recv_message(sock)
                if resp and resp.get("type") == MessageType.PONG:
                    logger.info("Daemon started")
                    sock.close()
                    return True
            except (OSError, ConnectionRefusedError):
                pass
            finally:
                if sock:
                    try:
                        sock.close()
                    except OSError:
                        pass
        time.sleep(0.1)

    logger.warning("Daemon failed to start (timeout)")
    return False


def connect(
    runtime_dir: Path | None = None,
    auto_start: bool = True,
    config_path: Path | None = None,
    job_timeout: float = DEFAULT_JOB_TIMEOUT,
) -> socket.socket:
    """
    Connect to daemon.

    Args:
        runtime_dir: Runtime directory
        auto_start: Auto-start daemon if not running
        config_path: Config file path for daemon
        job_timeout: Job timeout for socket timeout calculation

    Returns:
        socket: Connected socket

    Raises:
        ConnectionError: If unable to connect
    """
    if auto_start:
        if not start_daemon(runtime_dir, config_path):
            raise ConnectionError("Failed to start daemon")

    socket_path = get_socket_path(runtime_dir)
    if not socket_path.exists():
        raise ConnectionError(f"Socket not found: {socket_path}")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # M3: Socket timeout based on job_timeout + margin
        sock.settimeout(job_timeout + SOCKET_TIMEOUT_MARGIN)
        sock.connect(str(socket_path))
        return sock
    except OSError as e:
        sock.close()
        raise ConnectionError(f"Failed to connect to daemon socket: {e}") from e


def get_status(runtime_dir: Path | None = None) -> dict | None:
    sock = None
    try:
        sock = connect(runtime_dir, auto_start=False)
        sync_send_message(sock, MessageType.STATUS)
        resp = sync_recv_message(sock)

        if resp and resp.get("type") == MessageType.STATUS_RESPONSE:
            return resp
        return None
    except (OSError, ConnectionError) as e:
        logger.warning(f"Error getting status: {e}")
        return None
    finally:
        if sock:
            try:
                sock.close()
            except OSError:
                pass


def shutdown_daemon(runtime_dir: Path | None = None) -> bool:
    sock = None
    try:
        sock = connect(runtime_dir, auto_start=False)
        sync_send_message(sock, MessageType.SHUTDOWN)
        resp = sync_recv_message(sock)

        if resp and resp.get("type") == MessageType.SHUTDOWN_ACK:
            logger.info("Daemon shutdown requested")
            return True
        return False
    except (OSError, ConnectionError) as e:
        logger.warning(f"Error shutting down: {e}")
        return False
    finally:
        if sock:
            try:
                sock.close()
            except OSError:
                pass


def submit_and_wait(
    model_id: str,
    submit_args: dict,
    api_key: str | None = None,
    output_dir: str | None = "./output",
    output_file: str | None = None,
    auto_filename: bool = False,
    poll_interval: float = 5.0,
    max_polls: int = 120,
    save_logs_to_dir: bool = False,
    save_logs_inline: bool = False,
    sync_only: bool = False,
    runtime_dir: Path | None = None,
    config_path: Path | None = None,
) -> dict:
    """
    Submit job to queue and wait for completion.

    This function has the same interface as run_fal_api_job() for easy replacement.

    Args:
        model_id: fal.ai model ID (e.g., "fal-ai/flux/dev")
        submit_args: Arguments for the model
        api_key: fal.ai API key (defaults to FAL_KEY env var)
        output_dir: Output directory (--output)
        output_file: Output file path (--output-file)
        auto_filename: If True, use {request_id}_{timestamp}.{ext} format
        poll_interval: Seconds between status polls
        max_polls: Maximum number of poll attempts
        save_logs_to_dir: Save logs to {output_dir}/logs/
        save_logs_inline: Save logs alongside downloaded file
        sync_only: If True, daemon worker uses fal.run sync API (skip queue submit/poll)
        runtime_dir: Runtime directory for daemon
        config_path: Config file path for daemon

    Returns dict with:
        - request_id: Job ID
        - status: Final job status
        - download_urls: List of all download URLs found
        - saved_paths: List of all saved file paths
        - download_url: First download URL (backward compat)
        - saved_path: First saved file path (backward compat)
        - log_paths: List of log file paths (if logging enabled)
    """
    job_id = str(uuid.uuid4())
    effective_runtime_dir = _resolve_runtime_dir(
        runtime_dir=runtime_dir,
        model_id=model_id,
        config_path=config_path,
    )

    # M3: Calculate job timeout for socket timeout
    job_timeout = poll_interval * max_polls if poll_interval > 0 else DEFAULT_JOB_TIMEOUT

    sock = connect(
        effective_runtime_dir,
        auto_start=True,
        config_path=config_path,
        job_timeout=job_timeout,
    )

    try:
        payload = make_submit_job_payload(
            job_id=job_id,
            model_id=model_id,
            submit_args=submit_args,
            api_key=api_key,
            poll_interval=poll_interval,
            max_polls=max_polls,
            output_dir=output_dir,
            output_file=output_file,
            auto_filename=auto_filename,
            save_logs_to_dir=save_logs_to_dir,
            save_logs_inline=save_logs_inline,
            sync_only=sync_only,
        )

        sync_send_message(sock, MessageType.SUBMIT_JOB, payload)
        logger.info(f"Job submitted: {job_id}")

        resp = sync_recv_message(sock)
        if not resp:
            raise RuntimeError("Connection closed unexpectedly")

        if resp.get("type") == MessageType.ERROR:
            raise RuntimeError(f"Job submission error: {resp.get('error')}")

        if resp.get("type") != MessageType.JOB_ACCEPTED:
            raise RuntimeError(f"Unexpected response: {resp.get('type')}")

        logger.info("Job accepted, waiting for completion...")

        # M3: Use job_timeout for wait phase too
        sock.settimeout(job_timeout + SOCKET_TIMEOUT_MARGIN)
        while True:
            resp = sync_recv_message(sock)
            if not resp:
                raise RuntimeError("Connection closed while waiting for job")

            msg_type = resp.get("type")

            if msg_type == MessageType.JOB_COMPLETED:
                logger.info("Job completed")
                return resp.get("result", {})

            elif msg_type == MessageType.JOB_FAILED:
                error = resp.get("error", "Unknown error")
                raise RuntimeError(f"Job failed: {error}")

            elif msg_type == MessageType.ERROR:
                raise RuntimeError(f"Error: {resp.get('error')}")

    finally:
        try:
            sock.close()
        except OSError:
            pass


def _ensure_submit_args_object(submit_args) -> dict:
    """Ensure submit args are a JSON object (mapping)."""
    if not isinstance(submit_args, dict):
        raise ValueError(
            f"submit_args must be a JSON object (mapping), got {type(submit_args).__name__}"
        )
    return submit_args


def print_status(status: dict) -> None:
    """Pretty print queue status."""
    print("\n=== fal Queue Status ===")
    print(f"Running: {status.get('running', 0)}")
    print(f"Queued:  {status.get('queued', 0)}")
    print(f"Completed: {status.get('completed', 0)}")
    print(f"Failed: {status.get('failed', 0)}")

    jobs = status.get("jobs", [])
    if jobs:
        print("\n--- Jobs ---")
        for job in jobs:
            job_id = job.get("job_id", "?")[:8]
            job_status = job.get("status", "?")
            model_id = job.get("model_id", "?")
            print(f"  {job_id}... [{job_status}] {model_id}")


def main():
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    api_key_arg_enabled = _api_key_arg_enabled()

    parser = argparse.ArgumentParser(description="fal Queue Client")
    parser.add_argument("--status", "-s", action="store_true", help="Show queue status")
    parser.add_argument("--shutdown", action="store_true", help="Shutdown daemon")
    parser.add_argument("--start", action="store_true", help="Start daemon")
    parser.add_argument("--runtime-dir", help="Runtime directory")
    parser.add_argument("--config", "-c", help="Config file path")

    # Job submission arguments (for testing)
    parser.add_argument("--model-id", "-m", help="fal.ai model ID")
    parser.add_argument("--args", "-a", help="Submit arguments (JSON)")
    parser.add_argument(
        "--api-key",
        "-k",
        help=(
            "DEPRECATED: fal.ai API key. Disabled by default; "
            "set FAL_ALLOW_API_KEY_ARG=1 for temporary compatibility."
            if api_key_arg_enabled
            else argparse.SUPPRESS
        ),
    )
    parser.add_argument("--output", "-o", default="./output", help="Output directory")
    parser.add_argument(
        "--sync-only",
        action="store_true",
        help="Use fal.run sync API in daemon worker (skip queue submit/poll in worker)",
    )

    args = parser.parse_args()
    if args.api_key and not api_key_arg_enabled:
        parser.error(
            "--api-key is disabled by default. Set FAL_KEY environment variable, "
            "or temporarily set FAL_ALLOW_API_KEY_ARG=1 if migration is not complete."
        )

    runtime_dir = Path(args.runtime_dir) if args.runtime_dir else None
    config_path = Path(args.config) if args.config else None

    if args.status:
        status = get_status(runtime_dir)
        if status:
            print_status(status)
        else:
            print("Daemon not running or unreachable")
        sys.exit(0 if status else 1)

    if args.shutdown:
        success = shutdown_daemon(runtime_dir)
        sys.exit(0 if success else 1)

    if args.start:
        success = start_daemon(runtime_dir, config_path)
        sys.exit(0 if success else 1)

    # Job submission
    if args.model_id:
        try:
            submit_args = json.loads(args.args) if args.args else {}
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in --args: {e}")
            sys.exit(2)

        try:
            submit_args = _ensure_submit_args_object(submit_args)
        except ValueError as e:
            logger.error(str(e))
            sys.exit(2)

        if args.api_key:
            logger.warning(
                "--api-key is deprecated and may expose secrets via process list/history. "
                "Prefer FAL_KEY environment variable."
            )

        result = submit_and_wait(
            model_id=args.model_id,
            submit_args=submit_args,
            api_key=args.api_key,
            output_dir=args.output,
            sync_only=args.sync_only,
            runtime_dir=runtime_dir,
            config_path=config_path,
        )
        print("\n=== Result ===")
        print(json.dumps(result, indent=2, ensure_ascii=False))
        sys.exit(0)

    # Default: show status
    if is_daemon_running(runtime_dir):
        status = get_status(runtime_dir)
        if status:
            print_status(status)
    else:
        print("Daemon not running")
        print("\nUsage:")
        print("  python queue_client.py --start       # Start daemon")
        print("  python queue_client.py --status      # Show status")
        print("  python queue_client.py --shutdown    # Stop daemon")


if __name__ == "__main__":
    main()
