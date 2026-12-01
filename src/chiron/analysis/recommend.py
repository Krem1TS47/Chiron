"""Add and drop recommendations: swap a player in for a roster player.

The goal is as many strong categories as possible among the categories the user
counts (everything they don't punt). A category is strong when the roster beats
at least 75% of same-size rosters from the pool (see ``analysis.scoring``).

Swaps are ranked by that count first. Ties are broken by expected category wins:
the sum, over counted categories, of the share of rosters beaten, used as the
chance of winning that category against a typical opponent. A swap is only
recommended if it adds a strong category, or keeps the same number and raises
expected wins by at least MIN_GAIN, so a swap never costs a strong category.

Every player in the search is tried against every roster player, and each is
paired with the drop that leaves the best result. Players other than the user's
candidates are probably on another team, so they can only be swapped for a roster
player of equal caliber: overall values (sum of category z-scores) within
``caliber`` of each other. Nobody trades a star for a bench player. Candidates are
the user's free agents and can replace anyone.
"""

import math
from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from chiron.analysis.scoring import (
    STRONG_PERCENTILE,
    fmt,
    label_for,
    percentiles,
    roster_value,
)
from chiron.categories import CATEGORIES, PERCENTAGES

# Smallest gain in expected category wins worth recommending, when no category turns strong.
MIN_GAIN = 0.01
# Smallest change in share of rosters beaten that an explanation mentions.
MENTION = 0.01
LIMIT = 5
MAX_LIMIT = 20
# Largest gap in overall value between the player added and the one given up, for
# players who aren't candidates. In the middle of the pool, 1.0 is about 20 places.
CALIBER = 1.0


@dataclass
class CategoryChange:
    category: str
    counted: bool
    before: float
    after: float
    attempts_before: float | None
    attempts_after: float | None
    percentile_before: float
    percentile_after: float
    label_before: str
    label_after: str

    @property
    def change(self) -> float:
        return self.percentile_after - self.percentile_before


@dataclass
class Recommendation:
    add: dict
    drop: dict
    add_value: float
    drop_value: float
    free_agent: bool  # a candidate: no caliber match needed
    strong_before: int
    strong_after: int
    expected_wins_before: float
    expected_wins_after: float
    counted_categories: int
    changes: list[CategoryChange]
    becomes_strong: list[str] = field(default_factory=list)
    gains: list[str] = field(default_factory=list)
    costs: list[str] = field(default_factory=list)
    tradeoffs: list[str] = field(default_factory=list)
    explanation: str = ""

    @property
    def gain(self) -> float:
        return self.expected_wins_after - self.expected_wins_before

    def to_dict(self) -> dict:
        data = asdict(self)
        data["gain"] = round(self.gain, 3)
        for change, item in zip(self.changes, data["changes"], strict=True):
            item["change"] = round(change.change, 3)
        return data


def expected_wins(shares: dict[str, float], punts: frozenset[str]) -> float:
    return sum(share for category, share in shares.items() if category not in punts)


def strong_count(shares: dict[str, float], punts: frozenset[str]) -> int:
    return sum(
        1 for category, share in shares.items()
        if category not in punts and share >= STRONG_PERCENTILE
    )  # fmt: skip


def _player(row: pd.Series, candidates: set[int]) -> dict:
    return {
        "player_id": int(row.name),
        "full_name": row["full_name"],
        "team": row["team_abbrev"],
        "position": row["position"],
        "is_candidate": int(row.name) in candidates,
    }


def _share(share: float) -> str:
    if share < 0.005:
        return "<1%"
    if share > 0.995:
        return ">99%"
    return f"{share:.0%}"


def _describe(c: CategoryChange) -> str:
    unit = "" if c.category in PERCENTAGES else " per game"
    return (
        f"{c.category} {fmt(c.category, c.before)} → {fmt(c.category, c.after)}{unit} "
        f"({_share(c.percentile_before)} → {_share(c.percentile_after)} of rosters)"
    )


def explain(rec: Recommendation) -> None:
    """Fill in gains, costs, tradeoffs and the explanation from the numbers."""
    counted = [c for c in rec.changes if c.counted]
    gains = sorted((c for c in counted if c.change >= MENTION), key=lambda c: -c.change)
    costs = sorted((c for c in counted if c.change <= -MENTION), key=lambda c: c.change)
    rec.gains = [_describe(c) for c in gains]
    rec.costs = [_describe(c) for c in costs]
    rec.becomes_strong = [
        c.category for c in counted if c.label_after == "strong" and c.label_before != "strong"
    ]

    for c in counted:
        if c.label_before != c.label_after:
            rec.tradeoffs.append(f"{c.category} moves from {c.label_before} to {c.label_after}.")
    for c in rec.changes:
        if not c.counted and abs(c.change) >= MENTION:
            rec.tradeoffs.append(
                f"{c.category} changes ({fmt(c.category, c.before)} → "
                f"{fmt(c.category, c.after)}) but is not counted because you punt it."
            )

    add, drop, n = rec.add["full_name"], rec.drop["full_name"], rec.counted_categories
    if rec.strong_after != rec.strong_before:
        strong = (
            f"strong categories go from {rec.strong_before} to {rec.strong_after} of {n} "
            f"({', '.join(rec.becomes_strong)} "
            f"{'becomes' if len(rec.becomes_strong) == 1 else 'become'} strong)"
        )
    else:
        strong = f"strong categories stay at {rec.strong_before} of {n}"
    move = f"Add {add}, drop {drop}" if rec.free_agent else f"Trade {drop} for {add}"
    text = (
        f"{move}: {strong}; expected category wins go from "
        f"{rec.expected_wins_before:.2f} to {rec.expected_wins_after:.2f} ({rec.gain:+.2f})."
    )
    if rec.free_agent:
        text += f" {add} is one of your candidates, so no equal-value trade is needed."
    else:
        text += f" Equal caliber: overall value {rec.add_value:+.1f} for {rec.drop_value:+.1f}."
    if rec.gains:
        text += " Gains: " + "; ".join(rec.gains) + "."
    if rec.costs:
        text += " Costs: " + "; ".join(rec.costs) + "."
    else:
        text += " No counted category gets noticeably worse."
    rec.explanation = text


