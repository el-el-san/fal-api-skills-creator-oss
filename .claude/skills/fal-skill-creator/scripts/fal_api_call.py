#!/usr/bin/env python3
"""
fal.ai API Caller
Direct REST API client for fal.ai Queue API.
Handles submit → poll status → get result → download pattern.

IMPORTANT: Prefers queue daemon for rate limiting and concurrency control.
Falls back to direct API calls if daemon is not available.
"""

import argparse
import errno
import json
import logging
import os
import re
import socket
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

# Force UTF-8 encoding for stdout/stderr/stdin
try:
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
    if sys.stdin and hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding='utf-8', errors='backslashreplace')
except Exception as e:
    logging.debug(f"UTF-8 reconfigure failed: {e}")

import requests

# Import queue protocol for daemon communication
try:
    from queue_protocol import (
        MessageType,
        sync_send_message,
        sync_recv_message,
        make_submit_job_payload,
    )
    QUEUE_PROTOCOL_AVAILABLE = True
except ImportError:
    QUEUE_PROTOCOL_AVAILABLE = False

# YAML support
try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False

# Logging setup (library-friendly: NullHandler by default, CLI sets level)
logger = logging.getLogger("fal-api")

# Default daemon socket path
DEFAULT_RUNTIME_DIR = Path.home() / ".cache" / "fal-queue"
DEFAULT_SOCKET_NAME = "fal-queue.sock"

# Default queue config
DEFAULT_QUEUE_CONFIG = {
    "poll_interval": 5.0,
    "job_timeout": 600,
}

# fal.ai API base URLs
FAL_QUEUE_BASE = "https://queue.fal.run"
FAL_API_BASE = "https://fal.run"
FAL_PLATFORM_API_BASE = "https://api.fal.ai"

# Allowed domains for downloading result files (SSRF prevention)
ALLOWED_DOWNLOAD_DOMAINS = {"fal.media", "fal.ai", "storage.googleapis.com"}
ALLOWED_DOWNLOAD_SCHEMES = {"https"}

# Timeout constants (seconds)
API_TIMEOUT_SHORT = 60
API_TIMEOUT_LONG = 300
# Split timeout for submit POST: (connect, read)
# Connect timeout covers TCP handshake only — failure means POST was never sent.
# Read timeout covers waiting for the server response after POST was sent.
SUBMIT_CONNECT_TIMEOUT = 10
SUBMIT_READ_TIMEOUT = 60
DOWNLOAD_CHUNK_SIZE = 8192
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024  # 100MB per file
MAX_DOWNLOAD_REDIRECTS = 5

# Network retry defaults
NETWORK_RETRY_MAX = 3
NETWORK_RETRY_BACKOFF = 1.0

# model_id validation pattern
MODEL_ID_SEGMENT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
MODEL_ID_PATTERN = re.compile(rf"^{MODEL_ID_SEGMENT_PATTERN}(/{MODEL_ID_SEGMENT_PATTERN})*$")

# Deprecated CLI compatibility flag
API_KEY_ARG_ENV = "FAL_ALLOW_API_KEY_ARG"
API_KEY_ARG_ENABLED_VALUES = ("1", "true", "yes", "on")

# fal.ai status values
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_COMPLETED_VIA_SYNC = "COMPLETED_VIA_SYNC"
STATUS_RESULT_ENDPOINT_ONLY = "RESULT_ENDPOINT_ONLY"

# Sensitive field names to mask in logs
SENSITIVE_FIELDS = {"api_key", "token", "secret", "password", "authorization"}
SENSITIVE_FIELD_FRAGMENTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "api-key",
    "apikey",
    "auth",
    "access_key",
    "private_key",
    "client_secret",
)


class QueueUnavailableError(RuntimeError):
    """Daemon unavailable before job submission; direct fallback is safe."""


class QueueJobError(RuntimeError):
    """Daemon error after submit attempt; direct fallback may duplicate execution."""


def _api_key_arg_enabled() -> bool:
    """Return whether deprecated --api-key CLI arg is temporarily enabled."""
    return os.environ.get(API_KEY_ARG_ENV, "").strip().lower() in API_KEY_ARG_ENABLED_VALUES


def _validate_model_id(model_id: str) -> None:
    """Validate model_id format to prevent URL/path injection."""
    if not MODEL_ID_PATTERN.fullmatch(model_id):
        raise ValueError(
            f"Invalid model_id format: {model_id!r}. "
            "Use slash-separated segments with letters/digits/._- (no empty, '.' or '..' segments)."
        )


def _mask_sensitive_data(data):
    """Mask sensitive fields in JSON-like data structures for safe logging."""
    if isinstance(data, dict):
        masked = {}
        for k, v in data.items():
            key_lower = str(k).lower()
            if (
                key_lower in SENSITIVE_FIELDS
                or any(fragment in key_lower for fragment in SENSITIVE_FIELD_FRAGMENTS)
            ):
                masked[k] = "***"
            else:
                masked[k] = _mask_sensitive_data(v)
        return masked
    if isinstance(data, list):
        return [_mask_sensitive_data(v) for v in data]
    return data


def _ensure_submit_args_object(submit_args) -> dict:
    """Ensure submit args are a JSON object (mapping)."""
    if not isinstance(submit_args, dict):
        raise ValueError(
            f"submit_args must be a JSON object (mapping), got {type(submit_args).__name__}"
        )
    return submit_args


def _mask_url_for_log(url: str) -> str:
    """Mask query/fragment components in URLs before logging or saving logs."""
    try:
        parsed = urlparse(url)
    except Exception:
        return url

    if not parsed.scheme or not parsed.netloc:
        return url

    masked = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    if parsed.query:
        masked += "?***"
    if parsed.fragment:
        masked += "#***"
    return masked


