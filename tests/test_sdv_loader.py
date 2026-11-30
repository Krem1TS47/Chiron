import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.orm import sessionmaker

from chiron.db.base import Base
from chiron.db.models import (
    DataQualityCheck,
    SdvPlayerBox,
    SdvSchedule,
    SdvShot,
    SourceSnapshot,
)
from chiron.ingestion.sdv_loader import load_from_raw_dir, loaded_snapshot_ids
from chiron.ingestion.validation import find_constant_columns
from tests.sdv_fixtures import SHOTS_PER_GAME, make_tables, write_raw_dir

SEASON = 2027


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def _count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


def _load(session, tmp_path, tables, name="run", **kwargs):
    raw_dir = write_raw_dir(tmp_path / name, {SEASON: tables})
    (result,) = load_from_raw_dir(session, raw_dir, name, **kwargs)
    return result


def _failed_checks(result) -> set[str]:
    return {f"{f.dataset}.{f.check}" for f in result.report.failures}


def test_clean_season_loads_and_reload_is_skipped(session, tmp_path):
    tables = make_tables(SEASON)
    result = _load(session, tmp_path, tables, "run-1")
    assert result.status == "loaded", result.report.failures
    assert result.rows == {"schedule": 30, "player_box": 600, "shots": 30 * SHOTS_PER_GAME}
    assert _count(session, SdvShot) == 30 * SHOTS_PER_GAME  # free throws excluded
    assert len(loaded_snapshot_ids(session)) == 3
    assert _count(session, DataQualityCheck) > 0

    again = _load(session, tmp_path, tables, "run-2")
    assert again.status == "skipped_unchanged"


def test_all_star_and_rows_without_player_are_excluded(session, tmp_path):
    tables = make_tables(SEASON)
    all_star = tables["schedule"].iloc[[0]].assign(game_id=999, home_id=132374, away_id=132375)
    tables["schedule"] = pd.concat([tables["schedule"], all_star], ignore_index=True)
    star_box = tables["player_box"].iloc[:10].assign(game_id=999, team_id=132374)
    tables["player_box"] = pd.concat([tables["player_box"], star_box], ignore_index=True)
    tables["player_box"].loc[0, "athlete_id"] = np.nan

    result = _load(session, tmp_path, tables)
    assert result.status == "loaded", result.report.failures
    assert session.scalar(select(func.count()).where(SdvPlayerBox.game_id == 999)) == 0
    assert session.get(SdvSchedule, 999) is None
    assert {w.check for w in result.report.warnings} == {"rows_without_player"}


def test_constant_column_rejects_and_keeps_mirror_empty(session, tmp_path):
    tables = make_tables(SEASON)
    active = ~tables["player_box"]["did_not_play"]
    tables["player_box"].loc[active, "steals"] = 2.0

    result = _load(session, tmp_path, tables)
    assert result.status == "rejected"
    assert "player_box.constant_columns" in _failed_checks(result)
    assert _count(session, SdvPlayerBox) == 0
    statuses = set(session.scalars(select(SourceSnapshot.status)))
    assert statuses == {"rejected"}
    failed = session.scalars(select(DataQualityCheck).where(DataQualityCheck.passed.is_(False)))
    assert any(c.check_name == "constant_columns" for c in failed)


def test_missing_column_fails_schema(session, tmp_path):
    tables = make_tables(SEASON)
    tables["shots"] = tables["shots"].drop(columns=["coordinate_x_raw"])
    result = _load(session, tmp_path, tables)
    assert result.status == "rejected"
    assert "shots.schema" in _failed_checks(result)


def test_points_that_do_not_reconcile_are_rejected(session, tmp_path):
    tables = make_tables(SEASON)
    active = ~tables["player_box"]["did_not_play"]
    tables["player_box"].loc[active, "points"] += 1
    result = _load(session, tmp_path, tables)
    assert "player_box.points_reconcile" in _failed_checks(result)


def test_few_short_games_warn_but_many_reject(session, tmp_path):
    def shorten(tables, n_games):
        shots = tables["shots"]
        short = shots["game_id"].isin(shots["game_id"].unique()[:n_games]) & (
            shots["sequence_number"] >= 60
        )
        tables["shots"] = shots[~short]
        return tables

    warned = _load(session, tmp_path, shorten(make_tables(SEASON, n_games=60), 1), "one")
    assert warned.status == "loaded"
    assert "fga_per_game" in {w.check for w in warned.report.warnings}

    rejected = _load(session, tmp_path, shorten(make_tables(SEASON, n_games=60, seed=1), 5), "five")
    assert "shots.fga_per_game" in _failed_checks(rejected)


def test_republish_that_drops_games_is_rejected_and_old_rows_kept(session, tmp_path):
    tables = make_tables(SEASON)
    assert _load(session, tmp_path, tables, "first").status == "loaded"
    before = _count(session, SdvShot)

    shrunk = make_tables(SEASON)
    keep = shrunk["schedule"]["game_id"].iloc[:-2]
    for name, df in shrunk.items():
        shrunk[name] = df[df["game_id"].isin(keep)]
    result = _load(session, tmp_path, shrunk, "second")

    assert result.status == "rejected"
    assert "shots.no_row_loss" in _failed_checks(result)
    assert _count(session, SdvShot) == before


def test_previously_rejected_version_needs_explicit_retry(session, tmp_path):
    tables = make_tables(SEASON)
    tables["player_box"].loc[~tables["player_box"]["did_not_play"], "blocks"] = 1.0
    assert _load(session, tmp_path, tables, "bad").status == "rejected"

    again = _load(session, tmp_path, tables, "bad-again")
    assert "season.not_previously_rejected" in _failed_checks(again)

    retried = _load(session, tmp_path, tables, "retry", retry_rejected=True)
    assert "player_box.constant_columns" in _failed_checks(retried)


def test_find_constant_columns_needs_enough_rows():
    df = pd.DataFrame({"a": [1.0] * 600, "b": range(600), "c": [np.nan] * 600})
    assert find_constant_columns(df, ["a", "b", "c"]) == ["a", "c"]
    assert find_constant_columns(df.head(10), ["a", "b", "c"]) == []


def test_emptied_mirror_is_reloaded_even_though_snapshots_say_loaded(session, tmp_path):
    tables = make_tables(SEASON)
    assert _load(session, tmp_path, tables, "first").status == "loaded"
    session.execute(delete(SdvShot))
    session.commit()

    again = _load(session, tmp_path, tables, "second")
    assert again.status == "loaded"
    assert _count(session, SdvShot) == 30 * SHOTS_PER_GAME