def _changes(
    roster: pd.DataFrame,
    swapped: pd.DataFrame,
    before: dict[str, float],
    after: dict[str, float],
    punts: frozenset[str],
) -> list[CategoryChange]:
    changes = []
    for c in CATEGORIES:
        value_before, attempts_before = roster_value(roster, c)
        value_after, attempts_after = roster_value(swapped, c)
        changes.append(
            CategoryChange(
                category=c,
                counted=c not in punts,
                before=round(value_before, 3),
                after=round(value_after, 3),
                attempts_before=round(attempts_before, 2) if attempts_before is not None else None,
                attempts_after=round(attempts_after, 2) if attempts_after is not None else None,
                percentile_before=round(before[c], 3),
                percentile_after=round(after[c], 3),
                label_before=label_for(before[c]),
                label_after=label_for(after[c]),
            )
        )
    return changes


def recommend_swaps(
    roster: pd.DataFrame,
    pool: pd.DataFrame,
    z: pd.DataFrame,
    punts: frozenset[str] = frozenset(),
    limit: int = LIMIT,
    candidates: set[int] | None = None,
    caliber: float | None = CALIBER,
) -> list[Recommendation]:
    """The best drop for each player in ``pool``, ranked by strong categories, then wins.

    ``z`` holds z-scores (and ``total``, overall value) for every roster player and
    every player in ``pool``. ``candidates`` are the user's free agents; anyone else
    can only replace a roster player whose overall value is within ``caliber``
    (None for no limit). Returns at most ``limit`` swaps, only ones that improve
    the roster; an empty list means none does.
    """
    candidates = candidates or set()
    pool = pool.drop(index=roster.index, errors="ignore")
    if roster.empty or pool.empty:
        return []
    n, cats = len(roster), list(CATEGORIES)
    counted = np.array([c not in punts for c in cats])
    z_roster = z.loc[roster.index, cats].to_numpy()
    z_pool = z.loc[pool.index, cats].to_numpy()
    base = z_roster.sum(axis=0)

    before = dict(zip(cats, percentiles(base / math.sqrt(n)), strict=True))
    strong_before, wins_before = strong_count(before, punts), expected_wins(before, punts)

    # Every (add, drop) pair at once: shape (players in pool, roster players, categories).
    shares = percentiles((base - z_roster[None, :, :] + z_pool[:, None, :]) / math.sqrt(n))
    strong = ((shares >= STRONG_PERCENTILE) & counted).sum(axis=2)
    wins = (shares * counted).sum(axis=2)
    key = strong * (len(cats) + 1) + wins  # strong count first, then expected wins

    value_roster = z.loc[roster.index, "total"].to_numpy()
    value_pool = z.loc[pool.index, "total"].to_numpy()
    allowed = np.ones(key.shape, dtype=bool)
    if caliber is not None:
        free = pool.index.isin(list(candidates))
        allowed = free[:, None] | (np.abs(value_pool[:, None] - value_roster[None, :]) <= caliber)
    key = np.where(allowed, key, -np.inf)

    best_drop = key.argmax(axis=1)
    rows = np.arange(len(pool))
    best_strong, best_wins = strong[rows, best_drop], wins[rows, best_drop]
    improves = allowed[rows, best_drop] & (
        (best_strong > strong_before)
        | ((best_strong == strong_before) & (best_wins - wins_before >= MIN_GAIN))
    )
    order = [i for i in np.argsort(-key[rows, best_drop], kind="stable") if improves[i]]

    recommendations = []
    for i in order[:limit]:
        add, drop = pool.index[i], roster.index[best_drop[i]]
        after = dict(zip(cats, shares[i, best_drop[i]], strict=True))
        swapped = pd.concat([roster.drop(index=drop), pool.loc[[add]]])
        rec = Recommendation(
            add=_player(pool.loc[add], candidates),
            drop=_player(roster.loc[drop], candidates),
            add_value=round(float(value_pool[i]), 2),
            drop_value=round(float(value_roster[best_drop[i]]), 2),
            free_agent=int(add) in candidates,
            strong_before=strong_before,
            strong_after=int(best_strong[i]),
            expected_wins_before=round(wins_before, 3),
            expected_wins_after=round(float(best_wins[i]), 3),
            counted_categories=len(cats) - len(punts),
            changes=_changes(roster, swapped, before, after, punts),
        )
        explain(rec)
        recommendations.append(rec)
    return recommendations