def _mask_urls_in_data(data):
    """Recursively mask URL query/fragment parts in arbitrary structures."""
    if isinstance(data, dict):
        return {k: _mask_urls_in_data(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_mask_urls_in_data(v) for v in data]
    if isinstance(data, str) and data.startswith(("http://", "https://")):
        return _mask_url_for_log(data)
    return data


def _retry_on_network_error(func, max_retries=NETWORK_RETRY_MAX, backoff=NETWORK_RETRY_BACKOFF):
    """Retry a function on transient network errors."""
    for attempt in range(max_retries):
        try:
            return func()
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == max_retries - 1:
                raise
            wait = backoff * (2 ** attempt)
            logger.warning(f"Attempt {attempt + 1}/{max_retries} failed: {e}, retrying in {wait:.1f}s")
            time.sleep(wait)


def _is_safe_download_url(url: str) -> bool:
    """Check if a download URL points to an allowed domain (SSRF prevention)."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_DOWNLOAD_SCHEMES:
        return False
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return False
    return any(hostname == d or hostname.endswith(f".{d}") for d in ALLOWED_DOWNLOAD_DOMAINS)


def _sanitize_filename(filename: str) -> str:
    """Sanitize filename to prevent path traversal."""
    filename = os.path.basename(filename)
    filename = filename.replace("\x00", "")
    if not filename or filename in (".", ".."):
        return "output"
    return filename


def _is_within_base_dir(path: str, base_dir: str) -> bool:
    """Return True when path is the base dir itself or a descendant."""
    path_resolved = Path(os.path.realpath(path))
    base_resolved = Path(os.path.realpath(base_dir))
    try:
        path_resolved.relative_to(base_resolved)
        return True
    except ValueError:
        return False


def _safe_open_for_write(path: str, *, binary: bool):
    """Open a file for writing without following symlinks."""
    if not hasattr(os, "O_NOFOLLOW") and os.path.islink(path):
        raise RuntimeError(f"Refusing to write through symlink: {path}")

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(path, flags, 0o600)
    except OSError as e:
        if e.errno == getattr(errno, "ELOOP", None):
            raise RuntimeError(f"Refusing to write through symlink: {path}") from e
        raise

    if binary:
        return os.fdopen(fd, "wb")
    return os.fdopen(fd, "w", encoding="utf-8")


def _normalize_queue_config(raw_config: dict | None) -> dict:
    """Normalize queue config values used by this module."""
    normalized = DEFAULT_QUEUE_CONFIG.copy()
    if isinstance(raw_config, dict):
        normalized.update(raw_config)

    def _positive_float(value, default):
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        if parsed <= 0:
            return default
        return parsed

    normalized["poll_interval"] = _positive_float(
        normalized.get("poll_interval"),
        DEFAULT_QUEUE_CONFIG["poll_interval"],
    )
    normalized["job_timeout"] = _positive_float(
        normalized.get("job_timeout"),
        DEFAULT_QUEUE_CONFIG["job_timeout"],
    )
    return normalized


def load_queue_config() -> dict:
    """
    Load queue configuration from queue_config.yaml.

    Search order:
    1. Script directory
    2. Skill root (parent of script directory)
    3. Current directory

    Returns:
        dict with poll_interval, job_timeout, etc.
    """
    config = DEFAULT_QUEUE_CONFIG.copy()
    config_names = ["queue_config.yaml", "queue_config.yml", "queue_config.json"]

    search_paths = [
        Path(__file__).parent,           # Script directory
        Path(__file__).parent.parent,    # Skill root
        Path.cwd(),                       # Current directory
    ]

    for search_dir in search_paths:
        for name in config_names:
            config_path = search_dir / name
            if config_path.exists():
                try:
                    with open(config_path, encoding="utf-8") as f:
                        if config_path.suffix in (".yaml", ".yml"):
                            if YAML_AVAILABLE:
                                file_config = yaml.safe_load(f)
                            else:
                                continue
                        else:
                            file_config = json.load(f)

                    if isinstance(file_config, dict):
                        for k, v in file_config.items():
                            if not str(k).startswith("//"):
                                config[k] = v
                        return _normalize_queue_config(config)
                    if file_config is not None:
                        logger.debug(
                            f"Ignoring non-mapping config from {config_path}: "
                            f"{type(file_config).__name__}"
                        )
                except (OSError, ValueError, json.JSONDecodeError) as e:
                    logger.debug(f"Config load failed from {config_path}: {e}")

    return _normalize_queue_config(config)


# Content-Type to extension mapping
CONTENT_TYPE_MAP = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "video/mpeg": ".mpeg",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
    "application/pdf": ".pdf",
    "application/json": ".json",
    "application/zip": ".zip",
    "text/plain": ".txt",
    "text/html": ".html",
    "text/csv": ".csv",
}


class FalApiClient:
    """Direct REST client for fal.ai Queue API."""

    def __init__(self, model_id: str, api_key: str | None = None):
        """
        Initialize fal.ai API client.

        Args:
            model_id: fal.ai model ID (e.g., "fal-ai/flux/dev")
            api_key: fal.ai API key (defaults to FAL_KEY env var)
        """
        _validate_model_id(model_id)
        self.model_id = model_id
        self.api_key = api_key or os.environ.get("FAL_KEY", "")
        if not self.api_key:
            raise ValueError(
                "FAL_KEY not set. Set FAL_KEY environment variable "
                "(--api-key is deprecated)"
            )

    def _headers(self) -> dict:
        """Get request headers with authentication."""
        return {
            "Authorization": f"Key {self.api_key}",
            "Content-Type": "application/json",
        }

    def _queue_url(self, path: str = "") -> str:
        """Build queue API URL."""
        return f"{FAL_QUEUE_BASE}/{self.model_id}{path}"

    def submit(self, args: dict) -> str:
        """
        Submit a job to the fal.ai queue.

        POST is NOT idempotent — each call creates a new job on fal.ai.
        To minimize duplicate execution risk, this method never auto-retries submit.

        Args:
            args: Model input arguments

        Returns:
            request_id from the queue
        """
        url = self._queue_url()
        timeout = (SUBMIT_CONNECT_TIMEOUT, SUBMIT_READ_TIMEOUT)
        resp = requests.post(url, json=args, headers=self._headers(), timeout=timeout)

        resp.raise_for_status()
        data = resp.json()
        request_id = data.get("request_id")
        if not request_id:
            raise ValueError(f"No request_id in submit response: {data}")
        return request_id

    def check_status(self, request_id: str) -> dict:
        """
        Check job status.

        Args:
            request_id: The request ID from submit

        Returns:
            Status response dict with 'status' field
        """
        url = self._queue_url(f"/requests/{request_id}/status")
        resp = requests.get(url, headers=self._headers(), timeout=API_TIMEOUT_SHORT)
        resp.raise_for_status()
        return resp.json()

    def get_result(self, request_id: str) -> dict:
        """
        Get job result (blocks until complete on server side).

        Args:
            request_id: The request ID from submit

        Returns:
            Result response dict
        """
        url = self._queue_url(f"/requests/{request_id}")
        resp = requests.get(url, headers=self._headers(), timeout=API_TIMEOUT_LONG)
        resp.raise_for_status()
        return resp.json()

    def run_sync(self, args: dict) -> dict:
        """
        Run model synchronously via fal.run (blocking).
        Fallback for models that don't support queue result endpoints.

        Args:
            args: Model input arguments

        Returns:
            Result response dict
        """
        url = f"{FAL_API_BASE}/{self.model_id}"
        resp = requests.post(url, json=args, headers=self._headers(), timeout=API_TIMEOUT_LONG)
        resp.raise_for_status()
        return resp.json()

    def cancel(self, request_id: str) -> dict:
        """
        Cancel a queued or running job.

        Args:
            request_id: The request ID from submit

        Returns:
            Cancellation response
        """
        url = self._queue_url(f"/requests/{request_id}/cancel")
        resp = requests.put(url, headers=self._headers(), timeout=API_TIMEOUT_SHORT)
        resp.raise_for_status()
        return resp.json()

    def find_recent_request(self, since_iso: str, limit: int = 5) -> str | None:
        """
        Search Platform API for a recent request to this model.

        Used to recover request_id when the submit response was lost
        due to a network error.

        Args:
            since_iso: ISO8601 timestamp (search from this time onward)
            limit: Max results to return

        Returns:
            request_id if a recent request is found, None otherwise
        """
        url = f"{FAL_PLATFORM_API_BASE}/v1/models/requests/by-endpoint"
        params = {
            "endpoint_id": self.model_id,
            "start": since_iso,
            "limit": limit,
            "sort_by": "ended_at",
        }
        try:
            resp = requests.get(
                url, params=params, headers=self._headers(), timeout=API_TIMEOUT_SHORT,
            )
            if resp.status_code != 200:
                logger.debug(f"Platform request search returned {resp.status_code}")
                return None
            data = resp.json()
            items = data.get("items", [])
            if items:
                request_id = items[0].get("request_id")
                if request_id:
                    logger.info(f"Recovered request_id from Platform API: {request_id}")
                    return request_id
        except Exception as e:
            logger.debug(f"Platform request search failed: {e}")
        return None

    def find_request_summary(self, request_id: str, limit: int = 20) -> dict | None:
        """
        Fetch metadata for a specific request_id from Platform API list endpoint.

        Returns:
            Matching item dict if found, otherwise None.
        """
        url = f"{FAL_PLATFORM_API_BASE}/v1/models/requests/by-endpoint"
        params = {
            "endpoint_id": self.model_id,
            "request_id": request_id,
            "limit": limit,
            "sort_by": "ended_at",
        }
        try:
            resp = requests.get(
                url,
                params=params,
                headers=self._headers(),
                timeout=API_TIMEOUT_SHORT,
            )
            if resp.status_code != 200:
                logger.debug(
                    f"Platform request summary returned {resp.status_code} for request_id={request_id}"
                )
                return None
            data = resp.json()
            items = data.get("items", [])
            for item in items:
                if isinstance(item, dict) and item.get("request_id") == request_id:
                    return item
        except Exception as e:
            logger.debug(f"Platform request summary lookup failed: {e}")
        return None


def extract_download_urls(result: dict, _depth: int = 0) -> list[str]:
    """
    Recursively extract all download URLs from result response.

    Traverses the entire response structure to find all URL strings,
    regardless of key names. Handles nested dicts, lists, and JSON strings.

    Filters out API/status endpoint URLs that should not be downloaded.
    """
    MAX_DEPTH = 10
    urls = []
    seen = set()

    excluded_patterns = [
        "queue.fal.run",
        "/requests/",
        "/status",
    ]

    def _is_downloadable_url(url: str) -> bool:
        for pattern in excluded_patterns:
            if pattern in url:
                return False
        if not _is_safe_download_url(url):
            return False
        return True

    def _extract(obj, depth=0):
        if depth > MAX_DEPTH:
            return
        if isinstance(obj, str):
            if obj.startswith(("http://", "https://")) and obj not in seen:
                if _is_downloadable_url(obj):
                    seen.add(obj)
                    urls.append(obj)
            elif obj.startswith("{") or obj.startswith("["):
                try:
                    parsed = json.loads(obj)
                    _extract(parsed, depth + 1)
                except json.JSONDecodeError:
                    pass
        elif isinstance(obj, list):
            for item in obj:
                _extract(item, depth + 1)
        elif isinstance(obj, dict):
            for value in obj.values():
                _extract(value, depth + 1)

    _extract(result)
    return urls


def extract_download_url(result: dict) -> str | None:
    """Extract first download URL from result response (backward compat)."""
    urls = extract_download_urls(result)
    return urls[0] if urls else None


def get_extension_from_content_type(content_type: str) -> str:
    """Extract file extension from Content-Type header."""
    if not content_type:
        return ""
    mime = content_type.split(";")[0].strip().lower()
    return CONTENT_TYPE_MAP.get(mime, "")


def get_extension_from_url(url: str) -> str:
    """Extract file extension from URL path."""
    path = urlparse(url).path
    if path:
        _, ext = os.path.splitext(path)
        if ext and len(ext) <= 5:
            return ext.lower()
    return ""


def get_filename_from_url(url: str) -> str:
    """Extract filename from URL path."""
    path = urlparse(url).path
    if path:
        filename = os.path.basename(path)
        if filename:
            return filename
    return ""


def get_unique_filepath(filepath: str) -> str:
    """Get unique filepath by adding suffix if file exists."""
    if not os.path.exists(filepath):
        return filepath

    base, ext = os.path.splitext(filepath)
    counter = 1
    while os.path.exists(f"{base}_{counter}{ext}"):
        counter += 1
    return f"{base}_{counter}{ext}"


def resolve_output_path(
    output_dir: str | None,
    output_file: str | None,
    auto_filename: str,
    avoid_overwrite: bool = True,
) -> str:
    """
    Resolve final output file path.

    Args:
        output_dir: Output directory (--output)
        output_file: Output file path (--output-file)
        auto_filename: Auto-generated filename
        avoid_overwrite: If True and output_file not specified, add suffix to avoid overwrite

    Returns:
        Resolved file path

    Raises:
        ValueError: If output_file attempts path traversal outside output_dir
    """
    if output_file:
        # Validate in all branches (including basename-only) to block symlink escape.
        base_dir = os.path.realpath(output_dir or ".")
        candidate = output_file if os.path.isabs(output_file) else os.path.join(base_dir, output_file)
        resolved = os.path.realpath(candidate)
        if not _is_within_base_dir(resolved, base_dir):
            raise ValueError(
                f"output_file must be within output_dir: {output_file!r} "
                f"resolves outside {output_dir!r}"
            )
        if resolved == base_dir:
            raise ValueError(f"output_file must resolve to a file path, got directory: {output_file!r}")
        filepath = resolved
    else:
        base_dir = output_dir or "./output"
        filepath = os.path.join(base_dir, auto_filename)
        if avoid_overwrite:
            filepath = get_unique_filepath(filepath)

    parent = os.path.dirname(filepath)
    if parent:
        os.makedirs(parent, exist_ok=True)

    return filepath


def generate_auto_filename(request_id: str | None, ext: str) -> str:
    """Generate auto filename with request_id and timestamp."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if request_id:
        safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in request_id[:32])
        return f"{safe_id}_{timestamp}{ext}"
    else:
        return f"output_{timestamp}{ext}"


