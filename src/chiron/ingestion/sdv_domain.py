"""Build Chiron's own tables from the sportsdataverse mirror.

``players``, ``games``, ``player_game_stats`` and ``shot_events`` use ESPN ids:
``players.id`` is the ESPN athlete id and ``games.id`` the ESPN game id. The API,
CV and training read only these tables, never the mirror.

A season is rebuilt when the snapshots behind its mirror rows change, or when
``MAPPING_VERSION`` changes, so a fix to the mapping below reaches existing data on
the next run. Each season is rebuilt in one transaction.
"""

import logging
from collections.abc import Iterator

import numpy as np
import pandas as pd
from sqlalchemy import delete, insert, select, union, update
from sqlalchemy.orm import Session

from chiron.config import nba_season_label
from chiron.db.models import (
    Game,
    PipelineMetadata,
    Player,
    PlayerGameStat,
    SdvPlayerBox,
    SdvSchedule,
    SdvShot,
    ShotEvent,
)
from chiron.ingestion.fantasy import fantasy_points_frame
from chiron.ingestion.utils import update_pipeline_metadata

logger = logging.getLogger(__name__)

# Bump when the mapping changes so every season is rebuilt on the next run.
MAPPING_VERSION = 1
SYNC_PIPELINE = "sdv_sync"
_INSERT_CHUNK = 5000

# ESPN's raw shot coordinates are whole feet with the hoop at (25, 1): x runs across
# the court (0-50) and y away from the baseline. Fitted against the distances in the
# play text ("misses 25-foot three"), which the converted coordinates match to within
# 0.4 ft on average. Chiron stores NBA's convention: tenths of a foot, hoop at (0, 0).
HOOP_X_RAW = 25.0
HOOP_Y_RAW = 1.0


def to_nba_coordinates(x_raw, y_raw):
    return (x_raw - HOOP_X_RAW) * 10.0, (y_raw - HOOP_Y_RAW) * 10.0


def record_chunks(df: pd.DataFrame, **extra) -> Iterator[list[dict]]:
    """Rows as insert-ready dicts, NaN as None, in chunks of ``_INSERT_CHUNK``."""
    for start in range(0, len(df), _INSERT_CHUNK):
        chunk = df.iloc[start : start + _INSERT_CHUNK].astype(object)
        chunk = chunk.where(chunk.notna(), None)
        records = chunk.to_dict("records")
        for record in records:
            record.update(extra)
        yield records


def _read(session: Session, model, season: int | None = None) -> pd.DataFrame:
    stmt = select(model.__table__)
    if season is not None:
        stmt = stmt.where(model.season == season)
    return pd.read_sql(stmt, session.connection())


def build_players(box: pd.DataFrame) -> pd.DataFrame:
    """One row per athlete: name, team and position from their latest box score."""
    latest = box.sort_values(["game_date", "id"]).groupby("athlete_id").tail(1)
    current = set(box.loc[box["season"] == box["season"].max(), "athlete_id"])
    return pd.DataFrame(
        {
            "id": latest["athlete_id"].astype(int),
            "full_name": latest["athlete_name"].fillna(latest["athlete_id"].astype(str)),
            "team_abbrev": latest["team_abbreviation"],
            "position": latest["position"],
            "is_active": latest["athlete_id"].isin(current),
        }
    )


def build_games(box: pd.DataFrame, schedule: pd.DataFrame, season: int) -> pd.DataFrame:
    games = box.groupby("game_id", as_index=False)["game_date"].min()
    teams = schedule.set_index("game_id")[["home_abbreviation", "away_abbreviation"]]
    games = games.join(teams, on="game_id")
    return pd.DataFrame(
        {
            "id": games["game_id"].astype(str),
            "game_date": games["game_date"],
            "season": nba_season_label(season),
            "home_team": games["home_abbreviation"],
            "away_team": games["away_abbreviation"],
        }
    )


def build_player_game_stats(box: pd.DataFrame) -> pd.DataFrame:
    played = box[~box["did_not_play"].astype(bool)]
    fga = played["fg_attempted"]
    fta = played["ft_attempted"]
    efg = (played["fg_made"] + 0.5 * played["fg3_made"]) / fga.where(fga > 0)
    ts_denominator = 2 * (fga + 0.44 * fta)
    ts = played["points"].fillna(0) / ts_denominator.where((fga > 0) & (ts_denominator > 0))
    stats = pd.DataFrame(
        {
            "player_id": played["athlete_id"].astype(int),
            "game_id": played["game_id"].astype(str),
            "minutes": played["minutes"],
            **{
                col: played[col]
                for col in (
                    "points",
                    "rebounds",
                    "assists",
                    "steals",
                    "blocks",
                    "turnovers",
                    "fg_made",
                    "fg_attempted",
                    "fg3_made",
                    "fg3_attempted",
                    "ft_made",
                    "ft_attempted",
                )
            },
            "efg_pct": efg,
            "ts_pct": ts,
        }
    )
    stats["fantasy_points"] = fantasy_points_frame(stats)
    return stats


