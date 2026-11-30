"""Freshness and completeness checks against the schedule, run after each load.

The schedule says which games should have box scores by now; these checks fail the
run when Chiron's tables are missing any of them or when upstream has stopped
publishing during the season. Out of season (no games scheduled in the last
``ACTIVE_WINDOW``) the freshness checks pass, so the daily run stays green.
"""

import argparse
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from chiron.config import get_settings, sdv_season
from chiron.db.models import (
    DataQualityCheck,
    Game,
    PlayerGameStat,
    SdvPlayerBox,
    SdvSchedule,
    SourceSnapshot,
)
from chiron.ingestion.utils import annotate, update_pipeline_metadata
from chiron.ingestion.validation import ERROR, WARNING, ValidationReport

logger = logging.getLogger(__name__)

DATASET = "freshness"
PIPELINE = "freshness"

# A game should be in Chiron's tables this long after it starts.
COMPLETENESS_GRACE = timedelta(hours=36)
# The season counts as active if any game was scheduled to start in this window.
ACTIVE_WINDOW = timedelta(days=7)
# During the season, each mirrored file must have been republished this recently.
MAX_UPSTREAM_AGE = timedelta(hours=48)

_LISTED_IDS = 20


def _utc(value: datetime | None) -> datetime | None:
    """SQLite drops tzinfo; treat naive timestamps as UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _hours(delta: timedelta) -> float:
    return round(delta.total_seconds() / 3600, 1)


def check_completeness(session: Session, report: ValidationReport, now: datetime) -> None:
    """Every completed schedule game past the grace period has player stats."""
    cutoff = now - COMPLETENESS_GRACE
    due = session.execute(
        select(SdvSchedule.game_id, SdvSchedule.start_time).where(SdvSchedule.completed)
    ).all()
    due_ids = {gid for gid, start in due if start is not None and _utc(start) <= cutoff}
    have = {int(gid) for gid in session.scalars(select(PlayerGameStat.game_id).distinct())}
    missing = sorted(due_ids - have)
    report.add(
        DATASET,
        "completed_games_have_stats",
        not missing,
        ERROR,
        f"{len(missing)} completed games have no player stats: {missing[:_LISTED_IDS]}"
        if missing
        else "",
        due_games=len(due_ids),
        missing_games=len(missing),
        game_ids=missing[:_LISTED_IDS],
    )


def check_stale_status(session: Session, report: ValidationReport, now: datetime) -> None:
    """Recent games past their start but not marked completed (postponed, or a stale feed).

    Older postponements stay in the schedule forever, so only the last
    ``ACTIVE_WINDOW`` is checked.
    """
    cutoff = now - COMPLETENESS_GRACE
    rows = session.execute(
        select(SdvSchedule.game_id, SdvSchedule.start_time).where(~SdvSchedule.completed)
    ).all()
    stale = sorted(
        gid
        for gid, start in rows
        if start is not None and now - ACTIVE_WINDOW <= _utc(start) <= cutoff
    )
    report.add(
        DATASET,
        "past_games_marked_completed",
        not stale,
        WARNING,
        f"{len(stale)} recent games past their start are not completed: {stale[:_LISTED_IDS]}"
        if stale
        else "",
        game_ids=stale[:_LISTED_IDS],
    )


def season_is_active(session: Session, season: int, now: datetime) -> bool:
    starts = session.scalars(
        select(SdvSchedule.start_time).where(
            SdvSchedule.season == season, SdvSchedule.start_time.is_not(None)
        )
    )
    return any(now - ACTIVE_WINDOW <= _utc(s) <= now for s in starts)


def check_upstream_age(
    session: Session, report: ValidationReport, season: int, now: datetime
) -> None:
    """The file versions behind the current season's mirror rows are recent."""
    rows = []
    for model in (SdvSchedule, SdvPlayerBox):
        ids = select(model.snapshot_id).distinct().where(model.season == season)
        rows += session.scalars(select(SourceSnapshot).where(SourceSnapshot.id.in_(ids))).all()
    if not rows:
        report.add(DATASET, "upstream_recent", False, ERROR, f"no {season} data in the mirror")
        return
    for snapshot in rows:
        updated = _utc(snapshot.upstream_updated_at)
        if updated is None:
            report.add(
                DATASET,
                "upstream_recent",
                False,
                WARNING,
                f"{snapshot.asset_name}: upstream did not report an update time",
                asset=snapshot.asset_name,
            )
            continue
        age = now - updated
        report.add(
            DATASET,
            "upstream_recent",
            age <= MAX_UPSTREAM_AGE,
            ERROR,
            f"{snapshot.asset_name} last published {_hours(age)}h ago "
            f"(limit {_hours(MAX_UPSTREAM_AGE)}h)"
            if age > MAX_UPSTREAM_AGE
            else "",
            asset=snapshot.asset_name,
            age_hours=_hours(age),
        )