def download_file(
    url: str,
    output_dir: str | None = None,
    output_file: str | None = None,
    headers: dict | None = None,
    request_id: str | None = None,
    auto_filename_mode: bool = False,
) -> str:
    """
    Download file from URL.

    Args:
        url: Download URL
        output_dir: Output directory (--output)
        output_file: Output file path (--output-file)
        headers: HTTP headers for download request
        request_id: Request ID for auto filename generation
        auto_filename_mode: If True, use {request_id}_{timestamp}.{ext} format

    Returns:
        Path to saved file
    """
    def _fetch_download_response(start_url: str) -> tuple[requests.Response, str]:
        current_url = start_url
        for redirect_count in range(MAX_DOWNLOAD_REDIRECTS + 1):
            if not _is_safe_download_url(current_url):
                raise ValueError(f"Unsafe download URL blocked: {current_url}")

            resp = _retry_on_network_error(
                lambda: requests.get(
                    current_url,
                    headers=headers,
                    stream=True,
                    timeout=API_TIMEOUT_LONG,
                    allow_redirects=False,
                )
            )

            if 300 <= resp.status_code < 400:
                location = resp.headers.get("Location")
                if not location:
                    resp.close()
                    raise ValueError(f"Redirect response missing Location header: {current_url}")
                next_url = urljoin(current_url, location)
                resp.close()

                if not _is_safe_download_url(next_url):
                    raise ValueError(f"Unsafe redirect URL blocked: {next_url}")
                if redirect_count >= MAX_DOWNLOAD_REDIRECTS:
                    raise ValueError(f"Too many redirects while downloading: {start_url}")

                logger.info(f"Following download redirect to {_mask_url_for_log(next_url)}")
                current_url = next_url
                continue

            return resp, current_url

        raise ValueError(f"Too many redirects while downloading: {start_url}")

    resp, final_url = _fetch_download_response(url)
    try:
        resp.raise_for_status()
        content_length = resp.headers.get("Content-Length")
        if content_length:
            declared_size = None
            try:
                declared_size = int(content_length)
            except ValueError:
                # Ignore invalid Content-Length header values.
                pass
            if declared_size is not None and declared_size > MAX_DOWNLOAD_BYTES:
                raise ValueError(
                    f"Download too large: {declared_size} bytes "
                    f"(limit: {MAX_DOWNLOAD_BYTES} bytes / 100MB)"
                )

        ext = ""
        if output_file:
            _, ext = os.path.splitext(output_file)

        if not ext:
            content_type = resp.headers.get("Content-Type", "")
            ext = get_extension_from_content_type(content_type)

        if not ext:
            ext = get_extension_from_url(final_url)

        if not ext:
            logger.warning("Could not detect file extension")

        if output_file:
            auto_filename = os.path.basename(output_file)
        elif auto_filename_mode:
            auto_filename = generate_auto_filename(request_id, ext)
        else:
            cd = resp.headers.get("Content-Disposition", "")
            if "filename=" in cd:
                auto_filename = _sanitize_filename(cd.split("filename=")[-1].strip('"\''))
            else:
                url_filename = get_filename_from_url(final_url)
                if url_filename:
                    auto_filename = _sanitize_filename(url_filename)
                else:
                    if request_id:
                        auto_filename = f"{request_id}{ext}"
                    else:
                        auto_filename = f"output{ext}"

        filepath = resolve_output_path(
            output_dir=output_dir,
            output_file=output_file,
            auto_filename=auto_filename,
            avoid_overwrite=(output_file is None),
        )

        total_bytes = 0
        try:
            with _safe_open_for_write(filepath, binary=True) as f:
                for chunk in resp.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > MAX_DOWNLOAD_BYTES:
                        raise ValueError(
                            f"Download exceeded limit while streaming: {total_bytes} bytes "
                            f"(limit: {MAX_DOWNLOAD_BYTES} bytes / 100MB)"
                        )
                    f.write(chunk)
        except Exception:
            try:
                if os.path.exists(filepath):
                    os.remove(filepath)
            except OSError:
                pass
            raise
    finally:
        resp.close()
    return filepath


