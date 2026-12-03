"""Train, backtest and store per-game projections for every recent player.

A run that fails its checks is stored as ``rejected`` without projections and
fails the workflow; the app keeps reading the last current run.
"""

import argparse
import logging
import os
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import pandas as pd
from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import Session

from chiron.config import get_settings
from chiron.db.models import DataQualityCheck, PlayerProjection, ProjectionRun
from chiron.ingestion.sdv_domain import record_chunks
from chiron.ingestion.utils import annotate, update_pipeline_metadata
from chiron.ingestion.validation import ERROR, ValidationReport
from chiron.projections.features import (
    HORIZON,
    STATS,
    add_targets,
    build_features,
    load_game_logs,
    projection_features,
    season_weight,
)
from chiron.projections.model import MODEL_VERSION, fit_models, project, run_backtest

logger = logging.getLogger(__name__)

PIPELINE = "projections"
DATASET = "projections"
MIN_PLAYERS = 50
# Player rows are kept this long; run rows (methods, backtest) are kept for good.
RETENTION_DAYS = 30
# Per-game ceilings well above any real NBA average.
MAX_PER_GAME = {"minutes": 48, "points": 50, "rebounds": 25, "assists": 20}


def check_projections(projected: pd.DataFrame) -> ValidationReport:
    report = ValidationReport()
    report.add(
        DATASET,
        "players_projected",
        len(projected) >= MIN_PLAYERS,
        ERROR,
        f"only {len(projected)} players projected (need {MIN_PLAYERS})"
        if len(projected) < MIN_PLAYERS
        else "",
        players=len(projected),
    )
    missing = [s for s in STATS if projected[s].isna().any()]
    report.add(
        DATASET,
        "no_missing_values",
        not missing,
        ERROR,
        f"missing values in {missing}" if missing else "",
    )
    negative = [s for s in STATS if (projected[s] < 0).any()]
    too_high = [s for s, cap in MAX_PER_GAME.items() if (projected[s] > cap).any()]
    report.add(
        DATASET,
        "plausible_values",
        not negative and not too_high,
        ERROR,
        f"negative: {negative}; above per-game ceiling: {too_high}" if negative or too_high else "",
    )
    return report


def _inputs(features: pd.DataFrame) -> list[dict]:
    weight = season_weight(features)
    rows = []
    for i, (_, row) in enumerate(features.iterrows()):
        stats = {
            s: {
                "season_avg": _round(row[f"{s}_season"]),
                "prev_season_avg": _round(row[f"{s}_prev"]),
                "last5_avg": _round(row[f"{s}_l5"]),
                "baseline": _round(row[f"{s}_base"]),
            }
            for s in STATS
        }
        rows.append({"season_weight": _round(weight.iloc[i]), "stats": stats})
    return rows


def _round(value) -> float | None:
    return None if pd.isna(value) else round(float(value), 3)


def build_projections(
    session: Session, as_of: date, season: str
) -> tuple[pd.DataFrame, dict, dict]:
    """Projections for each player, the method per stat, and the backtest summary."""
    start = time.monotonic()
    logs = load_game_logs(session)
    if logs.empty:
        raise RuntimeError("No player game stats loaded; run chiron-load-sdv first")
    logger.info("Loaded %d player games in %.1fs", len(logs), time.monotonic() - start)

    start = time.monotonic()
    history = add_targets(build_features(logs), logs)
    logger.info("Built features for %d rows in %.1fs", len(history), time.monotonic() - start)

    start = time.monotonic()
    backtest = run_backtest(history)
    logger.info("Backtest done in %.1fs: %s", time.monotonic() - start, backtest.methods)

    start = time.monotonic()
    models = fit_models(history, backtest.methods)
    logger.info("Trained %d models in %.1fs", len(models), time.monotonic() - start)

    start = time.monotonic()
    features = projection_features(logs, as_of, season)
    features = features.dropna(subset=[f"{s}_base" for s in STATS]).reset_index(drop=True)
    projected = project(features, models)
    logger.info(
        "Projected %d players as of %s in %.1fs", len(features), as_of, time.monotonic() - start
    )
    projected.insert(0, "player_id", features["player_id"].astype(int))
    projected["games_season"] = features["games_season"].astype(int)
    projected["games_prev_season"] = features["games_prev"].astype(int)
    projected["last_game_date"] = pd.to_datetime(features["last_game_date"]).dt.date
    projected["inputs"] = _inputs(features)
    return projected, backtest.methods, backtest.to_dict()


