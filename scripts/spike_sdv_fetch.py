"""Spike: can a GitHub-hosted runner download and verify the sportsdataverse NBA files?

Downloads the current and previous season files, checks each against its published
size and sha256, and reports how old each upstream file is. Prints a JSON summary
and, on GitHub Actions, writes a markdown table to the job summary.

Exit code 1 if any file is missing or fails verification.
"""

import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from chiron.ingestion.sdv_source import fetch_sources, seasons_to_fetch

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _age_hours(updated_at: datetime | None) -> float | None:
    if updated_at is None:
        return None
    return round((datetime.now(timezone.utc) - updated_at).total_seconds() / 3600, 1)


def _write_step_summary(results: list[dict], error: str | None) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        "## sportsdataverse data-source spike",
        "",
        "| File | Bytes | sha256 verified | Upstream age (h) |",
        "|---|---|---|---|",
    ]
    for r in results:
        lines.append(f"| {r['file']} | {r['bytes']} | {r['verified']} | {r['age_hours']} |")
    if error:
        lines += ["", f"**Failed:** {error}"]
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    seasons = seasons_to_fetch()
    token = os.environ.get("GITHUB_TOKEN") or None
    started = time.monotonic()
    results: list[dict] = []
    error = None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            files = fetch_sources(seasons, Path(tmp), token=token)
            results = [
                {
                    "file": f"{f.asset.tag}/{f.asset.name}",
                    "bytes": f.size,
                    "verified": f.digest_verified,
                    "age_hours": _age_hours(f.asset.updated_at),
                }
                for f in files
            ]
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]

    summary = {
        "seasons": seasons,
        "seconds": round(time.monotonic() - started, 1),
        "results": results,
        "error": error,
    }
    print(json.dumps(summary, indent=2))
    _write_step_summary(results, error)
    if error or not all(r["verified"] for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