def check_latest_game(session: Session, report: ValidationReport, now: datetime) -> None:
    """Chiron's newest game is no more than a day behind the newest one that is due."""
    cutoff = now - COMPLETENESS_GRACE
    due = session.execute(
        select(SdvSchedule.game_date, SdvSchedule.start_time).where(SdvSchedule.completed)
    ).all()
    due_dates = [d for d, start in due if start is not None and _utc(start) <= cutoff]
    if not due_dates:
        return
    expected = max(due_dates)
    latest = session.scalar(
        select(func.max(Game.game_date)).where(
            Game.id.in_(select(PlayerGameStat.game_id).distinct())
        )
    )
    lag = (expected - latest).days if latest else None
    report.add(
        DATASET,
        "latest_game_current",
        lag is not None and lag <= 1,
        ERROR,
        f"newest game with stats is {latest}, schedule has completed games through {expected}"
        if lag is None or lag > 1
        else "",
        latest_game_date=str(latest) if latest else None,
        expected_game_date=str(expected),
    )


def run_checks(session: Session, current_season: int, now: datetime) -> ValidationReport:
    report = ValidationReport()
    check_completeness(session, report, now)
    check_latest_game(session, report, now)
    check_stale_status(session, report, now)
    if season_is_active(session, current_season, now):
        check_upstream_age(session, report, current_season, now)
    else:
        report.add(
            DATASET,
            "season_active",
            True,
            WARNING,
            f"no {current_season} games scheduled in the last {ACTIVE_WINDOW.days} days; "
            "upstream age not checked",
        )
    return report


def record_report(
    session: Session, report: ValidationReport, run_id: str, current_season: int
) -> None:
    for r in report.results:
        session.add(
            DataQualityCheck(
                run_id=run_id,
                season=current_season,
                dataset=r.dataset,
                check_name=r.check,
                severity=r.severity,
                passed=r.passed,
                detail=(r.detail or None) and r.detail[:1024],
                metrics=r.metrics or None,
            )
        )
    session.commit()
    update_pipeline_metadata(
        session,
        pipeline_name=PIPELINE,
        status="completed" if report.ok else "failed",
        details={
            "run_id": run_id,
            "failures": [f"{f.check}: {f.detail}" for f in report.failures],
            "warnings": [f"{w.check}: {w.detail}" for w in report.warnings],
        },
        success=report.ok,
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    argparse.ArgumentParser(description="Check data freshness and completeness").parse_args()

    from chiron.db.session import get_session_factory

    season = sdv_season(get_settings().nba_season)
    run_id = os.environ.get("GITHUB_RUN_ID") or uuid.uuid4().hex
    session = get_session_factory()()
    try:
        report = run_checks(session, season, datetime.now(timezone.utc))
        record_report(session, report, run_id, season)
    finally:
        session.close()

    for w in report.warnings:
        annotate("warning", f"{w.dataset}.{w.check}: {w.detail}")
    for f in report.failures:
        annotate("error", f"{f.dataset}.{f.check}: {f.detail}")
    if not report.ok:
        sys.exit(1)
    logger.info("Freshness and completeness checks passed")


if __name__ == "__main__":
    main()