def save_log_file(log_data: dict, filepath: str) -> str:
    """Save log data to JSON file."""
    parent = os.path.dirname(filepath)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _safe_open_for_write(filepath, binary=False) as f:
        json.dump(log_data, f, indent=2, ensure_ascii=False)
    return filepath


def save_logs(
    logs: dict,
    output_dir: str | None,
    saved_filepath: str | None,
    save_to_logs_dir: bool = False,
    save_inline: bool = False,
) -> list[str]:
    """
    Save request/response logs.

    Args:
        logs: Dict with keys like 'submit_request', 'submit_response', etc.
        output_dir: Output directory (--output)
        saved_filepath: Path to the downloaded file (for inline naming)
        save_to_logs_dir: Save to {output_dir}/logs/
        save_inline: Save alongside the downloaded file

    Returns:
        List of saved log file paths
    """
    saved_paths = []

    if save_to_logs_dir:
        logs_dir = os.path.join(output_dir or "./output", "logs")
        for log_name, log_data in logs.items():
            log_path = os.path.join(logs_dir, f"{log_name}.json")
            saved_paths.append(save_log_file(log_data, log_path))

    if save_inline and saved_filepath:
        base, _ = os.path.splitext(saved_filepath)
        for log_name, log_data in logs.items():
            log_path = f"{base}_{log_name}.json"
            saved_paths.append(save_log_file(log_data, log_path))

    return saved_paths


