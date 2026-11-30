from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from chiron.db.base import Base
from chiron.db.models import PlayerProjection, ProjectionRun
from chiron.ingestion.sdv_domain import sync_domain
from chiron.ingestion.sdv_loader import load_from_raw_dir
from chiron.projections import model as model_mod
from chiron.projections import run as run_mod
from chiron.projections.features import (
    HORIZON,
    MIN_TARGET_GAMES,
    PRIOR_GAMES,
    STATS,
    add_targets,
    baseline,
    build_features,
    projection_features,
)
from chiron.projections.model import run_backtest, time_split, usable_rows
from chiron.projections.run import RETENTION_DAYS, prune_projections, run_projections
from tests.sdv_fixtures import make_tables, write_raw_dir

PREV, CUR = "2025-26", "2026-27"


def _logs(rows) -> pd.DataFrame:
    """rows: (player_id, season, game_date, points); other stats follow points."""
    df = pd.DataFrame(rows, columns=["player_id", "season", "game_date", "points"])
    df["game_id"] = [f"g{i}" for i in range(len(df))]
    df["game_date"] = pd.to_datetime(df["game_date"])
    for s in STATS:
        if s != "points":
            df[s] = df["points"] / 2
    return df


ONE_PLAYER = _logs(
    [
        (1, PREV, "2026-03-01", 10),
        (1, PREV, "2026-03-03", 20),
        (1, PREV, "2026-03-05", 30),
        (1, CUR, "2026-11-01", 40),
        (1, CUR, "2026-11-04", 50),
    ]
)


def test_features_use_only_earlier_games():
    f = build_features(ONE_PLAYER).set_index("game_id")
    assert np.isnan(f.loc["g0", "points_l5"])
    assert f.loc["g2", "points_season"] == 15  # mean of g0, g1
    assert np.isnan(f.loc["g3", "points_season"])  # first game of the season
    assert f.loc["g3", "points_prev"] == 20 and f.loc["g3", "games_prev"] == 3
    assert f.loc["g4", "points_season"] == 40 and f.loc["g4", "games_season"] == 1
    assert f.loc["g4", "points_l5"] == 25  # mean of g0..g3, across seasons
    assert f.loc["g4", "days_rest"] == 3

    changed = ONE_PLAYER.copy()
    changed.loc[changed["game_id"] == "g4", "points"] = 99
    later = build_features(changed).set_index("game_id")
    pd.testing.assert_frame_equal(f.drop(index="g4"), later.drop(index="g4"))


def test_baseline_shrinks_this_season_toward_last():
    f = build_features(ONE_PLAYER).set_index("game_id")
    base = baseline(f)
    assert base.loc["g3", "points"] == 20  # no games yet this season: last season
    assert base.loc["g2", "points"] == 15  # no previous season: this season
    weight = 1 / (1 + min(3, PRIOR_GAMES))
    assert base.loc["g4", "points"] == pytest.approx(weight * 40 + (1 - weight) * 20)


def test_targets_average_next_games_within_season():
    rows = [(1, PREV, f"2026-01-{d:02d}", d) for d in range(1, 13)]
    rows += [(1, CUR, "2026-11-01", 100)]
    logs = _logs(rows)
    t = add_targets(build_features(logs), logs).set_index("game_id")
    assert t.loc["g0", "target_points"] == np.mean(range(1, HORIZON + 1))
    assert t.loc["g0", "target_end_date"] == pd.Timestamp(f"2026-01-{HORIZON:02d}")
    # Late in the season the window shrinks, and stops before MIN_TARGET_GAMES.
    last_full = 12 - MIN_TARGET_GAMES
    assert t.loc[f"g{last_full}", "target_points"] == np.mean(range(last_full + 1, 13))
    assert np.isnan(t.loc[f"g{last_full + 1}", "target_points"])
    assert np.isnan(t.loc["g12", "target_points"])  # never reaches into another season


def test_projection_features_describe_the_state_after_the_last_game():
    f = projection_features(ONE_PLAYER, date(2026, 11, 10), CUR).set_index("player_id")
    assert f.loc[1, "games_season"] == 2 and f.loc[1, "points_season"] == 45
    assert f.loc[1, "days_rest"] == 6
    assert f.loc[1, "last_game_date"] == pd.Timestamp("2026-11-04")


def test_players_only_from_older_seasons_are_not_projected():
    old = _logs([(2, "2023-24", "2024-01-01", 10)])
    assert projection_features(pd.concat([ONE_PLAYER, old]), date(2026, 11, 10), CUR)[
        "player_id"
    ].tolist() == [1]


def _synthetic_history(players=40, games=60) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    rows = []
    for p in range(players):
        for season, start in ((PREV, "2025-11-01"), (CUR, "2026-11-01")):
            for d in pd.date_range(start, periods=games, freq="2D"):
                rows.append((p, season, d, float(rng.poisson(10 + p % 10))))
    logs = _logs(rows)
    return add_targets(build_features(logs), logs)


