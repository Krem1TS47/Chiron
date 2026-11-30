"""Per-category player values against the pool a league would roster.

A player's value in a category is a z-score: how far their projected per-game
number is from the average rostered player, in that category's standard
deviations. The pool is the ``teams * roster_size`` best players by total value,
found in two passes (rank against everyone, then re-measure against the top).

FG% and FT% are valued by impact, ``(player % - pool %) * attempts``, which is
how much a player moves a team's percentage: a 60% shooter on 2 attempts
matters less than a 52% shooter on 18.
"""

from dataclasses import dataclass

import pandas as pd

from chiron.categories import CATEGORIES, COUNTING, PERCENTAGES


@dataclass(frozen=True)
class LeagueSettings:
    teams: int = 12
    roster_size: int = 13

    @property
    def pool_size(self) -> int:
        return self.teams * self.roster_size


@dataclass(frozen=True)
class Pool:
    """Reference numbers for the rostered pool."""

    player_ids: frozenset[int]
    mean: dict[str, float]  # per category, raw value (count or impact)
    sd: dict[str, float]
    pct: dict[str, float]  # pool FG% and FT%: total makes / total attempts
    per_player: dict[str, float]  # average per-game count; for FG%/FT%, attempts


def raw_values(projections: pd.DataFrame, pct: dict[str, float]) -> pd.DataFrame:
    """Counting stats as-is; percentages as impact against ``pct``."""
    out = {category: projections[stat] for category, stat in COUNTING.items()}
    for category, (made, attempted) in PERCENTAGES.items():
        out[category] = projections[made] - pct[category] * projections[attempted]
    return pd.DataFrame(out, index=projections.index)


def _measure(projections: pd.DataFrame) -> Pool:
    pct = {}
    for category, (made, attempted) in PERCENTAGES.items():
        attempts = projections[attempted].sum()
        pct[category] = float(projections[made].sum() / attempts) if attempts else 0.0
    raw = raw_values(projections, pct)
    per_player = {category: float(projections[stat].mean()) for category, stat in COUNTING.items()}
    per_player.update(
        {category: float(projections[att].mean()) for category, (_, att) in PERCENTAGES.items()}
    )
    return Pool(
        player_ids=frozenset(int(i) for i in projections.index),
        mean={c: float(raw[c].mean()) for c in CATEGORIES},
        sd={c: float(raw[c].std(ddof=0)) or 1.0 for c in CATEGORIES},
        pct=pct,
        per_player=per_player,
    )


def z_scores(projections: pd.DataFrame, pool: Pool) -> pd.DataFrame:
    raw = raw_values(projections, pool.pct)
    z = pd.DataFrame(
        {c: (raw[c] - pool.mean[c]) / pool.sd[c] for c in CATEGORIES}, index=projections.index
    )
    z["total"] = z[list(CATEGORIES)].sum(axis=1)
    return z


def build_pool(projections: pd.DataFrame, settings: LeagueSettings) -> Pool:
    """The top ``pool_size`` players who have played this season, by total value.

    ``projections`` is indexed by player id. Players with no game this season
    (injured, unsigned, retired) are left out of the pool but can still be valued.
    """
    eligible = projections[projections["games_season"] > 0]
    if len(eligible) < settings.pool_size:
        eligible = projections
    first = z_scores(eligible, _measure(eligible))
    top = first["total"].nlargest(settings.pool_size).index
    return _measure(eligible.loc[top])