def _handle_poll_retry(
    error: Exception,
    retry_count: int,
    total_retry_count: int,
    consecutive_errors: int,
    poll_count: int,
    poll_retry_max: int,
    poll_interval: float,
    poll_retry_backoff: float,
    max_total_retries: int,
    max_consecutive_errors: int,
    error_label: str,
) -> tuple[int, int, int, float]:
    """
    Handle retry logic for poll errors (DRY: shared by HTTP and network errors).

    Returns:
        (retry_count, total_retry_count, consecutive_errors, wait_time)

    Raises:
        RuntimeError if max retries exceeded, or re-raises if not retryable.
    """
    retry_count += 1
    total_retry_count += 1
    consecutive_errors += 1

    if total_retry_count >= max_total_retries:
        raise RuntimeError(f"Max total retries ({max_total_retries}) exceeded") from error
    if consecutive_errors >= max_consecutive_errors:
        raise RuntimeError(f"Max consecutive errors ({max_consecutive_errors}) exceeded") from error

    if retry_count < poll_retry_max:
        wait_time = min(poll_interval * (poll_retry_backoff ** retry_count), 60.0)
        logger.info(f"Poll {poll_count} {error_label}, retry {retry_count}/{poll_retry_max} in {wait_time:.1f}s")
        return retry_count, total_retry_count, consecutive_errors, wait_time

    raise error


def _poll_until_complete(
    client: FalApiClient,
    request_id: str,
    poll_interval: float,
    max_polls: int,
    poll_retry_max: int,
    poll_retry_backoff: float,
) -> tuple[str, dict, int, int]:
    """
    Poll fal.ai job status until completion.

    Returns:
        (status, status_result, poll_count, total_retry_count)
    """
    RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
    MAX_TOTAL_RETRIES = poll_retry_max * max_polls
    MAX_CONSECUTIVE_ERRORS = poll_retry_max * 3

    status = "IN_QUEUE"
    poll_count = 0
    status_result = {}
    total_retry_count = 0
    consecutive_errors = 0
    last_logged_status = None

    while poll_count < max_polls:
        poll_count += 1
        retry_count = 0
        poll_succeeded = False

        while retry_count < poll_retry_max:
            try:
                status_resp = client.check_status(request_id)
                status = status_resp.get("status", "UNKNOWN")
                status_result = status_resp
                poll_succeeded = True
                consecutive_errors = 0
                break

            except requests.exceptions.HTTPError as e:
                status_code = e.response.status_code if e.response is not None else 0

                if status_code == 405:
                    logger.info("Status endpoint not supported (405), switching to result endpoint fallback...")
                    return STATUS_RESULT_ENDPOINT_ONLY, {}, poll_count, total_retry_count

                if status_code in RETRYABLE_STATUS_CODES:
                    retry_count, total_retry_count, consecutive_errors, wait_time = _handle_poll_retry(
                        e, retry_count, total_retry_count, consecutive_errors,
                        poll_count, poll_retry_max, poll_interval, poll_retry_backoff,
                        MAX_TOTAL_RETRIES, MAX_CONSECUTIVE_ERRORS, f"HTTP {status_code}",
                    )
                    time.sleep(wait_time)
                    continue
                raise

            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                retry_count, total_retry_count, consecutive_errors, wait_time = _handle_poll_retry(
                    e, retry_count, total_retry_count, consecutive_errors,
                    poll_count, poll_retry_max, poll_interval, poll_retry_backoff,
                    MAX_TOTAL_RETRIES, MAX_CONSECUTIVE_ERRORS, f"network error: {type(e).__name__}",
                )
                time.sleep(wait_time)
                continue

        if not poll_succeeded:
            raise RuntimeError(f"Poll {poll_count} failed after {retry_count} retries")

        # Only log status changes to reduce noise
        if status != last_logged_status:
            logger.info(f"Poll {poll_count}: {status}")
            last_logged_status = status
        else:
            logger.debug(f"Poll {poll_count}: {status}")

        if status == STATUS_COMPLETED:
            logger.info("Job completed!")
            break
        if status == STATUS_FAILED:
            raise RuntimeError(f"Job failed with status: {status}, details: {status_result}")

        time.sleep(poll_interval)
    else:
        raise TimeoutError(f"Job did not complete within {max_polls} polls")

    if total_retry_count > 0:
        logger.info(f"Total retries during polling: {total_retry_count}")

    return status, status_result, poll_count, total_retry_count


def _fetch_result(
    client: FalApiClient,
    request_id: str,
    status: str,
) -> dict:
    """
    Fetch job result.

    Safety rule:
    - If submit already succeeded, never fall back to sync API on 405 because that
      can trigger duplicate execution/billing.
    """
    if status == STATUS_RESULT_ENDPOINT_ONLY:
        logger.info("Using result endpoint directly (status endpoint unavailable)...")
        try:
            return client.get_result(request_id)
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code if e.response is not None else 0
            if status_code == 405:
                raise RuntimeError(
                    "Both status/result queue endpoints returned 405 after submit. "
                    "Refusing sync fallback to avoid duplicate execution/billing."
                ) from e
            raise

    try:
        return client.get_result(request_id)
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else 0
        if status_code == 405:
            raise RuntimeError(
                "Queue result endpoint returned 405 after submit. "
                "Refusing sync fallback to avoid duplicate execution/billing."
            ) from e
        raise


