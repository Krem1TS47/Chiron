"""Point-in-time features and targets from players' game logs.

Every feature for a game uses only the player's earlier games, so a row describes
what was known before tip-off. The target is the player's per-game average over
that game and the next ``HORIZON - 1`` games they play in the same season.
"""

from datetime import date

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from chiron.categories import PROJECTED_STATS
from chiron.config import nba_season_label, sdv_season
from chiron.db.models import Game, PlayerGameStat

STATS = PROJECTED_STATS

HORIZON = 10
# A target needs at least this many of the HORIZON games to exist (late season).
MIN_TARGET_GAMES = 5
EWM_HALFLIFE = 8
MAX_REST_DAYS = 10
# Last season counts as at most this many games of evidence in the baseline.
PRIOR_GAMES = 10

CONTEXT_FEATURES = ("games_season", "games_prev", "days_rest", "days_into_season")
STAT_FEATURE_SUFFIXES = ("l5", "l10", "ewm", "season", "prev", "base")
FEATURES = (
    *CONTEXT_FEATURES,
    *(f"{s}_{suffix}" for s in STATS for suffix in STAT_FEATURE_SUFFIXES),
)


def previous_season(label: str) -> str:
    return nba_season_label(sdv_season(label) - 1)


def load_game_logs(session: Session) -> pd.DataFrame:
    """One row per player per game played, with the game's date and season."""
    stmt = select(
        PlayerGameStat.player_id,
        PlayerGameStat.game_id,
        Game.game_date,
        Game.season,
        *(getattr(PlayerGameStat, s) for s in STATS),
    ).join(Game, Game.id == PlayerGameStat.game_id)
    logs = pd.read_sql(stmt, session.connection())
    logs["game_date"] = pd.to_datetime(logs["game_date"])
    for s in STATS:
        logs[s] = logs[s].astype(float)
    return logs


def _sorted(logs: pd.DataFrame) -> pd.DataFrame:
    return logs.sort_values(["player_id", "game_date", "game_id"], na_position="last").reset_index(
        drop=True
    )


def _by_player(frame: pd.DataFrame, player: pd.Series, method: str, **kwargs) -> pd.DataFrame:
    grouped = getattr(frame.groupby(player, sort=False), method)(**kwargs).mean()
    return grouped.droplevel(0).reindex(frame.index)


def _prior_season_mean(df: pd.DataFrame, cols: list[str]) -> tuple[pd.DataFrame, pd.Series]:
    """Mean of each stat over the player's earlier games this season, and their count."""
    keys = [df["player_id"], df["season"]]
    values = df[cols].fillna(0.0)
    played = df[cols].notna()
    sums = values.groupby(keys).cumsum() - values
    counts = played.astype(int).groupby(keys).cumsum() - played.astype(int)
    games = df.groupby(keys).cumcount()
    return sums / counts.where(counts > 0), games


def baseline(features: pd.DataFrame) -> pd.DataFrame:
    """This season's average shrunk toward last season's, by games played.

    Weight on this season = n / (n + min(last season's games, PRIOR_GAMES)), so a
    player with no history this season gets last season's average and one with no
    previous season gets this season's. With neither, the recent form is used.
    """
    weight = season_weight(features)
    out = {}
    for s in STATS:
        season, prev = features[f"{s}_season"], features[f"{s}_prev"]
        blended = weight * season + (1 - weight) * prev
        out[s] = blended.fillna(season).fillna(prev).fillna(features[f"{s}_ewm"])
    return pd.DataFrame(out, index=features.index)


def season_weight(features: pd.DataFrame) -> pd.Series:
    """Weight on this season's average in the baseline."""
    n = features["games_season"]
    prior = features["games_prev"].clip(upper=PRIOR_GAMES)
    return (n / (n + prior)).where(n + prior > 0)


