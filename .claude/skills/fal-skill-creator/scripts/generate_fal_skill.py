#!/usr/bin/env python3
"""
fal.ai Skill Generator
Generates Claude Code Skills from fal.ai model IDs using the Platform API.

Fetches OpenAPI 3.0 schemas from fal.ai Platform API, parses them,
and generates complete skill directories with SKILL.md, wrapper scripts,
and model configuration.
"""

import argparse
import errno
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from string import Template

try:
    import yaml
except ImportError:
    yaml = None

try:
    import requests
except ImportError:
    requests = None

# Force UTF-8 encoding
try:
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
except Exception as e:
    logging.debug(f"UTF-8 reconfigure failed: {e}")

logger = logging.getLogger("fal-skill-gen")

# fal.ai Platform API (v2: api.fal.ai, v1 legacy: fal.ai/api)
FAL_PLATFORM_API = "https://api.fal.ai/v1/models"
FAL_PLATFORM_API_LEGACY = "https://fal.ai/api/v1/models"
# Queue OpenAPI endpoint (fallback - always available, no auth required for schema)
FAL_QUEUE_OPENAPI = "https://fal.ai/api/openapi/queue/openapi.json"

# URL placeholder for generated examples (C2: never embed real user URLs)
EXAMPLE_URLS = {
    "video": "https://example.com/video.mp4",
    "image": "https://example.com/image.png",
    "audio": "https://example.com/audio.mp3",
    "file": "https://example.com/file",
}
SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MODEL_ID_SEGMENT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
MODEL_ID_PATTERN = re.compile(rf"^{MODEL_ID_SEGMENT_PATTERN}(/{MODEL_ID_SEGMENT_PATTERN})*$")
API_KEY_ARG_ENV = "FAL_ALLOW_API_KEY_ARG"
API_KEY_ARG_ENABLED_VALUES = ("1", "true", "yes", "on")
FRONTMATTER_DESCRIPTION_MAX = 360
UNTRUSTED_TEXT_MAX = 240
WRAPPER_TEMPLATE_PATH = Path(__file__).parent / "templates" / "fal_wrapper.py.tmpl"


def _api_key_arg_enabled() -> bool:
    """Return whether deprecated --api-key CLI arg is temporarily enabled."""
    return os.environ.get(API_KEY_ARG_ENV, "").strip().lower() in API_KEY_ARG_ENABLED_VALUES


def _validate_model_id(model_id: str) -> str:
    """Validate model_id format to prevent path/query injection and ambiguity."""
    if not MODEL_ID_PATTERN.fullmatch(model_id):
        raise ValueError(
            f"Invalid model_id format: {model_id!r}. "
            "Use slash-separated segments with letters/digits/._- (no empty, '.' or '..' segments)."
        )
    return model_id


def _normalize_line(text: str) -> str:
    """Normalize multiline/whitespace-heavy text to a single line."""
    return re.sub(r"\s+", " ", text or "").strip()


