"""Add and drop recommendations: swap a candidate in for a roster player.

Swaps are ranked by expected category wins: the sum, over the categories that
count, of the share of same-size rosters the roster beats in each one (see
``analysis.scoring``). That share is used as the chance of winning the
category against a typical opponent. Because it flattens out at both ends, a
swap gains little by adding to a category the roster already dominates or is far
behind in, which is how punting works without a special rule. Categories the
user punts on purpose are left out of the count entirely.

Each candidate is paired with the drop that helps most, so the list shows the
best move for every available player.
"""

from dataclasses import asdict, dataclass, field

import pandas as pd

from chiron.analysis.scoring import fmt, label_for, percentile, roster_score, roster_value
from chiron.categories import CATEGORIES, PERCENTAGES

# Smallest gain in expected category wins worth recommending.
MIN_GAIN = 0.01
# Smallest change in share of rosters beaten that an explanation mentions.
MENTION = 0.01
LIMIT = 5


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
    expected_wins_before: float
    expected_wins_after: float
    counted_categories: int
    changes: list[CategoryChange]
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


def _shares(z_sums: dict[str, float], players: int) -> dict[str, float]:
    return {c: percentile(roster_score(z_sums[c], players)) for c in CATEGORIES}


def _player(row: pd.Series) -> dict:
    return {"player_id": int(row.name), "full_name": row["full_name"], "team": row["team_abbrev"]}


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


def explain(rec: Recommendation, punts: frozenset[str]) -> None:
    """Fill in gains, costs, tradeoffs and the explanation from the numbers."""
    counted = [c for c in rec.changes if c.counted]
    gains = sorted((c for c in counted if c.change >= MENTION), key=lambda c: -c.change)
    costs = sorted((c for c in counted if c.change <= -MENTION), key=lambda c: c.change)
    rec.gains = [_describe(c) for c in gains]
    rec.costs = [_describe(c) for c in costs]

    for c in counted:
        if c.label_before != c.label_after:
            rec.tradeoffs.append(f"{c.category} moves from {c.label_before} to {c.label_after}.")
    for c in rec.changes:
        if not c.counted and abs(c.change) >= MENTION:
            rec.tradeoffs.append(
                f"{c.category} changes ({fmt(c.category, c.before)} → "
                f"{fmt(c.category, c.after)}) but is not counted because you punt it."
            )

    add, drop = rec.add["full_name"], rec.drop["full_name"]
    text = (
        f"Add {add}, drop {drop}: expected category wins go from "
        f"{rec.expected_wins_before:.2f} to {rec.expected_wins_after:.2f} of "
        f"{rec.counted_categories} ({rec.gain:+.2f})."
    )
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
    candidates: pd.DataFrame,
    z: pd.DataFrame,
    punts: frozenset[str] = frozenset(),
    limit: int = LIMIT,
) -> list[Recommendation]:
    """The best drop for each candidate, ranked by gain in expected category wins.

    ``z`` holds z-scores for every roster player and candidate. Only swaps that
    gain at least MIN_GAIN are returned; an empty list means no candidate helps.
    """
    if roster.empty or candidates.empty:
        return []
    n = len(roster)
    base = {c: float(z.loc[roster.index, c].sum()) for c in CATEGORIES}
    before = _shares(base, n)
    wins_before = expected_wins(before, punts)

    best: list[tuple[float, int, int, dict[str, float]]] = []
    for add in candidates.index:
        options = []
        for drop in roster.index:
            sums = {c: base[c] - z.at[drop, c] + z.at[add, c] for c in CATEGORIES}
            after = _shares(sums, n)
            options.append((expected_wins(after, punts), drop, after))
        wins_after, drop, after = max(options, key=lambda o: o[0])
        if wins_after - wins_before >= MIN_GAIN:
            best.append((wins_after, add, drop, after))
    best.sort(key=lambda b: -b[0])

    recommendations = []
    for wins_after, add, drop, after in best[:limit]:
        swapped = pd.concat([roster.drop(index=drop), candidates.loc[[add]]])
        rec = Recommendation(
            add=_player(candidates.loc[add]),
            drop=_player(roster.loc[drop]),
            expected_wins_before=round(wins_before, 3),
            expected_wins_after=round(wins_after, 3),
            counted_categories=len(CATEGORIES) - len(punts),
            changes=_changes(roster, swapped, before, after, punts),
        )
        explain(rec, punts)
        recommendations.append(rec)
    return recommendations