def build_features(logs: pd.DataFrame) -> pd.DataFrame:
    """Features for every row of ``logs``, from that player's earlier rows only.

    Rows whose stats are all NaN (an upcoming game) get features but count as
    no game played, which is how projections for the next game are built.
    """
    df = _sorted(logs)
    cols = list(STATS)
    player = df["player_id"]
    prior = df.groupby(player, sort=False)[cols].shift()

    parts = {"player_id": player, "game_id": df["game_id"], "game_date": df["game_date"]}
    parts["season"] = df["season"]
    l5 = _by_player(prior, player, "rolling", window=5, min_periods=1)
    l10 = _by_player(prior, player, "rolling", window=10, min_periods=1)
    ewm = _by_player(prior, player, "ewm", halflife=EWM_HALFLIFE, ignore_na=True)
    season_mean, games_season = _prior_season_mean(df, cols)

    real = df[df[cols].notna().any(axis=1)]
    season_totals = real.groupby(["player_id", "season"])[cols].mean()
    season_games = real.groupby(["player_id", "season"]).size()
    prev_key = pd.MultiIndex.from_arrays([player, df["season"].map(previous_season)])
    prev_mean = season_totals.reindex(prev_key).set_axis(df.index)
    games_prev = season_games.reindex(prev_key).fillna(0).astype(int).set_axis(df.index)

    starts = real.groupby("season")["game_date"].min()
    season_start = df["season"].map(starts).fillna(df["game_date"])
    rest = df.groupby(player, sort=False)["game_date"].diff().dt.days

    parts.update(
        games_season=games_season,
        games_prev=games_prev,
        days_rest=rest.fillna(MAX_REST_DAYS).clip(upper=MAX_REST_DAYS),
        days_into_season=(df["game_date"] - season_start).dt.days.clip(lower=0),
    )
    for s in cols:
        parts[f"{s}_l5"] = l5[s]
        parts[f"{s}_l10"] = l10[s]
        parts[f"{s}_ewm"] = ewm[s]
        parts[f"{s}_season"] = season_mean[s]
        parts[f"{s}_prev"] = prev_mean[s]
    features = pd.DataFrame(parts)
    base = baseline(features)
    for s in cols:
        features[f"{s}_base"] = base[s]
    return features


def add_targets(features: pd.DataFrame, logs: pd.DataFrame) -> pd.DataFrame:
    """Per-game averages over each row's next HORIZON games in the same season.

    Also adds ``target_end_date``, the last game the target covers, so a backtest
    can keep training targets from reaching into its test period.
    """
    df = _sorted(logs)
    keys = [df["player_id"], df["season"]]
    reversed_df = df.iloc[::-1]
    reversed_keys = [k.iloc[::-1] for k in keys]
    future = (
        reversed_df[list(STATS)]
        .groupby(reversed_keys, sort=False)
        .rolling(HORIZON, min_periods=1)
        .mean()
        .droplevel([0, 1])
        .reindex(df.index)
    )
    count = (
        pd.Series(1, index=reversed_df.index)
        .groupby(reversed_keys, sort=False)
        .rolling(HORIZON, min_periods=1)
        .sum()
        .droplevel([0, 1])
        .reindex(df.index)
    )
    end = df.groupby(keys)["game_date"].shift(-(HORIZON - 1))
    end = end.fillna(df.groupby(keys)["game_date"].transform("max"))

    out = features.copy()
    for s in STATS:
        out[f"target_{s}"] = future[s].where(count >= MIN_TARGET_GAMES).to_numpy()
    out["target_end_date"] = end.to_numpy()
    return out


def upcoming_rows(logs: pd.DataFrame, as_of: date, season: str) -> pd.DataFrame:
    """One empty "next game" row per player seen this season or last."""
    recent = logs[logs["season"].isin([season, previous_season(season)])]
    last = recent.groupby("player_id")["game_date"].max()
    next_date = np.maximum(last + pd.Timedelta(days=1), pd.Timestamp(as_of))
    return pd.DataFrame(
        {
            "player_id": last.index,
            "game_id": None,
            "game_date": next_date.to_numpy(),
            "season": season,
            **{s: np.nan for s in STATS},
        }
    )


def projection_features(logs: pd.DataFrame, as_of: date, season: str) -> pd.DataFrame:
    """Features for each player's next game, plus their last game date."""
    upcoming = upcoming_rows(logs, as_of, season)
    if upcoming.empty:
        return pd.DataFrame(columns=["player_id", *FEATURES, "last_game_date"])
    features = build_features(pd.concat([logs, upcoming], ignore_index=True))
    features = features[features["game_id"].isna()].set_index("player_id")
    features["last_game_date"] = logs.groupby("player_id")["game_date"].max()
    return features.reset_index()
