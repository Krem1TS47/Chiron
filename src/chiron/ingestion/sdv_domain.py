"""Build Chiron's own tables from the sportsdataverse mirror.

``players``, ``games`` and ``player_game_stats`` use ESPN ids: ``players.id`` is
the ESPN athlete id and ``games.id`` the ESPN game id. The app reads only these
tables, never the mirror.

A season is rebuilt when the snapshots behind its mirror rows change, or when
``MAPPING_VERSION`` changes, so a fix to the mapping below reaches existing data on
the next run. Each season is rebuilt in one transaction.
"""

import logging
import time
from collections.abc import Iterator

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
)
from chiron.ingestion.utils import update_pipeline_metadata

logger = logging.getLogger(__name__)

# Bump when the mapping changes so every season is rebuilt on the next run.
MAPPING_VERSION = 2
SYNC_PIPELINE = "sdv_sync"
_INSERT_CHUNK = 5000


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


STAT_COLUMNS = (
    "minutes",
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


def build_player_game_stats(box: pd.DataFrame) -> pd.DataFrame:
    """One row per player per game they played in; DNP rows are dropped."""
    played = box[~box["did_not_play"].astype(bool)]
    stats = played[list(STAT_COLUMNS)].copy()
    stats.insert(0, "game_id", played["game_id"].astype(str))
    stats.insert(0, "player_id", played["athlete_id"].astype(int))
    return stats


def _upsert_players(session: Session, players: pd.DataFrame) -> None:
    existing = set(session.scalars(select(Player.id)))
    known = players["id"].isin(existing)
    for records in record_chunks(players[known]):
        session.execute(update(Player), records)
    for records in record_chunks(players[~known]):
        session.execute(insert(Player), records)


def sync_season(session: Session, season: int) -> dict[str, int]:
    """Replace one season's games and stats with what the mirror holds."""
    box = _read(session, SdvPlayerBox, season)
    schedule = _read(session, SdvSchedule, season)

    _upsert_players(session, build_players(_read(session, SdvPlayerBox)))

    label = nba_season_label(season)
    season_games = select(Game.id).where(Game.season == label)
    session.execute(delete(PlayerGameStat).where(PlayerGameStat.game_id.in_(season_games)))
    session.execute(delete(Game).where(Game.season == label))

    games = build_games(box, schedule, season)
    stats = build_player_game_stats(box)
    for model, df in ((Game, games), (PlayerGameStat, stats)):
        for records in record_chunks(df):
            session.execute(insert(model), records)
    return {"games": len(games), "player_game_stats": len(stats)}


def mirror_lineage(session: Session, season: int | None = None) -> dict[int, list[int]]:
    """Snapshot ids behind each season's mirror rows."""
    selects = []
    for model in (SdvPlayerBox, SdvSchedule):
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
        logger.info("Syncing season %s", season)
        start = time.monotonic()
        counts = sync_season(session, season)
        seasons_state[str(season)] = {"snapshot_ids": snapshot_ids, "rows": counts}
        # Commits the season's rebuild together with the record of what it was built from.
        update_pipeline_metadata(
            session,
            pipeline_name=SYNC_PIPELINE,
            status="completed",
            details={"mapping_version": MAPPING_VERSION, "seasons": seasons_state},
        )
        logger.info(
            "Synced season %s from snapshots %s in %.1fs: %s",
            season,
            snapshot_ids,
            time.monotonic() - start,
            counts,
        )
        results[season] = counts
    return results
