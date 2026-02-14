#!/usr/bin/env python3
"""Fetch and display fal.ai model list from the Platform API."""

import argparse
import json
import logging
import subprocess
import sys
import time
from collections import defaultdict

logger = logging.getLogger(__name__)

API_BASE = "https://api.fal.ai/v1/models"
PAGE_LIMIT_DEFAULT = 500
PAGE_LIMIT_SEARCH = 100
RATE_LIMIT_WAIT = 5


def fetch_page(url: str) -> dict:
    """Fetch a single page from the API using curl."""
    result = subprocess.run(
        ["curl", "-sL", url],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"curl failed (exit {result.returncode}): {result.stderr}")
    data = json.loads(result.stdout)
    if "error" in data:
        raise RuntimeError(f"API error: {data['error']} - {data.get('message', '')}")
    return data


def fetch_all_models(query: str | None = None, category: str | None = None) -> list[dict]:
    """Fetch all models with pagination."""
    all_models: list[dict] = []
    cursor = None
    limit = PAGE_LIMIT_SEARCH if query else PAGE_LIMIT_DEFAULT

    while True:
        params = [f"limit={limit}"]
        if query:
            params.append(f"q={query}")
        if cursor:
            params.append(f"cursor={cursor}")
        url = f"{API_BASE}?{'&'.join(params)}"

        for attempt in range(3):
            try:
                data = fetch_page(url)
                break
            except RuntimeError as e:
                if "Rate limit" in str(e) or "429" in str(e):
                    logger.warning("Rate limited, waiting %ds...", RATE_LIMIT_WAIT)
                    time.sleep(RATE_LIMIT_WAIT)
                    continue
                raise
        else:
            raise RuntimeError("Failed after 3 attempts (rate limit)")

        models = data.get("models", [])
        all_models.extend(models)
        logger.info("Fetched %d models (total: %d)", len(models), len(all_models))

        if not data.get("has_more") or not data.get("next_cursor"):
            break
        cursor = data["next_cursor"]
        time.sleep(1)

    if category:
        cat_lower = category.lower()
        all_models = [
            m for m in all_models
            if m.get("metadata", {}).get("category", "").lower() == cat_lower
        ]

    return all_models


def format_table(models: list[dict]) -> str:
    """Format models as an aligned table."""
    lines = []
    for m in sorted(models, key=lambda x: x["endpoint_id"]):
        eid = m["endpoint_id"]
        meta = m.get("metadata", {})
        cat = meta.get("category", "?")
        name = meta.get("display_name", "")
        lines.append(f"{eid:60s} [{cat:20s}] {name}")
    return "\n".join(lines)


def format_grouped(models: list[dict]) -> str:
    """Format models grouped by category."""
    by_cat: dict[str, list[str]] = defaultdict(list)
    for m in models:
        meta = m.get("metadata", {})
        cat = meta.get("category", "unknown")
        by_cat[cat].append(m["endpoint_id"])

    lines = []
    for cat in sorted(by_cat.keys()):
        ids = sorted(by_cat[cat])
        lines.append(f"--- {cat} ({len(ids)}) ---")
        for eid in ids:
            lines.append(f"  {eid}")
        lines.append("")
    return "\n".join(lines)


def format_ids(models: list[dict]) -> str:
    """Format as plain endpoint_id list."""
    return "\n".join(sorted(m["endpoint_id"] for m in models))


def format_json(models: list[dict]) -> str:
    """Format as JSON array of endpoint_ids."""
    ids = sorted(m["endpoint_id"] for m in models)
    return json.dumps(ids, indent=2)


def format_detail_json(models: list[dict]) -> str:
    """Format as full JSON with metadata."""
    items = []
    for m in sorted(models, key=lambda x: x["endpoint_id"]):
        meta = m.get("metadata", {})
        items.append({
            "endpoint_id": m["endpoint_id"],
            "display_name": meta.get("display_name", ""),
            "category": meta.get("category", ""),
            "description": meta.get("description", ""),
            "status": meta.get("status", ""),
        })
    return json.dumps(items, indent=2, ensure_ascii=False)


FORMATTERS = {
    "table": format_table,
    "grouped": format_grouped,
    "ids": format_ids,
    "json": format_json,
    "detail": format_detail_json,
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch fal.ai model list")
    parser.add_argument("-q", "--query", help="Search query (e.g. 'kling', 'flux')")
    parser.add_argument("-c", "--category", help="Filter by category (e.g. 'text-to-image')")
    parser.add_argument(
        "-f", "--format",
        choices=FORMATTERS.keys(),
        default="grouped",
        help="Output format (default: grouped)",
    )
    parser.add_argument("-o", "--output", help="Save output to file")
    parser.add_argument("--categories", action="store_true", help="List available categories only")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    models = fetch_all_models(query=args.query, category=args.category)

    if args.categories:
        cats: dict[str, int] = defaultdict(int)
        for m in models:
            cat = m.get("metadata", {}).get("category", "unknown")
            cats[cat] += 1
        output = "\n".join(f"{cat:25s} {count:>4d}" for cat, count in sorted(cats.items()))
        total = sum(cats.values())
        output += f"\n{'─' * 30}\n{'Total':25s} {total:>4d}"
    else:
        formatter = FORMATTERS[args.format]
        output = f"Total: {len(models)} models\n\n{formatter(models)}"

    if args.output:
        with open(args.output, "w") as f:
            f.write(output + "\n")
        print(f"Saved to {args.output}")
    else:
        print(output)


if __name__ == "__main__":
    main()
