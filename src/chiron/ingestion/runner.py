import argparse
import logging
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select

from chiron.config import get_settings
from chiron.db.models import PlayerGameStat
from chiron.db.session import get_session_factory
from chiron.ingestion.sdv_domain import sync_domain
from chiron.ingestion.sdv_loader import load_from_raw_dir, report_load
from chiron.ingestion.sdv_source import fetch_sources, seasons_to_fetch

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def run_ingestion() -> dict:
    """Download, validate and load the sportsdataverse files, then rebuild Chiron's tables.

    The same steps as ``chiron-fetch-sdv`` followed by ``chiron-load-sdv``, for local runs.
    """
    settings = get_settings()
    seasons = seasons_to_fetch(settings.nba_season)
    run_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    raw_dir = Path(settings.raw_data_dir) / run_date
    run_id = os.environ.get("GITHUB_RUN_ID") or uuid.uuid4().hex

    fetch_sources(seasons, raw_dir, token=settings.github_token or None)
    session = get_session_factory()()
    try:
        results = load_from_raw_dir(session, raw_dir, run_id)
        rejected = report_load(session, results, run_id, raw_dir)
        synced = sync_domain(session)
        stats = session.scalar(select(func.count()).select_from(PlayerGameStat))
    finally:
        session.close()
    return {
        "seasons": seasons,
        "synced": {season: result for season, result in synced.items()},
        "stats": stats,
        "errors": len(rejected),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Chiron sportsdataverse ingestion")
    parser.parse_args()
    result = run_ingestion()
    logger.info("Ingestion complete: %s", result)
    if result["errors"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