def _download_all(
    download_urls: list[str],
    output_dir: str | None,
    output_file: str | None,
    auto_filename: bool,
    request_id: str,
) -> list[str]:
    """Download all result files."""
    saved_paths = []
    for i, url in enumerate(download_urls):
        logger.info(f"Downloading ({i + 1}/{len(download_urls)}) {_mask_url_for_log(url)}")

        current_output_file = output_file
        if output_file and len(download_urls) > 1:
            base, ext = os.path.splitext(output_file)
            current_output_file = f"{base}_{i + 1}{ext}"

        saved_path = download_file(
            url=url,
            output_dir=output_dir,
            output_file=current_output_file,
            headers=None,
            request_id=request_id,
            auto_filename_mode=auto_filename,
        )
        saved_paths.append(saved_path)
        logger.info(f"Saved to: {saved_path}")

    return saved_paths


def run_fal_api_job(
    model_id: str,
    submit_args: dict,
    api_key: str | None = None,
    output_dir: str | None = "./output",
    output_file: str | None = None,
    auto_filename: bool = False,
    poll_interval: float = 5.0,
    max_polls: int = 120,
    poll_retry_max: int = 3,
    poll_retry_backoff: float = 2.0,
    save_logs_to_dir: bool = False,
    save_logs_inline: bool = False,
    sync_only: bool = False,
) -> dict:
    """
    Execute fal.ai API job: submit → poll status → get result → download.

    Args:
        model_id: fal.ai model ID (e.g., "fal-ai/flux/dev")
        submit_args: Arguments for the model
        api_key: fal.ai API key (defaults to FAL_KEY env var)
        output_dir: Output directory (--output)
        output_file: Output file path (--output-file)
        auto_filename: If True, use {request_id}_{timestamp}.{ext} format
        poll_interval: Seconds between status polls
        max_polls: Maximum number of poll attempts
        poll_retry_max: Maximum retries per poll on transient errors
        poll_retry_backoff: Backoff multiplier for retry wait time
        save_logs_to_dir: Save logs to {output_dir}/logs/
        save_logs_inline: Save logs alongside downloaded file
        sync_only: If True, skip queue submit/poll and call sync API directly

    Returns dict with:
        - request_id: Job ID
        - status: Final job status
        - download_urls: List of all download URLs found
        - saved_paths: List of all saved file paths
        - download_url: First download URL (backward compat)
        - saved_path: First saved file path (backward compat)
        - log_paths: List of log file paths (if logging enabled)
    """
    submit_args = _ensure_submit_args_object(submit_args)
    client = FalApiClient(model_id, api_key)

    logs = {}
    def timestamp_now():
        return datetime.now().isoformat()

    def _recover_request_id_after_submit_error(
        *,
        since_iso: str,
        attempts: int = 5,
        sleep_seconds: float = 2.0,
    ) -> str | None:
        """
        Try recovering request_id from Platform API for ambiguous submit outcomes.

        Retries briefly because request indexing can lag behind submit.
        """
        for attempt in range(1, attempts + 1):
            recovered_id = client.find_recent_request(since_iso=since_iso)
            if recovered_id:
                return recovered_id
            if attempt < attempts:
                time.sleep(sleep_seconds)
        return None

    def _run_sync_flow(status: str = STATUS_COMPLETED_VIA_SYNC) -> dict:
        logger.info(f"Running sync API for {model_id}...")
        result_resp = client.run_sync(submit_args)
        logs["result_response"] = {
            "timestamp": timestamp_now(),
            "response": _mask_urls_in_data(_mask_sensitive_data(result_resp)),
        }

        download_urls = extract_download_urls(result_resp)
        saved_paths = _download_all(
            download_urls,
            output_dir,
            output_file,
            auto_filename,
            "sync",
        ) if download_urls else []

        log_paths = []
        if save_logs_to_dir or save_logs_inline:
            log_paths = save_logs(
                logs=logs,
                output_dir=output_dir,
                saved_filepath=saved_paths[0] if saved_paths else None,
                save_to_logs_dir=save_logs_to_dir,
                save_inline=save_logs_inline,
            )

        result = {
            "request_id": "sync",
            "status": status,
            "result": result_resp,
            "download_urls": download_urls,
            "saved_paths": saved_paths,
            "download_url": download_urls[0] if download_urls else None,
            "saved_path": saved_paths[0] if saved_paths else None,
            "log_paths": log_paths,
        }
        if not download_urls:
            result["note"] = "No download URL found in sync result"
        return result

    # Step 1: Submit (or skip when sync-only mode is requested)
    # For ambiguous submit outcomes (timeout/network/405), recover request_id via Platform API.
    logger.info(f"Submitting to {model_id}...")
    logs["submit_request"] = {
        "timestamp": timestamp_now(),
        "model_id": model_id,
        "arguments": (
            _mask_urls_in_data(_mask_sensitive_data(submit_args))
            if save_logs_to_dir or save_logs_inline
            else submit_args
        ),
    }

    if sync_only:
        logger.info("sync_only enabled: skipping queue submit/poll flow")
        return _run_sync_flow()

    request_id = None
    submit_time_iso = datetime.utcnow().isoformat() + "Z"
    try:
        request_id = client.submit(submit_args)
    except (requests.ReadTimeout, requests.ConnectionError, requests.Timeout) as e:
        # POST may have been sent — attempt to recover request_id via Platform API.
        is_read_timeout = isinstance(e, requests.ReadTimeout)
        error_label = "Read timeout" if is_read_timeout else "Network error"
        logger.warning(f"{error_label} during submit: {e}")
        logger.info("Attempting to recover request_id from Platform API...")
        recovered_id = _recover_request_id_after_submit_error(since_iso=submit_time_iso)
        if recovered_id:
            logger.info(f"Recovery successful — continuing with request_id: {recovered_id}")
            request_id = recovered_id
        else:
            raise RuntimeError(
                f"{error_label} during job submission: {e}. "
                "Could not recover request_id from Platform API. "
                "The job may have been created on fal.ai. "
                "Check your fal.ai dashboard before retrying to avoid duplicate billing."
            ) from e
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else 0
        if status_code == 405:
            logger.warning("Submit returned 405. Attempting to recover request_id from Platform API...")
            recovered_id = _recover_request_id_after_submit_error(since_iso=submit_time_iso)
            if recovered_id:
                logger.info(f"Recovered request_id after submit 405: {recovered_id}")
                request_id = recovered_id
            else:
                raise RuntimeError(
                    "Submit returned 405 and no request_id could be recovered from Platform API. "
                    "Refusing sync fallback to avoid duplicate execution/billing. "
                    "Check fal.ai dashboard for potential in-flight jobs before retrying."
                ) from e
        else:
            raise

    logs["submit_response"] = {
        "timestamp": timestamp_now(),
        "model_id": model_id,
        "request_id": request_id,
    }
    logger.info(f"Request ID: {request_id}")

    # Step 2: Poll status
    logger.info("Polling status...")
    status, status_result, poll_count, total_retry_count = _poll_until_complete(
        client, request_id, poll_interval, max_polls, poll_retry_max, poll_retry_backoff,
    )

    logs["status_final"] = {
        "timestamp": timestamp_now(),
        "poll_count": poll_count,
        "total_retries": total_retry_count,
        "status": status,
    }

    # Step 3: Get result
    logger.info("Fetching result...")
    try:
        result_resp = _fetch_result(client, request_id, status)
    except RuntimeError as e:
        message = str(e)
        if "405 after submit" in message:
            summary = client.find_request_summary(request_id=request_id)
            if summary:
                note = (
                    "Request was submitted and recorded on fal.ai, but queue result endpoints "
                    "are unavailable (405) for this model/request. Avoid automatic retry to "
                    "prevent duplicate execution."
                )
                return {
                    "request_id": request_id,
                    "status": STATUS_RESULT_ENDPOINT_ONLY,
                    "platform_request": summary,
                    "note": note,
                    "log_paths": [],
                }
        raise
    logs["result_response"] = {
        "timestamp": timestamp_now(),
        "response": _mask_urls_in_data(_mask_sensitive_data(result_resp)),
    }

    # Extract all download URLs
    download_urls = extract_download_urls(result_resp)

    if not download_urls:
        download_urls = extract_download_urls(status_result)

    if not download_urls:
        log_paths = []
        if save_logs_to_dir or save_logs_inline:
            log_paths = save_logs(
                logs=logs,
                output_dir=output_dir,
                saved_filepath=None,
                save_to_logs_dir=save_logs_to_dir,
                save_inline=False,
            )
        return {
            "request_id": request_id,
            "status": status,
            "result": result_resp,
            "note": "No download URL found in result",
            "log_paths": log_paths,
        }

    # Step 4: Download all files
    saved_paths = _download_all(download_urls, output_dir, output_file, auto_filename, request_id)

    # Step 5: Save logs if requested
    log_paths = []
    if save_logs_to_dir or save_logs_inline:
        log_paths = save_logs(
            logs=logs,
            output_dir=output_dir,
            saved_filepath=saved_paths[0] if saved_paths else None,
            save_to_logs_dir=save_logs_to_dir,
            save_inline=save_logs_inline,
        )
        if log_paths:
            logger.info(f"Saved {len(log_paths)} log file(s)")

    return {
        "request_id": request_id,
        "status": status,
        "download_urls": download_urls,
        "saved_paths": saved_paths,
        "download_url": download_urls[0] if download_urls else None,
        "saved_path": saved_paths[0] if saved_paths else None,
        "log_paths": log_paths,
    }