def store_run(
    session: Session,
    run_id: str,
    as_of: date,
    season: str,
    projected: pd.DataFrame,
    methods: dict,
    backtest: dict,
    report: ValidationReport,
) -> ProjectionRun:
    start = time.monotonic()
    status = "completed" if report.ok else "rejected"
    logger.info("Storing projection run (%s, %d players)", status, len(projected))
    run = ProjectionRun(
        run_id=run_id,
        as_of_date=as_of,
        season=season,
        model_version=MODEL_VERSION,
        horizon_games=HORIZON,
        status=status,
        is_current=False,
        methods=methods,
        backtest=backtest,
        details={"players": len(projected)},
    )
    session.add(run)
    session.flush()
    if report.ok:
        session.execute(update(ProjectionRun).values(is_current=False))
        run.is_current = True
        for records in record_chunks(projected, projection_run_id=run.id):
            session.execute(insert(PlayerProjection), records)
    for r in report.results:
        session.add(
            DataQualityCheck(
                run_id=run_id,
                dataset=r.dataset,
                check_name=r.check,
                severity=r.severity,
                passed=r.passed,
                detail=(r.detail or None) and r.detail[:1024],
                metrics=r.metrics or None,
            )
        )
    session.commit()
    logger.info("Stored projection run %s in %.1fs", run.id, time.monotonic() - start)
    return run


def prune_projections(session: Session, as_of: date) -> int:
    """Delete player rows of runs older than RETENTION_DAYS, never the current run's.

    Returns how many runs were pruned. Their ``projection_runs`` rows stay, with
    ``details["pruned"]`` set, so backtest history survives.
    """
    cutoff = as_of - timedelta(days=RETENTION_DAYS)
    old = select(ProjectionRun.id).where(
        ProjectionRun.as_of_date < cutoff, ~ProjectionRun.is_current
    )
    stale = session.scalars(
        select(ProjectionRun).where(
            ProjectionRun.id.in_(
                select(PlayerProjection.projection_run_id)
                .where(PlayerProjection.projection_run_id.in_(old))
                .distinct()
            )
        )
    ).all()
    if not stale:
        return 0
    ids = [r.id for r in stale]
    session.execute(delete(PlayerProjection).where(PlayerProjection.projection_run_id.in_(ids)))
    for r in stale:
        r.details = {**(r.details or {}), "pruned": True}
    session.commit()
    logger.info("Pruned player projections of %d runs before %s", len(ids), cutoff)
    return len(ids)


def run_projections(session: Session, run_id: str, as_of: date, season: str) -> ProjectionRun:
    projected, methods, backtest = build_projections(session, as_of, season)
    report = check_projections(projected)
    run = store_run(session, run_id, as_of, season, projected, methods, backtest, report)
    for f in report.failures:
        annotate("error", f"{f.dataset}.{f.check}: {f.detail}")
    pruned = prune_projections(session, as_of)
    update_pipeline_metadata(
        session,
        pipeline_name=PIPELINE,
        status=run.status,
        details={
            "run_id": run_id,
            "projection_run_id": run.id,
            "players": len(projected),
            "methods": methods,
            "pruned_runs": pruned,
        },
        success=report.ok,
    )
    return run


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="Train, backtest and store projections")
    parser.add_argument("--as-of", type=date.fromisoformat, default=None, help="YYYY-MM-DD")
    args = parser.parse_args()

    from chiron.db.session import get_session_factory

    season = get_settings().nba_season
    as_of = args.as_of or datetime.now(timezone.utc).date()
    run_id = os.environ.get("GITHUB_RUN_ID") or uuid.uuid4().hex
    session = get_session_factory()()
    try:
        run = run_projections(session, run_id, as_of, season)
        # Read before close: the metadata commit expires run, and a closed
        # session can't reload it.
        status, projection_run_id, players = run.status, run.id, run.details["players"]
    finally:
        session.close()
    if status != "completed":
        sys.exit(1)
    logger.info("Stored projection run %s for %s players", projection_run_id, players)


if __name__ == "__main__":
    main()
