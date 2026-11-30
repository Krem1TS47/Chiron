from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, delete, func, select, update
from sqlalchemy.orm import sessionmaker

from chiron.db.base import Base
from chiron.db.models import (
    DataQualityCheck,
    PipelineMetadata,
    PlayerGameStat,
    SdvSchedule,
    SourceSnapshot,
)
from chiron.ingestion.freshness import record_report, run_checks
from chiron.ingestion.sdv_domain import sync_domain
from chiron.ingestion.sdv_loader import load_from_raw_dir
from tests.sdv_fixtures import make_tables, write_raw_dir

SEASON = 2027
# The fixture's last 2027 game starts 2026-11-30 00:30 UTC (game 29 of 30).
LAST_START = datetime(2026, 11, 30, 0, 30, tzinfo=timezone.utc)
LAST_GAME = SEASON * 10_000 + 29
NOW = LAST_START + timedelta(days=2)


@pytest.fixture
def session(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        raw_dir = write_raw_dir(
            tmp_path / "raw", {2026: make_tables(2026), 2027: make_tables(2027)}
        )
        load_from_raw_dir(s, raw_dir, "run")
        sync_domain(s)
        _published(s, NOW - timedelta(hours=6))
        yield s


def _published(session, when):
    session.execute(update(SourceSnapshot).values(upstream_updated_at=when))
    session.commit()


def _drop_stats(session, game_id):
    session.execute(delete(PlayerGameStat).where(PlayerGameStat.game_id == str(game_id)))
    session.commit()


def _failed(report):
    return {f.check for f in report.failures}


def test_complete_and_fresh_data_passes(session):
    report = run_checks(session, SEASON, NOW)
    assert report.ok, report.failures
    assert not report.warnings
    completeness = next(r for r in report.results if r.check == "completed_games_have_stats")
    assert completeness.metrics["due_games"] == 60


def test_missing_game_stats_fail_and_name_the_game(session):
    _drop_stats(session, SEASON * 10_000 + 3)
    report = run_checks(session, SEASON, NOW)
    assert _failed(report) == {"completed_games_have_stats"}
    assert str(SEASON * 10_000 + 3) in report.failures[0].detail


def test_games_inside_grace_period_are_not_yet_due(session):
    _drop_stats(session, LAST_GAME)
    assert run_checks(session, SEASON, LAST_START + timedelta(hours=12)).ok
    assert _failed(run_checks(session, SEASON, NOW)) == {"completed_games_have_stats"}


def test_newest_games_missing_fails_latest_game_check(session):
    for i in range(25, 30):
        _drop_stats(session, SEASON * 10_000 + i)
    assert "latest_game_current" in _failed(run_checks(session, SEASON, NOW))


def test_stale_upstream_fails_during_season(session):
    _published(session, NOW - timedelta(days=3))
    report = run_checks(session, SEASON, NOW)
    assert _failed(report) == {"upstream_recent"}
    assert len(report.failures) == 2  # schedule and box score files


def test_stale_upstream_passes_out_of_season(session):
    later = LAST_START + timedelta(days=30)
    _published(session, later - timedelta(days=20))
    report = run_checks(session, SEASON, later)
    assert report.ok
    assert any(r.check == "season_active" for r in report.results)


def test_unknown_upstream_time_is_a_warning(session):
    _published(session, None)
    report = run_checks(session, SEASON, NOW)
    assert report.ok
    assert {w.check for w in report.warnings} == {"upstream_recent"}


def test_past_game_not_completed_is_a_warning(session):
    session.execute(
        update(SdvSchedule).where(SdvSchedule.game_id == LAST_GAME).values(completed=False)
    )
    session.commit()
    report = run_checks(session, SEASON, NOW)
    assert report.ok
    assert {w.check for w in report.warnings} == {"past_games_marked_completed"}
    # A postponement from long ago is not reported every day.
    assert not run_checks(session, SEASON, NOW + timedelta(days=30)).warnings


def test_record_report_writes_checks_and_status(session):
    _drop_stats(session, LAST_GAME)
    report = run_checks(session, SEASON, NOW)
    record_report(session, report, "fresh-run", SEASON)

    rows = session.scalars(
        select(DataQualityCheck).where(DataQualityCheck.run_id == "fresh-run")
    ).all()
    assert {r.dataset for r in rows} == {"freshness"}
    assert any(not r.passed and r.check_name == "completed_games_have_stats" for r in rows)
    status = session.scalars(
        select(PipelineMetadata).where(PipelineMetadata.pipeline_name == "freshness")
    ).one()
    assert status.last_status == "failed" and status.last_success_at is None
    assert session.scalar(select(func.count()).select_from(DataQualityCheck)) > len(rows)