def connect_to_daemon(socket_path: Path | None = None) -> socket.socket:
    """
    Connect to the queue daemon via Unix socket.

    Args:
        socket_path: Path to the daemon socket

    Returns:
        Connected socket

    Raises:
        QueueUnavailableError: If daemon is not running or connection fails
    """
    if socket_path is None:
        socket_path = DEFAULT_RUNTIME_DIR / DEFAULT_SOCKET_NAME

    if not socket_path.exists():
        raise QueueUnavailableError(
            f"Queue daemon not running (socket not found: {socket_path})\n"
            f"Start the daemon with: python queue_daemon.py --background"
        )

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(socket_path))
        return sock
    except ConnectionRefusedError:
        sock.close()
        raise QueueUnavailableError(
            f"Queue daemon not accepting connections (socket: {socket_path})\n"
            f"The daemon may have crashed. Restart with: python queue_daemon.py --background"
        )
    except OSError as e:
        sock.close()
        raise QueueUnavailableError(f"Failed to connect to queue daemon: {e}")


def submit_job_to_daemon(
    sock: socket.socket,
    model_id: str,
    submit_args: dict,
    api_key: str | None = None,
    poll_interval: float = 5.0,
    max_polls: int = 120,
    output_dir: str | None = None,
    output_file: str | None = None,
    auto_filename: bool = False,
    save_logs_to_dir: bool = False,
    save_logs_inline: bool = False,
) -> dict:
    """
    Submit a job to the queue daemon and wait for completion.

    Returns:
        Job result dict
    """
    if not QUEUE_PROTOCOL_AVAILABLE:
        raise QueueUnavailableError("Queue protocol module not available")

    job_id = str(uuid.uuid4())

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
    )

    logger.info(f"Submitting job {job_id[:8]}... to daemon")
    sync_send_message(sock, MessageType.SUBMIT_JOB, payload)

    response = sync_recv_message(sock)
    if not response:
        raise QueueJobError("Connection closed by daemon after submit attempt")

    if response.get("type") == MessageType.ERROR:
        raise QueueJobError(f"Daemon error: {response.get('error', 'Unknown error')}")

    if response.get("type") == MessageType.JOB_ACCEPTED:
        logger.info("Job accepted, waiting for completion...")
    else:
        raise QueueJobError(f"Unexpected daemon response: {response.get('type')}")

    while True:
        response = sync_recv_message(sock)
        if not response:
            raise QueueJobError("Connection closed by daemon while waiting for job completion")

        msg_type = response.get("type")

        if msg_type == MessageType.JOB_COMPLETED:
            logger.info("Job completed successfully")
            return response.get("result", {})

        elif msg_type == MessageType.JOB_FAILED:
            error = response.get("error", "Unknown error")
            raise QueueJobError(f"Job failed: {error}")

        elif msg_type == MessageType.ERROR:
            raise QueueJobError(f"Daemon error: {response.get('error', 'Unknown error')}")

        else:
            raise QueueJobError(f"Unexpected daemon message while waiting: {msg_type}")


