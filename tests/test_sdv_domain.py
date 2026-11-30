from datetime import date

import pandas as pd
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from chiron.cv.features import _classify_zone
from chiron.db.base import Base
from chiron.db.models import Game, Player, PlayerGameStat, ShotEvent
from chiron.ingestion import sdv_domain
from chiron.ingestion.fantasy import compute_fantasy_points
from chiron.ingestion.schemas import PlayerGameStatSchema
from chiron.ingestion.sdv_domain import build_players, sync_domain, to_nba_coordinates
from chiron.ingestion.sdv_loader import load_from_raw_dir
from tests.sdv_fixtures import PLAYERS_PER_TEAM, SHOTS_PER_GAME, make_tables, write_raw_dir


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def _count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


def _zone(x_raw, y_raw):
    x, y = to_nba_coordinates(x_raw, y_raw)
    return _classify_zone(x, y, (x**2 + y**2) ** 0.5 / 10)


def test_coordinates_line_up_with_cv_zones():
    assert to_nba_coordinates(25, 1) == (0, 0)
    assert _zone(25, 2) == "restricted"  # layup
    assert _zone(25, 12) == "paint"
    assert _zone(25, 17) == "mid_range"
    assert _zone(25, 26) == "above_break_3"  # 25 ft straight on
    assert _zone(2, 5) == "corner_3"  # 23 ft from the corner
    assert _zone(48, 3) == "corner_3"


def test_players_take_latest_team_and_only_current_season_is_active():
    box = pd.DataFrame(
        {
            "id": [1, 2, 3],
            "season": [2026, 2027, 2026],
            "game_date": [date(2026, 3, 1), date(2026, 11, 1), date(2026, 3, 1)],
            "athlete_id": [7, 7, 8],
            "athlete_name": ["A", "A", None],
            "team_abbreviation": ["BOS", "NY", "LAL"],
            "position": ["G", "G", "C"],
        }
    )
    players = build_players(box).set_index("id")
    assert players.loc[7, "team_abbrev"] == "NY"
    assert bool(players.loc[7, "is_active"]) and not bool(players.loc[8, "is_active"])
    assert players.loc[8, "full_name"] == "8"


def _load(session, tmp_path, name, tables_by_season):
    raw_dir = write_raw_dir(tmp_path / name, tables_by_season)
    return load_from_raw_dir(session, raw_dir, name)


def test_sync_builds_domain_tables_once_per_mirror_version(session, tmp_path):
    _load(session, tmp_path, "first", {2026: make_tables(2026), 2027: make_tables(2027)})
    assert set(sync_domain(session)) == {2026, 2027}

    assert _count(session, Player) == 30 * PLAYERS_PER_TEAM
    assert _count(session, Game) == 60
    assert _count(session, PlayerGameStat) == 60 * 2 * (PLAYERS_PER_TEAM - 1)  # DNP dropped
    assert _count(session, ShotEvent) == 60 * SHOTS_PER_GAME
    assert set(session.scalars(select(Game.season))) == {"2025-26", "2026-27"}

    stat = session.scalars(select(PlayerGameStat).limit(1)).one()
    schema = PlayerGameStatSchema.model_validate(stat, from_attributes=True)
    assert stat.fantasy_points == pytest.approx(compute_fantasy_points(schema))
    assert stat.efg_pct == pytest.approx((stat.fg_made + 0.5 * stat.fg3_made) / stat.fg_attempted)

    shot = session.scalars(select(ShotEvent).limit(1)).one()
    assert -250 <= shot.x <= 250
    assert shot.shot_distance == pytest.approx((shot.x**2 + shot.y**2) ** 0.5 / 10, abs=0.05)

    assert sync_domain(session) == {2026: "unchanged", 2027: "unchanged"}
    assert sync_domain(session, force=True)[2027]["shot_events"] == 30 * SHOTS_PER_GAME
    assert _count(session, ShotEvent) == 60 * SHOTS_PER_GAME


def test_republished_season_is_resynced_alone(session, tmp_path):
    _load(session, tmp_path, "first", {2026: make_tables(2026), 2027: make_tables(2027)})
    sync_domain(session)

    _load(session, tmp_path, "second", {2027: make_tables(2027, seed=5)})
    results = sync_domain(session)
    assert results[2026] == "unchanged"
    assert results[2027]["player_game_stats"] == 30 * 2 * (PLAYERS_PER_TEAM - 1)
    assert _count(session, PlayerGameStat) == 60 * 2 * (PLAYERS_PER_TEAM - 1)


def test_mapping_version_change_resyncs_everything(session, tmp_path, monkeypatch):
    _load(session, tmp_path, "first", {2027: make_tables(2027)})
    sync_domain(session)
    monkeypatch.setattr(sdv_domain, "MAPPING_VERSION", sdv_domain.MAPPING_VERSION + 1)
    assert sync_domain(session)[2027] != "unchanged"