def test_backtest_trains_only_on_targets_that_end_before_the_test():
    rows = usable_rows(_synthetic_history())
    train, test, cutoff = time_split(rows)
    assert len(train) and len(test)
    assert (train["target_end_date"] < cutoff).all()
    assert (test["game_date"] >= cutoff).all()


def test_backtest_chooses_one_method_per_percentage_pair(monkeypatch):
    monkeypatch.setattr(model_mod, "MIN_TRAIN_ROWS", 100)
    monkeypatch.setattr(model_mod, "MIN_TEST_ROWS", 100)
    monkeypatch.setattr(model_mod, "BOOSTING_ROUNDS", 10)
    result = run_backtest(_synthetic_history())
    assert set(result.methods) == set(STATS)
    assert set(result.methods.values()) <= {"baseline", "model"}
    assert result.methods["fg_made"] == result.methods["fg_attempted"]
    assert result.methods["ft_made"] == result.methods["ft_attempted"]
    assert {"baseline_mae", "model_mae"} <= set(result.stats["points"])


def test_backtest_without_enough_history_uses_baseline():
    result = run_backtest(_synthetic_history(players=3, games=12))
    assert set(result.methods.values()) == {"baseline"}


@pytest.fixture(scope="module")
def loaded(tmp_path_factory):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    raw = tmp_path_factory.mktemp("raw")
    tables = {2026: make_tables(2026, n_games=150), 2027: make_tables(2027, n_games=150)}
    with sessionmaker(bind=engine)() as s:
        load_from_raw_dir(s, write_raw_dir(raw, tables), "load")
        sync_domain(s)
    return engine


def test_run_stores_projections_and_moves_current(loaded):
    with sessionmaker(bind=loaded)() as s:
        first = run_projections(s, "r1", date(2027, 4, 1), CUR)
        second = run_projections(s, "r2", date(2027, 4, 2), CUR)
        assert first.status == second.status == "completed"
        current = s.scalars(select(ProjectionRun).where(ProjectionRun.is_current)).all()
        assert [r.id for r in current] == [second.id]

        rows = s.scalars(
            select(PlayerProjection).where(PlayerProjection.projection_run_id == second.id)
        ).all()
        assert len(rows) == 30 * 9  # every player who played, not the DNP-only ones
        p = rows[0]
        assert p.fg_made <= p.fg_attempted and p.fg3_made <= p.fg_made
        assert set(p.inputs["stats"]) == set(STATS)
        assert p.inputs["stats"]["points"]["baseline"] is not None


def test_rejected_run_keeps_the_previous_current_run(loaded, monkeypatch):
    with sessionmaker(bind=loaded)() as s:
        good = run_projections(s, "ok", date(2027, 4, 3), CUR)
        monkeypatch.setattr(run_mod, "MIN_PLAYERS", 10_000)
        bad = run_projections(s, "bad", date(2027, 4, 4), CUR)
        assert bad.status == "rejected" and not bad.is_current
        assert s.scalar(select(ProjectionRun.id).where(ProjectionRun.is_current)) == good.id
        count = s.scalar(
            select(func.count())
            .select_from(PlayerProjection)
            .where(PlayerProjection.projection_run_id == bad.id)
        )
        assert count == 0


def _player_rows(session, run_id: int) -> int:
    return session.scalar(
        select(func.count())
        .select_from(PlayerProjection)
        .where(PlayerProjection.projection_run_id == run_id)
    )


def test_old_player_projections_are_pruned_but_runs_kept(loaded):
    with sessionmaker(bind=loaded)() as s:
        old = run_projections(s, "old", date(2027, 1, 1), CUR)
        recent = run_projections(s, "recent", date(2027, 1, 20), CUR)
        today = date(2027, 1, 1) + timedelta(days=RETENTION_DAYS + 1)
        current = run_projections(s, "today", today, CUR)

        assert _player_rows(s, old.id) == 0
        s.refresh(old)
        assert old.details["pruned"] is True and old.backtest
        assert _player_rows(s, recent.id) > 0 and _player_rows(s, current.id) > 0
        assert prune_projections(s, today) == 0  # nothing left to prune


def test_current_run_is_never_pruned(loaded, monkeypatch):
    with sessionmaker(bind=loaded)() as s:
        good = run_projections(s, "kept", date(2027, 2, 1), CUR)
        monkeypatch.setattr(run_mod, "MIN_PLAYERS", 10_000)
        run_projections(s, "bad", date(2027, 6, 1), CUR)  # rejected, months later
        assert s.scalar(select(ProjectionRun.id).where(ProjectionRun.is_current)) == good.id
        assert _player_rows(s, good.id) > 0