def main():
    # Configure logging for CLI usage
    logging.basicConfig(
        level=logging.INFO,
        format="[%(levelname)s] %(message)s",
    )
    api_key_arg_enabled = _api_key_arg_enabled()

    queue_config = load_queue_config()
    default_poll_interval = queue_config.get("poll_interval", 5.0)
    default_job_timeout = queue_config.get("job_timeout", 600)
    default_max_polls = int(default_job_timeout / default_poll_interval)

    parser = argparse.ArgumentParser(
        description="Run fal.ai API job (prefers queue daemon)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Config loaded from queue_config.yaml:
  poll_interval: {default_poll_interval}s
  job_timeout: {default_job_timeout}s
  max_polls: {default_max_polls}

Download limit:
  max file size: 100MB per downloaded file

Examples:
  # Basic usage
  python fal_api_call.py --model-id fal-ai/flux/schnell \\
    --args '{{"prompt": "a cat in a garden"}}' --output ./results/

  # Auto filename with request_id and timestamp
  python fal_api_call.py --model-id fal-ai/flux/schnell \\
    --args '{{"prompt": "a cat"}}' --output ./results/ --auto-filename

  # Save logs
  python fal_api_call.py --model-id fal-ai/flux/schnell \\
    --args '{{"prompt": "a cat"}}' --save-logs
"""
    )
    parser.add_argument("--model-id", "-m", required=True, help="fal.ai model ID (e.g., fal-ai/flux/dev)")
    parser.add_argument("--args", "-a", help="Submit arguments as JSON string")
    parser.add_argument("--args-file", help="Submit arguments from JSON file")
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
    parser.add_argument("--output", "-o", default="./output", help="Output directory (default: ./output)")
    parser.add_argument("--output-file", "-O", help="Output file path (must stay under --output)")
    parser.add_argument("--auto-filename", action="store_true", help="Use {request_id}_{timestamp}.{ext} format")
    parser.add_argument("--poll-interval", type=float, default=default_poll_interval,
                        help=f"Poll interval in seconds (default: {default_poll_interval} from config)")
    parser.add_argument("--max-polls", type=int, default=default_max_polls,
                        help=f"Maximum poll attempts (default: {default_max_polls} from config)")
    parser.add_argument("--save-logs", action="store_true", help="Save logs to {output}/logs/")
    parser.add_argument("--save-logs-inline", action="store_true", help="Save logs alongside output file")
    parser.add_argument("--socket", help="Queue daemon socket path")
    parser.add_argument(
        "--no-queue",
        action="store_true",
        help="Skip queue daemon; call queue submit/status/result endpoints directly",
    )
    parser.add_argument(
        "--sync-only",
        action="store_true",
        help="Use fal.run sync API directly (skip queue submit/poll)",
    )

    args = parser.parse_args()
    if args.api_key and not api_key_arg_enabled:
        parser.error(
            "--api-key is disabled by default. Set FAL_KEY environment variable, "
            "or temporarily set FAL_ALLOW_API_KEY_ARG=1 if migration is not complete."
        )

    try:
        # Parse submit arguments
        submit_args = {}
        if args.args:
            submit_args = json.loads(args.args)
        elif args.args_file:
            with open(args.args_file, encoding='utf-8') as f:
                submit_args = json.load(f)
        submit_args = _ensure_submit_args_object(submit_args)

        if args.api_key:
            logger.warning(
                "--api-key is deprecated and may expose secrets via process list/history. "
                "Prefer FAL_KEY environment variable."
            )

        # Try queue daemon first (unless --no-queue)
        if not args.no_queue and not args.sync_only and QUEUE_PROTOCOL_AVAILABLE:
            socket_path = Path(args.socket) if args.socket else None
            try:
                sock = connect_to_daemon(socket_path)
            except QueueUnavailableError as e:
                logger.info(f"Queue daemon not available: {e}")
                logger.info("Falling back to direct API call")
            else:
                try:
                    result = submit_job_to_daemon(
                        sock=sock,
                        model_id=args.model_id,
                        submit_args=submit_args,
                        api_key=args.api_key,
                        poll_interval=args.poll_interval,
                        max_polls=args.max_polls,
                        output_dir=args.output,
                        output_file=args.output_file,
                        auto_filename=args.auto_filename,
                        save_logs_to_dir=args.save_logs,
                        save_logs_inline=args.save_logs_inline,
                    )
                    print("\n=== Result ===")
                    print(json.dumps(result, indent=2, ensure_ascii=False))
                    return
                except QueueJobError as e:
                    logger.error(f"Queue job failed after submit attempt: {e}")
                    logger.error("Not falling back to direct API to avoid duplicate execution.")
                    sys.exit(1)
                finally:
                    sock.close()

        # Direct API call (fallback or --no-queue)
        result = run_fal_api_job(
            model_id=args.model_id,
            submit_args=submit_args,
            api_key=args.api_key,
            output_dir=args.output,
            output_file=args.output_file,
            auto_filename=args.auto_filename,
            poll_interval=args.poll_interval,
            max_polls=args.max_polls,
            save_logs_to_dir=args.save_logs,
            save_logs_inline=args.save_logs_inline,
            sync_only=args.sync_only,
        )
        print("\n=== Result ===")
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON in --args/--args-file: {e}")
        sys.exit(2)
    except KeyboardInterrupt:
        print("\nInterrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        logger.error(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