def build_shot_events(shots: pd.DataFrame, player_ids: set[int]) -> tuple[pd.DataFrame, int]:
    """Field-goal attempts in NBA coordinates. Returns the events and how many were
    dropped because the shooter has no box score row."""
    known = shots["athlete_id"].isin(player_ids)
    shots = shots[known].sort_values(["game_id", "sequence_number", "play_id"])
    x, y = to_nba_coordinates(shots["x_raw"], shots["y_raw"])
    events = pd.DataFrame(
        {
            "player_id": shots["athlete_id"].astype(int),
            "game_id": shots["game_id"].astype(str),
            # Play ids exceed a 32-bit integer; the order within the game is stable.
            "event_num": shots.groupby("game_id").cumcount(),
            "period": shots["period"],
            "minutes_remaining": shots["clock_minutes"],
            "seconds_remaining": np.floor(shots["clock_seconds"]),
            "x": x,
            "y": y,
            "shot_distance": (np.hypot(x, y) / 10.0).round(1),
            "shot_made": shots["made"].astype(bool),
            "shot_zone": None,
        }
    )
    return events, int((~known).sum())


def _upsert_players(session: Session, players: pd.DataFrame) -> None:
    existing = set(session.scalars(select(Player.id)))
    known = players["id"].isin(existing)
    for records in record_chunks(players[known]):
        session.execute(update(Player), records)
    for records in record_chunks(players[~known]):
        session.execute(insert(Player), records)


def sync_season(session: Session, season: int) -> dict[str, int]:
    """Replace one season's games, stats and shots with what the mirror holds."""
    box = _read(session, SdvPlayerBox, season)
    shots = _read(session, SdvShot, season)
    schedule = _read(session, SdvSchedule, season)

    _upsert_players(session, build_players(_read(session, SdvPlayerBox)))
    player_ids = set(session.scalars(select(Player.id)))

    label = nba_season_label(season)
    season_games = select(Game.id).where(Game.season == label)
    session.execute(delete(ShotEvent).where(ShotEvent.game_id.in_(season_games)))
    session.execute(delete(PlayerGameStat).where(PlayerGameStat.game_id.in_(season_games)))
    session.execute(delete(Game).where(Game.season == label))

    games = build_games(box, schedule, season)
    stats = build_player_game_stats(box)
    events, dropped = build_shot_events(shots, player_ids)
    for model, df in ((Game, games), (PlayerGameStat, stats), (ShotEvent, events)):
        for records in record_chunks(df):
            session.execute(insert(model), records)
    if dropped:
        logger.warning("Season %s: dropped %d shots by players with no box score", season, dropped)
    return {
        "games": len(games),
        "player_game_stats": len(stats),
        "shot_events": len(events),
        "shots_without_player": dropped,
    }


def mirror_lineage(session: Session, season: int | None = None) -> dict[int, list[int]]:
    """Snapshot ids behind each season's mirror rows."""
    selects = []
    for model in (SdvPlayerBox, SdvShot, SdvSchedule):
        stmt = select(model.season, model.snapshot_id).distinct()
        if season is not None:
            stmt = stmt.where(model.season == season)
        selects.append(stmt)
    rows = session.execute(union(*selects)).all()
    lineage: dict[int, set[int]] = {}
    for season, snapshot_id in rows:
        lineage.setdefault(int(season), set()).add(int(snapshot_id))
    return {season: sorted(ids) for season, ids in sorted(lineage.items())}


def _sync_state(session: Session) -> dict:
    record = session.scalar(
        select(PipelineMetadata).where(PipelineMetadata.pipeline_name == SYNC_PIPELINE)
    )
    return dict(record.details or {}) if record else {}


def sync_domain(session: Session, force: bool = False) -> dict[int, dict | str]:
    """Rebuild every season whose mirror changed since it was last synced."""
    state = _sync_state(session)
    seasons_state = (
        dict(state.get("seasons", {})) if state.get("mapping_version") == MAPPING_VERSION else {}
    )
    results: dict[int, dict | str] = {}
    for season, snapshot_ids in mirror_lineage(session).items():
        previous = seasons_state.get(str(season), {})
        if not force and previous.get("snapshot_ids") == snapshot_ids:
            results[season] = "unchanged"
            continue
        counts = sync_season(session, season)
        seasons_state[str(season)] = {"snapshot_ids": snapshot_ids, "rows": counts}
        # Commits the season's rebuild together with the record of what it was built from.
        update_pipeline_metadata(
            session,
            pipeline_name=SYNC_PIPELINE,
            status="completed",
            details={"mapping_version": MAPPING_VERSION, "seasons": seasons_state},
        )
        logger.info("Synced season %s from snapshots %s: %s", season, snapshot_ids, counts)
        results[season] = counts
    return results