def _sanitize_untrusted_text(text: str, max_len: int = UNTRUSTED_TEXT_MAX) -> str:
    """Normalize untrusted remote text before embedding into generated artifacts."""
    if not isinstance(text, str):
        return ""
    cleaned = re.sub(r"[\x00-\x1F\x7F]", " ", text)
    cleaned = _normalize_line(cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _safe_write_text(path: Path, content: str, mode: int | None = None) -> None:
    """Write text without following symlinks to avoid link-based overwrite attacks."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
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

    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)

    if mode is not None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _ensure_safe_directory(path: Path) -> None:
    """Create a directory if needed; reject symlink/non-directory collisions."""
    if path.exists():
        if path.is_symlink():
            raise RuntimeError(f"Refusing to use symlink directory path: {path}")
        if not path.is_dir():
            raise RuntimeError(f"Expected directory but found file: {path}")
        return
    path.mkdir(parents=True, exist_ok=True)


def _compose_skill_description(model_name: str, description: str, model_id: str) -> str:
    """Build concise skill description for YAML frontmatter."""
    # Keep frontmatter trigger text deterministic and avoid embedding untrusted descriptions.
    _ = description
    subject = _sanitize_untrusted_text(model_name, max_len=80) or model_id
    summary = (
        f"fal.ai skill for {subject}. "
        f"Use when generating content with {model_id} via fal.ai REST Queue API."
    )

    if len(summary) > FRONTMATTER_DESCRIPTION_MAX:
        summary = summary[: FRONTMATTER_DESCRIPTION_MAX - 3].rstrip() + "..."
    return summary


def _yaml_inline_string(value: str) -> str:
    """Return a YAML-safe inline string."""
    return json.dumps(value, ensure_ascii=False)


def _build_frontmatter(skill_name: str, skill_description: str) -> str:
    """Build frontmatter with proper escaping for YAML scalar values."""
    return (
        "---\n"
        f"name: {_yaml_inline_string(skill_name)}\n"
        f"description: {_yaml_inline_string(skill_description)}\n"
        "---\n"
    )


def _fetch_from_platform_api(model_id: str, api_key: str | None = None) -> dict | None:
    """Try fetching model info + OpenAPI from Platform API (api.fal.ai)."""
    base_urls = [FAL_PLATFORM_API, FAL_PLATFORM_API_LEGACY]
    params = {"endpoint_id": model_id, "expand": "openapi-3.0"}
    headers = {}
    if api_key:
        headers["Authorization"] = f"Key {api_key}"

    for url in base_urls:
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if not data:
                continue
            # New API returns {"models": [...]}
            if isinstance(data, dict) and "models" in data:
                models = data["models"]
                if models:
                    return models[0]
            # Legacy API returns [...]
            if isinstance(data, list) and data:
                return data[0]
            if isinstance(data, dict) and "endpoint_id" in data:
                return data
        except requests.RequestException:
            continue
    return None


def _fetch_from_queue_openapi(model_id: str, api_key: str | None = None) -> dict | None:
    """
    Fetch OpenAPI 3.0 schema from Queue OpenAPI endpoint (fallback).

    This endpoint is always available and returns the full OpenAPI spec
    including input/output schemas via $ref in components/schemas.
    """
    params = {"endpoint_id": model_id}
    headers = {}
    if api_key:
        headers["Authorization"] = f"Key {api_key}"

    try:
        resp = requests.get(FAL_QUEUE_OPENAPI, params=params, headers=headers, timeout=30)
        resp.raise_for_status()
        spec = resp.json()
        if not spec or "paths" not in spec:
            return None

        # Extract metadata from x-fal-metadata
        meta = spec.get("info", {}).get("x-fal-metadata", {})

        # Build a model_info dict compatible with Platform API format
        model_info = {
            "endpoint_id": meta.get("endpointId", model_id),
            "name": spec.get("info", {}).get("title", "").replace("Queue OpenAPI for ", ""),
            "category": meta.get("category", ""),
            "description": spec.get("info", {}).get("description", ""),
            "openapi": spec,
        }
        # Copy metadata fields
        if meta.get("category"):
            model_info["category"] = meta["category"]

        return model_info
    except requests.RequestException:
        return None


def fetch_model_schema(model_id: str, api_key: str | None = None) -> dict:
    """
    Fetch model info and OpenAPI 3.0 schema from fal.ai.

    Tries Platform API first (api.fal.ai/v1/models), then falls back to
    Queue OpenAPI endpoint (fal.ai/api/openapi/queue/openapi.json).

    Args:
        model_id: fal.ai model ID (e.g., "fal-ai/flux/dev")
        api_key: Optional API key for authenticated requests

    Returns:
        dict with model info and OpenAPI spec
    """
    if requests is None:
        raise RuntimeError("'requests' module required. Install with: pip install requests")

    model_id = _validate_model_id(model_id)
    print(f"Fetching schema for {model_id}...")

    # Try Platform API first
    result = _fetch_from_platform_api(model_id, api_key)
    if result:
        print(f"  -> Found via Platform API")
        return result

    # Fallback: Queue OpenAPI endpoint
    print(f"  -> Platform API failed, trying Queue OpenAPI endpoint...")
    result = _fetch_from_queue_openapi(model_id, api_key)
    if result:
        print(f"  -> Found via Queue OpenAPI endpoint")
        return result

    raise RuntimeError(f"Could not fetch schema for {model_id} from any source")


def search_models(query: str, category: str | None = None, api_key: str | None = None) -> list[dict]:
    """
    Search for models on fal.ai Platform API.

    Tries new API (api.fal.ai, param: q) then legacy (fal.ai/api, param: q).

    Args:
        query: Search query string
        category: Optional category filter (e.g., "text-to-image")
        api_key: Optional API key

    Returns:
        List of model info dicts
    """
    if requests is None:
        print("Error: 'requests' module required. Install with: pip install requests", file=sys.stderr)
        sys.exit(1)

    headers = {}
    if api_key:
        headers["Authorization"] = f"Key {api_key}"

    # Both APIs use 'q' parameter (M2 fix)
    attempts = [
        (FAL_PLATFORM_API, {"q": query}),
        (FAL_PLATFORM_API_LEGACY, {"q": query}),
    ]

    for base_url, params in attempts:
        if category:
            params["category"] = category
        try:
            resp = requests.get(base_url, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and data:
                return data
            if isinstance(data, dict):
                models = data.get("models", data.get("results", []))
                if models:
                    return models
        except requests.RequestException:
            continue

    print(f"Error: Search failed on all API endpoints", file=sys.stderr)
    return []


def _resolve_ref(ref: str, root_spec: dict) -> dict:
    """Resolve a $ref pointer within an OpenAPI spec."""
    if not ref.startswith("#/"):
        return {}
    parts = ref[2:].split("/")
    current = root_spec
    for part in parts:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return {}
    return current if isinstance(current, dict) else {}


def _value_matches_schema_type(value, schema_type) -> bool:
    """Return True when a Python value is compatible with JSON schema type."""
    if isinstance(schema_type, list):
        return any(_value_matches_schema_type(value, t) for t in schema_type)
    if not schema_type:
        return True
    if schema_type == "null":
        return value is None
    if schema_type == "boolean":
        return isinstance(value, bool)
    if schema_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if schema_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if schema_type == "string":
        return isinstance(value, str)
    if schema_type == "array":
        return isinstance(value, list)
    if schema_type == "object":
        return isinstance(value, dict)
    return True


def _pick_union_primary_schema(resolved_options: list[dict], parent_schema: dict) -> tuple[int, dict]:
    """
    Pick a primary schema for oneOf/anyOf.

    Prefer a variant compatible with parent default value when available.
    """
    if not resolved_options:
        return -1, {}
    if "default" not in parent_schema:
        return 0, dict(resolved_options[0])

    default_value = parent_schema["default"]
    for idx, option in enumerate(resolved_options):
        if _value_matches_schema_type(default_value, option.get("type")):
            return idx, dict(option)

    return 0, dict(resolved_options[0])


def _resolve_schema(schema: dict, root_spec: dict, visited: set | None = None) -> dict:
    """
    Recursively resolve $ref, oneOf, anyOf, allOf in a schema.

    Args:
        schema: Schema dict to resolve
        root_spec: Root OpenAPI spec for $ref resolution
        visited: Set of visited $ref paths (circular reference detection)

    Returns:
        Resolved/flattened schema
    """
    if visited is None:
        visited = set()

    if not isinstance(schema, dict):
        return schema

    # Resolve $ref
    if "$ref" in schema:
        ref = schema["$ref"]
        if ref in visited:
            return {"type": "object", "description": "(circular reference)"}
        visited = visited | {ref}
        resolved = _resolve_ref(ref, root_spec)
        # Merge any siblings (description override, etc.)
        merged = _resolve_schema(resolved, root_spec, visited)
        for k, v in schema.items():
            if k != "$ref":
                merged[k] = v
        return merged

    result = {}

    # Handle allOf - merge all schemas
    if "allOf" in schema:
        for sub in schema["allOf"]:
            resolved_sub = _resolve_schema(sub, root_spec, visited)
            _merge_schemas(result, resolved_sub)
        # Copy non-allOf keys
        for k, v in schema.items():
            if k != "allOf":
                result[k] = v
        return result

    # Handle oneOf/anyOf - choose variant compatible with parent default when possible.
    for combo_key in ("oneOf", "anyOf"):
        if combo_key in schema:
            options = schema[combo_key]
            if options:
                resolved_options = [
                    _resolve_schema(opt, root_spec, visited)
                    for opt in options
                    if isinstance(opt, dict)
                ]
                if not resolved_options:
                    continue

                primary_index, resolved = _pick_union_primary_schema(resolved_options, schema)
                for k, v in schema.items():
                    if k != combo_key:
                        # Avoid introducing type/default conflicts from parent union wrapper.
                        if k == "default" and not _value_matches_schema_type(v, resolved.get("type")):
                            continue
                        resolved[k] = v
                # Preserve alternative count in description
                if len(resolved_options) > 1:
                    alt_types = []
                    for idx, opt_resolved in enumerate(resolved_options):
                        if idx == primary_index:
                            continue
                        alt_types.append(opt_resolved.get("title", opt_resolved.get("type", "variant")))
                    existing_desc = resolved.get("description", "")
                    alt_note = f" (also accepts: {', '.join(alt_types)})"
                    resolved["description"] = (existing_desc + alt_note) if existing_desc else alt_note.strip()
                return resolved

    # Recursively resolve properties
    result = dict(schema)
    if "properties" in result:
        resolved_props = {}
        for pname, pspec in result["properties"].items():
            resolved_props[pname] = _resolve_schema(pspec, root_spec, visited)
        result["properties"] = resolved_props

    # Resolve items in arrays
    if "items" in result and isinstance(result["items"], dict):
        result["items"] = _resolve_schema(result["items"], root_spec, visited)

    # Resolve additionalProperties
    if "additionalProperties" in result and isinstance(result["additionalProperties"], dict):
        result["additionalProperties"] = _resolve_schema(result["additionalProperties"], root_spec, visited)

    return result


def _merge_schemas(target: dict, source: dict) -> None:
    """Merge source schema into target (for allOf)."""
    for k, v in source.items():
        if k == "properties":
            target.setdefault("properties", {}).update(v)
        elif k == "required":
            existing = target.get("required", [])
            if not isinstance(existing, list):
                existing = []
            if not isinstance(v, list):
                continue
            target["required"] = existing + [item for item in v if item not in existing]
        elif k not in target:
            target[k] = v


def _is_queue_status_schema(schema: dict) -> bool:
    """Check if a resolved schema looks like a QueueStatus (not actual output)."""
    props = schema.get("properties", {})
    return "status" in props and "request_id" in props and len(props) <= 8


def _is_queue_result_path(path: str) -> bool:
    """Return True for queue result endpoints (not /status or /cancel)."""
    normalized = path.rstrip("/")
    return "/requests/{" in normalized and not normalized.endswith(("/status", "/cancel"))


def _select_submit_post_operation(spec: dict, paths: dict) -> tuple[str | None, dict]:
    """Select the most likely submit POST endpoint when multiple POSTs exist."""
    candidates: list[tuple[str, dict]] = []
    for path, methods in paths.items():
        if isinstance(methods, dict) and "post" in methods and isinstance(methods["post"], dict):
            candidates.append((path, methods["post"]))

    if not candidates:
        return None, {}

    metadata = spec.get("info", {}).get("x-fal-metadata", {})
    endpoint_id = (metadata.get("endpointId") or "").strip("/")
    expected_path = f"/{endpoint_id}" if endpoint_id else ""

    def _score(item: tuple[str, dict]) -> tuple[int, int, int, str]:
        path = item[0]
        normalized = path.rstrip("/")
        exact_match = bool(expected_path) and normalized == expected_path.rstrip("/")
        is_control_path = "/requests/" in normalized or normalized.endswith(("/status", "/cancel"))
        return (
            0 if exact_match else 1,
            0 if not is_control_path else 1,
            len(path),
            path,
        )

    candidates.sort(key=_score)
    selected_path, selected_post = candidates[0]
    logger.debug(f"Selected submit endpoint: {selected_path}")
    return selected_path, selected_post


def parse_openapi_schema(spec: dict) -> tuple[dict, dict]:
    """
    Parse OpenAPI 3.0 spec to extract input and output schemas.

    Handles both Platform API specs (POST returns actual output) and
    Queue OpenAPI specs (POST returns QueueStatus, GET /requests/{id} returns output).

    Args:
        spec: OpenAPI 3.0 spec dict

    Returns:
        Tuple of (input_schema, output_schema)
    """
    input_schema = {}
    output_schema = {}

    paths = spec.get("paths", {})
    submit_path, submit_post = _select_submit_post_operation(spec, paths)
    if submit_post:
        # Input from requestBody
        req_body = submit_post.get("requestBody", {})
        content = req_body.get("content", {})
        json_content = content.get("application/json", {})
        raw_input = json_content.get("schema", {})
        input_schema = _resolve_schema(raw_input, spec)

        # Output from 200 response
        responses = submit_post.get("responses", {})
        resp_200 = responses.get("200", responses.get("201", {}))
        resp_content = resp_200.get("content", {})
        json_resp = resp_content.get("application/json", {})
        raw_output = json_resp.get("schema", {})
        output_schema = _resolve_schema(raw_output, spec)
        if submit_path:
            logger.debug(f"Parsed submit endpoint schema from: {submit_path}")

    # Queue OpenAPI: POST returns QueueStatus, not actual output.
    # Look for GET /requests/{id} endpoint for the real output schema.
    if _is_queue_status_schema(output_schema):
        for path, methods in paths.items():
            if _is_queue_result_path(path):
                if "get" in methods:
                    get_method = methods["get"]
                    responses = get_method.get("responses", {})
                    resp_200 = responses.get("200", {})
                    resp_content = resp_200.get("content", {})
                    json_resp = resp_content.get("application/json", {})
                    raw_output = json_resp.get("schema", {})
                    resolved = _resolve_schema(raw_output, spec)
                    if not _is_queue_status_schema(resolved):
                        output_schema = resolved
                        break

    return input_schema, output_schema


def detect_media_type(input_schema: dict) -> tuple[str | None, str | None]:
    """
    Detect what type of media upload is needed from input schema properties.

    Returns:
        (media_type, actual_param_name) - e.g. ("audio", "voice_url")
    """
    properties = input_schema.get("properties", {})
    for pname in properties.keys():
        pname_lower = pname.lower()
        # Check description for audio hints (e.g. voice_url is audio, not video)
        pdesc = (properties[pname].get("description", "") or "").lower()
        if ("audio" in pname_lower or "voice" in pname_lower or "audio" in pdesc or "voice" in pdesc) and "url" in pname_lower:
            return "audio", pname
        if "video" in pname_lower and "url" in pname_lower:
            return "video", pname
        if "image" in pname_lower and "url" in pname_lower:
            return "image", pname
        if any(kw in pname_lower for kw in ["file_url", "input_url", "media_url", "source_url"]):
            return "file", pname

    # Second pass: check for URL-type properties by description or format
    for pname, pspec in properties.items():
        desc = (pspec.get("description", "") or "").lower()
        fmt = (pspec.get("format", "") or "").lower()
        if fmt == "uri" or "url" in desc:
            pname_lower = pname.lower()
            if "video" in pname_lower or "video" in desc:
                return "video", pname
            if "image" in pname_lower or "image" in desc:
                return "image", pname
            if "audio" in pname_lower or "audio" in desc:
                return "audio", pname
    return None, None


def _get_model_meta(model_info: dict, key: str, default: str = "") -> str:
    """
    Get metadata from model_info, supporting both old and new API formats.

    Old format: {"endpoint_id": ..., "name": ..., "category": ..., "description": ...}
    New format: {"endpoint_id": ..., "metadata": {"display_name": ..., "category": ..., "description": ...}}
    Queue fallback: {"endpoint_id": ..., "name": ..., "category": ..., "openapi": {...}}
    """
    # Direct key (old format / queue fallback)
    if key in model_info and key != "metadata":
        return model_info[key]
    # New API format: metadata.display_name, metadata.category, etc.
    meta = model_info.get("metadata", {})
    if key == "name":
        return meta.get("display_name", meta.get("name", default))
    return meta.get(key, default)


def _model_id_to_skill_name(model_id: str) -> str:
    """Convert model ID to skill directory name."""
    # M6: Compress consecutive hyphens
    name = re.sub(r"[^a-z0-9-]", "-", model_id.lower()).strip("-")
    name = re.sub(r"-{2,}", "-", name)
    if len(name) > 64:
        name = name[:64].rstrip("-")
    return name or "fal-ai-model"


def _validate_skill_name(skill_name: str) -> str:
    """Validate custom/generated skill name for safety and portability."""
    if not SKILL_NAME_PATTERN.fullmatch(skill_name):
        raise ValueError(
            f"Invalid skill name: {skill_name!r}. "
            "Use lowercase letters, digits, and hyphens only (1-64 chars)."
        )
    return skill_name


def _resolve_skill_dir(output_dir: str, skill_name: str) -> Path:
    """Resolve and validate final skill directory stays within output_dir."""
    output_root = Path(output_dir).resolve()
    skill_dir = (output_root / skill_name).resolve()
    try:
        skill_dir.relative_to(output_root)
    except ValueError as e:
        raise ValueError(
            f"Resolved skill path escapes output directory: {skill_dir} (base: {output_root})"
        ) from e
    return skill_dir


def _assert_no_symlinked_scripts(scripts_dir: Path, expected_names: list[str]) -> None:
    """Ensure generated shared scripts are regular files (no symlinks)."""
    bad = []
    for name in expected_names:
        path = scripts_dir / name
        if path.is_symlink():
            bad.append(name)
    if bad:
        raise RuntimeError(
            "Public mode requires standalone script copies, but symlinks remain: "
            + ", ".join(sorted(bad))
        )


def _assert_no_symlinks_in_tree(root_dir: Path) -> None:
    """Ensure no symlinks exist anywhere under root_dir."""
    bad: list[str] = []
    for current, dirnames, filenames in os.walk(root_dir, topdown=True, followlinks=False):
        current_path = Path(current)
        for name in dirnames:
            candidate = current_path / name
            if candidate.is_symlink():
                bad.append(str(candidate.relative_to(root_dir)))
        for name in filenames:
            candidate = current_path / name
            if candidate.is_symlink():
                bad.append(str(candidate.relative_to(root_dir)))
    if bad:
        raise RuntimeError(
            "Public mode requires symlink-free output, but symlinks remain: "
            + ", ".join(sorted(bad))
        )


def _remove_python_cache_artifacts(root_dir: Path) -> None:
    """Remove Python cache artifacts from generated skill tree for release hygiene."""
    for cache_dir in root_dir.rglob("__pycache__"):
        if cache_dir.is_dir() and not cache_dir.is_symlink():
            shutil.rmtree(cache_dir, ignore_errors=True)

    for pattern in ("*.pyc", "*.pyo"):
        for cache_file in root_dir.rglob(pattern):
            try:
                if cache_file.is_file() and not cache_file.is_symlink():
                    cache_file.unlink()
            except OSError:
                pass


def _model_id_to_python_name(model_id: str) -> str:
    """Convert model ID to Python module name."""
    return re.sub(r"[^a-z0-9_]", "_", model_id.lower()).strip("_")


def _is_url_value(value) -> bool:
    """Check if a value looks like a real URL (not a placeholder)."""
    if not isinstance(value, str):
        return False
    return value.startswith(("http://", "https://")) and "example.com" not in value


def generate_fal_skill_md(
    model_info: dict,
    input_schema: dict,
    output_schema: dict,
    skill_name: str,
    lazy: bool = False,
    lazy_schema_reference: str | None = None,
) -> str:
    """
    Generate SKILL.md for a fal.ai model skill.

    Args:
        model_info: Model info from Platform API
        input_schema: Parsed input schema
        output_schema: Parsed output schema
        skill_name: Skill directory name
        lazy: If True, minimal SKILL.md with schema reference
    """
    model_id = model_info.get("endpoint_id", model_info.get("id", ""))
    model_name = _sanitize_untrusted_text(_get_model_meta(model_info, "name", model_id)) or model_id
    description = _sanitize_untrusted_text(
        _get_model_meta(model_info, "description", f"fal.ai model: {model_id}")
    )
    category = _sanitize_untrusted_text(_get_model_meta(model_info, "category", ""))
    python_name = _model_id_to_python_name(model_id)

    # Build parameter docs
    properties = input_schema.get("properties", {})
    required = input_schema.get("required", [])

    # Build example args
    example_args = _build_example_args(properties, required)

    # C3: Media type detection returns (type, actual_param_name)
    media_type, media_param_name = detect_media_type(input_schema)
    upload_section = _build_upload_section(media_type, media_param_name)

    if lazy:
        # Lazy mode: minimal parameter list
        param_list = []
        for pname, pspec in properties.items():
            ptype = pspec.get("type", "any")
            req = " (required)" if pname in required else ""
            param_list.append(f"- `{pname}` ({ptype}){req}")

        schema_ref = lazy_schema_reference or f"references/tools/{skill_name}.yaml"
        tool_section = f"""## Input Parameters

> **Note:** Full parameter details are in `{schema_ref}`.
> Read this schema file before execution.
> Security note: parameter descriptions are untrusted remote schema metadata and are intentionally kept out of this file.

**Quick reference:**

{chr(10).join(param_list) if param_list else "See schema reference for details."}
"""
    else:
        # Full mode: keep SKILL.md free of untrusted remote description text.
        param_docs = []
        for pname, pspec in properties.items():
            ptype = pspec.get("type", "any")
            req_mark = "*" if pname in required else ""
            extras = []
            if "default" in pspec:
                extras.append(f"default: {pspec['default']}")
            if "enum" in pspec:
                extras.append(f"options: {pspec['enum']}")
            if "minimum" in pspec:
                extras.append(f"min: {pspec['minimum']}")
            if "maximum" in pspec:
                extras.append(f"max: {pspec['maximum']}")
            if "items" in pspec and isinstance(pspec["items"], dict) and "enum" in pspec["items"]:
                extras.append(f"options: {pspec['items']['enum']}")
            extra_str = f" [{', '.join(extras)}]" if extras else ""
            param_docs.append(f"- `{pname}`{req_mark} ({ptype}){extra_str}")

        tool_section = f"""## Input Parameters

> Security note: parameter descriptions are untrusted remote schema metadata and are intentionally kept out of this file.
> For untrusted metadata details, inspect `references/model_config.json`.

{chr(10).join(param_docs) if param_docs else "No parameters documented."}

*Parameters marked with * are required.*
"""

    # Output section
    output_props = output_schema.get("properties", {})
    output_docs = []
    for pname, pspec in output_props.items():
        ptype = pspec.get("type", "any")
        output_docs.append(f"- `{pname}` ({ptype})")

    output_section = ""
    if output_docs:
        output_section = f"""## Output Format

{chr(10).join(output_docs)}
"""

    skill_description = _compose_skill_description(model_name, description, model_id)
    frontmatter = _build_frontmatter(skill_name, skill_description)

    skill_md = f"""{frontmatter}

# {skill_name}

fal.ai integration for **{model_name}** (`{model_id}`).

{f"Category: {category}" if category else ""}
> Untrusted model metadata is stored in `references/model_config.json`.

## Authentication

Requires `FAL_KEY` environment variable:

```bash
export FAL_KEY="your-fal-api-key"
```

## Quick Start

> **Run from project root.** Relative paths resolve from the current working directory.

```bash
python .claude/skills/{skill_name}/scripts/{python_name}.py \\
  --args '{example_args}' \\
  --output ./output
```

Or use fal_api_call.py directly:

```bash
python .claude/skills/{skill_name}/scripts/fal_api_call.py \\
  --model-id {model_id} \\
  --args '{example_args}' \\
  --output ./output
```

## CLI Options

| Option | Short | Description | Default |
|--------|-------|-------------|---------|
| `--args` | `-a` | Submit arguments (JSON string) | - |
| `--args-file` | | Load arguments from JSON file | - |
| `--api-key` | `-k` | DEPRECATED; disabled by default (set `FAL_ALLOW_API_KEY_ARG=1` for temporary compatibility) | `FAL_KEY` env |
| `--output` | `-o` | Output directory | `./output` |
| `--output-file` | `-O` | Output file path (must stay under `--output`) | auto |
| `--auto-filename` | | Use `{{request_id}}_{{timestamp}}.{{ext}}` format | off |
| `--poll-interval` | | Seconds between status polls | `queue_config.yaml` |
| `--max-polls` | | Maximum poll attempts | computed |
| `--save-logs` | | Save logs to `{{output}}/logs/` | off |
| `--save-logs-inline` | | Save logs alongside output file | off |
| `--no-queue` | | Skip queue daemon and force sync-only direct API | off |
| `--sync-only` | | Use fal.run sync API for execution (queue manager still used unless `--no-queue`) | off |

Download size limit: 100MB per file.
{upload_section}
{tool_section}
{output_section}
## Queue Daemon

Start the bundled queue daemon with:

```bash
python .claude/skills/{skill_name}/scripts/queue_daemon.py --background
```

`queue_config.yaml` can enable `sync_only: true` to keep queue manager control while each queued job uses fal.run sync API.

Runtime scope:
- Queue runtime dir is isolated per skill/model (`~/.cache/fal-queue/<skill>__<model>__v2`).
- Parallelism/rate-limit controls therefore apply per generated skill-model daemon.
- Stale daemons are restarted automatically when local scripts/config are newer.

## fal.ai Queue API Flow

```
1. SUBMIT    -> POST queue.fal.run/{model_id} -> Get request_id
2. STATUS    -> GET .../requests/{{id}}/status -> Wait for COMPLETED
3. RESULT    -> GET .../requests/{{id}} -> Get output URLs
4. DOWNLOAD  -> Save files locally
```

Status values: `IN_QUEUE`, `IN_PROGRESS`, `COMPLETED`, `FAILED`

Recovery behavior:
- If submit returns timeout/network error or HTTP 405, the runtime attempts to recover `request_id` from Platform API metadata and continue.
- If queue result endpoints return 405 after submit, automatic sync fallback is blocked to avoid duplicate execution/billing.
- When request metadata is found but result endpoint stays unavailable, response may return `status=RESULT_ENDPOINT_ONLY` with `platform_request`.
"""

    if lazy:
        skill_md += f"""
## References

- Full Parameter Spec: `{schema_ref}`
- Model Config: `references/model_config.json`
"""

    return skill_md


def _build_example_args(properties: dict, required: list) -> str:
    """Build example JSON args from schema."""
    example = {}
    # Use required params first
    for pname in required:
        pspec = properties.get(pname, {})
        example[pname] = _get_example_value(pname, pspec)

    # If no required params, use first few properties
    if not example:
        for pname, pspec in list(properties.items())[:3]:
            example[pname] = _get_example_value(pname, pspec)

    return json.dumps(example) if example else '{"prompt": "your input here"}'


def _extract_from_examples_field(examples):
    """Extract one example value from OpenAPI examples field variants."""
    if isinstance(examples, list):
        if not examples:
            return None
        first = examples[0]
        if isinstance(first, dict) and "value" in first:
            return first["value"]
        return first

    if isinstance(examples, dict):
        if not examples:
            return None
        first = next(iter(examples.values()))
        if isinstance(first, dict):
            if "value" in first:
                return first["value"]
            if "externalValue" in first:
                return first["externalValue"]
        return first

    return None


def _get_example_value(pname: str, pspec: dict):
    """Get example value for a parameter."""
    # Check for explicit example/default
    # C2: Never use real URLs from defaults/examples - replace with placeholders
    if "default" in pspec:
        val = pspec["default"]
        if _is_url_value(val):
            return _get_url_placeholder(pname)
        return val
    if "example" in pspec:
        val = pspec["example"]
        if _is_url_value(val):
            return _get_url_placeholder(pname)
        return val
    if "examples" in pspec and pspec["examples"]:
        val = _extract_from_examples_field(pspec["examples"])
        if val is None:
            return _get_url_placeholder(pname) or _get_type_placeholder(pname, pspec)
        if _is_url_value(val):
            return _get_url_placeholder(pname)
        return val

    return _get_url_placeholder(pname) or _get_type_placeholder(pname, pspec)


def _get_url_placeholder(pname: str) -> str | None:
    """Get URL placeholder based on parameter name."""
    pname_lower = pname.lower()
    if "video" in pname_lower and "url" in pname_lower:
        return EXAMPLE_URLS["video"]
    if "image" in pname_lower and "url" in pname_lower:
        return EXAMPLE_URLS["image"]
    if ("audio" in pname_lower or "voice" in pname_lower) and "url" in pname_lower:
        return EXAMPLE_URLS["audio"]
    if "url" in pname_lower:
        return EXAMPLE_URLS["file"]
    if "prompt" in pname_lower:
        return None  # Not a URL
    return None


def _get_type_placeholder(pname: str, pspec: dict):
    """Get type-based placeholder value."""
    ptype = pspec.get("type", "string")
    pname_lower = pname.lower()

    if "prompt" in pname_lower:
        return "your prompt here"

    if ptype in ("number", "integer"):
        return pspec.get("minimum", 1)
    if ptype == "boolean":
        return True
    if ptype == "array":
        return []
    if ptype == "object":
        return {}

    return "your input here"


def _build_upload_section(media_type: str | None, actual_param_name: str | None = None) -> str:
    """Build file upload documentation section."""
    if not media_type:
        return ""

    configs = {
        "video": ("Video Upload", "mp4"),
        "image": ("Image Upload", "png"),
        "audio": ("Audio Upload", "mp3"),
        "file": ("File Upload", "dat"),
    }

    title, ext = configs.get(media_type, configs["file"])
    # C3: Use actual parameter name from schema instead of generic one
    param_name = actual_param_name or f"{media_type}_url"

    return f"""
## {title}

Upload local files to get URLs using `fal_client`:

```bash
python -c "import fal_client; url=fal_client.upload_file(r'/path/to/file.{ext}'); print(f'URL: {{url}}')"

# Android (Termux)
python -c "import fal_client; url=fal_client.upload_file('/storage/emulated/0/Download/file.{ext}'); print(f'URL: {{url}}')"
```

The returned URL can be used in the `{param_name}` parameter.
"""


def generate_fal_wrapper_script(
    model_id: str,
    input_schema: dict,
    skill_name: str,
) -> str:
    """
    Generate wrapper script for a fal.ai model.

    The wrapper pre-configures MODEL_ID and uses queue manager with fallback.
    """
    python_name = _model_id_to_python_name(model_id)
    properties = input_schema.get("properties", {})
    required = input_schema.get("required", [])
    example_args = _build_example_args(properties, required)

    try:
        template_text = WRAPPER_TEMPLATE_PATH.read_text(encoding="utf-8")
    except OSError as e:
        raise RuntimeError(f"Wrapper template not found/readable: {WRAPPER_TEMPLATE_PATH}") from e

    template = Template(template_text)
    return template.substitute(
        skill_name=skill_name,
        model_id=model_id,
        python_name=python_name,
        example_args=example_args,
    )


def generate_model_config(model_id: str, model_info: dict) -> dict:
    """Generate model_config.json for a skill."""
    return {
        "model_id": model_id,
        "name": _sanitize_untrusted_text(_get_model_meta(model_info, "name", model_id)),
        "category": _sanitize_untrusted_text(_get_model_meta(model_info, "category", "")),
        "description": _sanitize_untrusted_text(_get_model_meta(model_info, "description", "")),
    }


def generate_agents_openai_yaml(skill_name: str, model_name: str, model_id: str) -> str:
    """Generate agents/openai.yaml metadata for skill list UI."""
    display_name = _sanitize_untrusted_text(model_name, max_len=80) or model_id
    short_description = f"Run {model_id} via fal.ai queue safely"
    if len(short_description) > 64:
        short_description = short_description[:61].rstrip() + "..."
    default_prompt = (
        f"Use ${skill_name} to run {model_id} with my JSON args and save outputs."
    )
    return (
        "interface:\n"
        f"  display_name: {json.dumps(display_name, ensure_ascii=False)}\n"
        f"  short_description: {json.dumps(short_description, ensure_ascii=False)}\n"
        f"  default_prompt: {json.dumps(default_prompt, ensure_ascii=False)}\n"
    )


def convert_schema_to_yaml_dict(
    input_schema: dict,
    output_schema: dict,
    model_id: str,
    skill_name: str,
) -> dict:
    """
    Convert input/output schemas to a compact YAML-friendly dict.

    Includes _usage section with execution examples.
    """
    python_name = _model_id_to_python_name(model_id)
    properties = input_schema.get("properties", {})
    required = input_schema.get("required", [])
    example_args = _build_example_args(properties, required)

    result = {}

    # Usage section
    result["_usage"] = {
        "description": f"How to execute {model_id} (run from project root)",
        "bash": (
            f"python .claude/skills/{skill_name}/scripts/fal_api_call.py \\\n"
            f"  --model-id {model_id} \\\n"
            f"  --args '{example_args}' \\\n"
            f"  --output ./output"
        ),
        "wrapper": f"python .claude/skills/{skill_name}/scripts/{python_name}.py --args '{example_args}'",
        "options": {
            "--model-id, -m": "fal.ai model ID",
            "--args, -a": "Submit arguments (JSON string)",
            "--args-file": "Load arguments from JSON file",
            "--output, -o": "Output directory (default: ./output)",
            "--output-file, -O": "Output file path (allows overwrite)",
            "--auto-filename": "{request_id}_{timestamp}.{ext} format",
            "--poll-interval": "Polling interval seconds",
            "--max-polls": "Maximum poll attempts",
            "--save-logs": "Save logs to {output}/logs/",
            "--save-logs-inline": "Output alongside log save",
            "--no-queue": "Skip queue daemon and force sync-only direct API",
            "--sync-only": "Use fal.run sync API for execution (queue manager still used unless --no-queue)",
        },
    }

    # Input parameters
    result["input"] = {
        "required": required,
        "parameters": {},
    }
    for pname, pspec in properties.items():
        param = {
            "type": pspec.get("type", "any"),
            "description": _sanitize_untrusted_text(pspec.get("description", "")),
        }
        # Passthrough all extra schema fields
        for key, value in pspec.items():
            if key not in ("type", "description"):
                param[key] = value
        result["input"]["parameters"][pname] = param

    # Output schema
    output_props = output_schema.get("properties", {})
    if output_props:
        result["output"] = {}
        for pname, pspec in output_props.items():
            result["output"][pname] = {
                "type": pspec.get("type", "any"),
                "description": _sanitize_untrusted_text(pspec.get("description", "")),
            }

    return result


def _load_queue_config(skill_dir: Path | None = None) -> dict:
    """Load queue_config.yaml for defaults."""
    defaults = {"poll_interval": 5.0, "max_polls": 120}

    search_paths = []
    if skill_dir:
        search_paths.append(skill_dir / "queue_config.yaml")

    script_dir = Path(__file__).parent
    search_paths.extend([
        script_dir.parent / "queue_config.yaml",
        script_dir.parent.parent / "fal-skill-creator" / "queue_config.yaml",
    ])

    for path in search_paths:
        if path.exists():
            try:
                with open(path, encoding='utf-8') as f:
                    if path.suffix in (".yaml", ".yml"):
                        if yaml is None:
                            continue
                        config = yaml.safe_load(f)
                    else:
                        config = json.load(f)
                if config:
                    poll_interval = config.get("poll_interval", defaults["poll_interval"])
                    job_timeout = config.get("job_timeout", 600)
                    max_polls = int(job_timeout / poll_interval) if poll_interval > 0 else defaults["max_polls"]
                    return {"poll_interval": poll_interval, "max_polls": max_polls}
            except (OSError, ValueError, json.JSONDecodeError):
                continue

    return defaults


def get_default_output_dir() -> str:
    """Get default output directory (.claude/skills relative to cwd or script location)."""
    cwd_skills = Path.cwd() / ".claude" / "skills"
    if cwd_skills.parent.exists():
        return str(cwd_skills)

    script_skills = Path(__file__).parent.parent.parent
    if script_skills.name == "skills" and script_skills.parent.name == ".claude":
        return str(script_skills)

    return str(cwd_skills)


def generate_fal_skill(
    model_id: str,
    output_dir: str,
    skill_name: str | None = None,
    lazy: bool = False,
    api_key: str | None = None,
    standalone: bool = False,
    public_mode: bool = False,
) -> str:
    """
    Generate a complete fal.ai skill from model ID.

    Args:
        model_id: fal.ai model ID (e.g., "fal-ai/flux/dev")
        output_dir: Output directory for generated skill
        skill_name: Custom skill name (auto-generated if not specified)
        lazy: If True, generate minimal SKILL.md
        api_key: Optional API key for Platform API
        standalone: If True, copy shared scripts instead of symlinking them
        public_mode: If True, force standalone scripts and validate no symlinks

    Returns:
        Path to generated skill directory
    """
    model_id = _validate_model_id(model_id)

    # Determine and validate skill name first to fail fast on invalid input.
    if not skill_name:
        skill_name = _model_id_to_skill_name(model_id)
    skill_name = _validate_skill_name(skill_name)

    # Step 1: Fetch schema from Platform API
    model_info = fetch_model_schema(model_id, api_key)

    # Extract OpenAPI spec
    openapi_spec = model_info.get("openapi", model_info.get("openapi-3.0", {}))

    if not openapi_spec:
        print(f"Warning: No OpenAPI spec found for {model_id}, generating minimal skill", file=sys.stderr)
        input_schema = {"type": "object", "properties": {}, "required": []}
        output_schema = {"type": "object", "properties": {}}
    else:
        # Step 2: Parse OpenAPI
        input_schema, output_schema = parse_openapi_schema(openapi_spec)

    python_name = _model_id_to_python_name(model_id)

    skill_dir = _resolve_skill_dir(output_dir, skill_name)
    scripts_dir = skill_dir / "scripts"
    references_dir = skill_dir / "references"
    agents_dir = skill_dir / "agents"
    effective_standalone = standalone or public_mode

    # Step 3: Create directories
    _ensure_safe_directory(skill_dir)
    _ensure_safe_directory(scripts_dir)
    _ensure_safe_directory(references_dir)
    _ensure_safe_directory(agents_dir)

    lazy_schema_reference = None
    lazy_schema_filename = None
    if lazy:
        lazy_schema_filename = f"{skill_name}.yaml" if yaml is not None else f"{skill_name}.json"
        lazy_schema_reference = f"references/tools/{lazy_schema_filename}"

    # Step 4: Generate SKILL.md
    skill_md = generate_fal_skill_md(
        model_info,
        input_schema,
        output_schema,
        skill_name,
        lazy,
        lazy_schema_reference=lazy_schema_reference,
    )
    _safe_write_text(skill_dir / "SKILL.md", skill_md)

    # Step 5: Create shared script links (default) or copies (--standalone).
    src_dir = Path(__file__).parent
    shared_script_names = ["fal_api_call.py", "queue_client.py", "queue_protocol.py", "queue_daemon.py"]
    shared_script_mode = "copy" if effective_standalone else "symlink"
    for script_name in shared_script_names:
        src = src_dir / script_name
        dst = scripts_dir / script_name
        if src.exists():
            # Remove existing file/link
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            if effective_standalone:
                _safe_write_text(dst, src.read_text(encoding="utf-8"), mode=(src.stat().st_mode & 0o777))
            else:
                try:
                    # Create relative symlink
                    rel_path = os.path.relpath(src, scripts_dir)
                    dst.symlink_to(rel_path)
                except (OSError, NotImplementedError):
                    # Fallback: copy file (Windows or restricted filesystems)
                    _safe_write_text(dst, src.read_text(encoding="utf-8"))
                    shared_script_mode = "copy"

    if public_mode:
        _assert_no_symlinked_scripts(scripts_dir, shared_script_names)

    # Step 6: Generate wrapper script
    wrapper = generate_fal_wrapper_script(model_id, input_schema, skill_name)
    wrapper_path = scripts_dir / f"{python_name}.py"
    _safe_write_text(wrapper_path, wrapper, mode=0o700)

    # Step 7: Generate model_config.json
    model_config = generate_model_config(model_id, model_info)
    _safe_write_text(
        references_dir / "model_config.json",
        json.dumps(model_config, indent=2, ensure_ascii=False),
    )

    # Step 8: Generate agents/openai.yaml
    model_name = _sanitize_untrusted_text(_get_model_meta(model_info, "name", model_id)) or model_id
    agents_yaml = generate_agents_openai_yaml(skill_name, model_name, model_id)
    _safe_write_text(agents_dir / "openai.yaml", agents_yaml)

    # Step 8: Lazy mode - generate YAML
    if lazy:
        tools_dir = references_dir / "tools"
        _ensure_safe_directory(tools_dir)

        yaml_data = convert_schema_to_yaml_dict(input_schema, output_schema, model_id, skill_name)
        assert lazy_schema_filename is not None

        if yaml is None:
            print("Warning: pyyaml not installed, falling back to JSON format", file=sys.stderr)
            _safe_write_text(
                tools_dir / lazy_schema_filename,
                json.dumps(yaml_data, indent=2, ensure_ascii=False),
            )
        else:
            yaml_content = yaml.dump(yaml_data, allow_unicode=True, default_flow_style=False, sort_keys=False)
            _safe_write_text(tools_dir / lazy_schema_filename, yaml_content)

    # Step 9: Copy queue_config.yaml
    queue_config_template = Path(__file__).parent.parent / "queue_config.yaml"
    if queue_config_template.exists():
        _safe_write_text(
            skill_dir / "queue_config.yaml",
            queue_config_template.read_text(encoding="utf-8"),
        )

    if public_mode:
        _remove_python_cache_artifacts(skill_dir)
        _assert_no_symlinks_in_tree(skill_dir)

    # Print summary
    print(f"\n[OK] Skill generated{' (lazy mode)' if lazy else ''}: {skill_dir}")
    print(f"  {skill_dir}/")
    print(f"  ├── SKILL.md")
    print(f"  ├── queue_config.yaml")
    print(f"  ├── agents/")
    print(f"  │   └── openai.yaml")
    print(f"  ├── scripts/")
    print(f"  │   ├── fal_api_call.py -> ({shared_script_mode})")
    print(f"  │   ├── queue_client.py -> ({shared_script_mode})")
    print(f"  │   ├── queue_protocol.py -> ({shared_script_mode})")
    print(f"  │   ├── queue_daemon.py -> ({shared_script_mode})")
    print(f"  │   └── {python_name}.py")
    print(f"  └── references/")
    print(f"      ├── model_config.json")
    if lazy:
        print(f"      └── tools/")
        print(f"          └── {lazy_schema_filename}")

    return str(skill_dir)


def main():
    default_output = get_default_output_dir()
    api_key_arg_enabled = _api_key_arg_enabled()
    parser = argparse.ArgumentParser(
        description="Generate fal.ai Skill from model ID",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Generate skill for a single model
  python generate_fal_skill.py --model-id fal-ai/flux/dev

  # Generate skill in lazy mode
  python generate_fal_skill.py --model-id fal-ai/flux/dev --lazy

  # Generate standalone skill (copy shared scripts instead of symlinks)
  python generate_fal_skill.py --model-id fal-ai/flux/dev --standalone

  # Generate public-ready skill (standalone + symlink safety checks)
  python generate_fal_skill.py --model-id fal-ai/flux/dev --public

  # Generate skills for multiple models
  python generate_fal_skill.py --model-id fal-ai/flux/dev --model-id fal-ai/flux/schnell

  # Search for models
  python generate_fal_skill.py --search "flux" --category "text-to-image"

  # Specify output directory
  python generate_fal_skill.py --model-id fal-ai/flux/dev -o ./custom/path
"""
    )
    parser.add_argument("--model-id", "-m", action="append", dest="model_ids",
                        help="fal.ai model ID (can specify multiple)")
    parser.add_argument("--search", "-s", help="Search for models by query")
    parser.add_argument("--category", "-c", help="Filter search by category")
    parser.add_argument("--output", "-o", default=default_output,
                        help=f"Output directory (default: {default_output})")
    parser.add_argument("--name", "-n", help="Custom skill name (single model only)")
    parser.add_argument("--lazy", "-l", action="store_true",
                        help="Generate minimal SKILL.md (details in YAML)")
    parser.add_argument("--standalone", action="store_true",
                        help="Copy shared scripts into each generated skill (no symlinks)")
    parser.add_argument("--public", action="store_true",
                        help="Public-ready mode: implies --standalone and validates no symlinks remain")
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

    args = parser.parse_args()
    if args.api_key and not api_key_arg_enabled:
        parser.error(
            "--api-key is disabled by default. Set FAL_KEY environment variable, "
            "or temporarily set FAL_ALLOW_API_KEY_ARG=1 if migration is not complete."
        )
    api_key = args.api_key or os.environ.get("FAL_KEY")

    if args.api_key:
        logger.warning(
            "--api-key is deprecated and may expose secrets via process list/history. "
            "Prefer FAL_KEY environment variable."
        )

    # Search mode
    if args.search:
        print(f"Searching for: {args.search}" + (f" (category: {args.category})" if args.category else ""))
        results = search_models(args.search, args.category, api_key)
        if not results:
            print("No models found.")
            sys.exit(1)

        print(f"\nFound {len(results)} model(s):\n")
        for model in results:
            mid_raw = model.get("endpoint_id", model.get("id", "?"))
            mid = _sanitize_untrusted_text(str(mid_raw), max_len=120) or "?"
            name = _sanitize_untrusted_text(_get_model_meta(model, "name", ""), max_len=120)
            cat = _sanitize_untrusted_text(_get_model_meta(model, "category", ""), max_len=80)
            desc = _sanitize_untrusted_text(_get_model_meta(model, "description", ""), max_len=80)
            print(f"  {mid}")
            if name:
                print(f"    Name: {name}")
            if cat:
                print(f"    Category: {cat}")
            if desc:
                print(f"    Description: {desc}")
            print()
        sys.exit(0)

    # Generation mode
    if not args.model_ids:
        parser.print_help()
        print("\nError: --model-id or --search required", file=sys.stderr)
        sys.exit(1)

    if args.name and len(args.model_ids) > 1:
        print("Error: --name only supported for single model", file=sys.stderr)
        sys.exit(1)

    failures: list[tuple[str, int, str]] = []

    for model_id in args.model_ids:
        print(f"\n--- Generating skill for: {model_id} ---")
        try:
            generate_fal_skill(
                model_id=model_id,
                output_dir=args.output,
                skill_name=args.name,
                lazy=args.lazy,
                api_key=api_key,
                standalone=args.standalone,
                public_mode=args.public,
            )
        except ValueError as e:
            failures.append((model_id, 2, str(e)))
            print(f"Error generating {model_id}: {e}", file=sys.stderr)
        except Exception as e:
            failures.append((model_id, 1, str(e)))
            print(f"Error generating {model_id}: {e}", file=sys.stderr)

    if failures:
        print("\nGeneration completed with error(s):", file=sys.stderr)
        for model_id, _, message in failures:
            print(f"  - {model_id}: {message}", file=sys.stderr)
        exit_code = 2 if any(code == 2 for _, code, _ in failures) else 1
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
