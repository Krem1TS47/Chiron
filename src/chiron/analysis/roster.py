"""Summarize a roster's category strengths: strong, punt or neutral.

A roster's score in a category is the sum of its players' z-scores divided by
the square root of the roster's size. For a roster of players drawn at random
from the pool, that score is roughly standard normal, so it converts to the
share of same-size rosters this one beats. Every sentence in an explanation is
built from the numbers returned with it.
"""

import math
from dataclasses import asdict, dataclass, field

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from chiron.analysis.valuation import LeagueSettings, Pool, build_pool, z_scores
from chiron.categories import CATEGORIES, COUNTING, PERCENTAGES, PROJECTED_STATS
from chiron.db.models import Player, PlayerProjection, ProjectionRun

STRONG_PERCENTILE = 0.75
PUNT_PERCENTILE = 0.25
MAX_PLAYERS = 20
CONTRIBUTORS = 2

STRONG, NEUTRAL, PUNT = "strong", "neutral", "punt"


@dataclass
class Contributor:
    player_id: int
    full_name: str
    value: float  # per-game count, or the player's percentage
    attempts: float | None
    z: float


@dataclass
class CategorySummary:
    category: str
    label: str
    score: float
    percentile: float
    roster_value: float  # per-game total, or the roster's percentage
    average_value: float  # the same for an average roster of this size
    attempts: float | None  # roster attempts per game, for FG% and FT%
    helps: list[Contributor] = field(default_factory=list)
    hurts: list[Contributor] = field(default_factory=list)
    explanation: str = ""


@dataclass
class RosterSummary:
    players: list[dict]
    categories: list[CategorySummary]
    candidates: list[dict]
    unknown_ids: list[int]
    settings: LeagueSettings
    projection_run: dict
    assumptions: list[str]

    def by_label(self, label: str) -> list[str]:
        return [c.category for c in self.categories if c.label == label]

    def to_dict(self) -> dict:
        return {
            "players": self.players,
            "categories": [asdict(c) for c in self.categories],
            "strong": self.by_label(STRONG),
            "neutral": self.by_label(NEUTRAL),
            "punt": self.by_label(PUNT),
            "candidates": self.candidates,
            "unknown_ids": self.unknown_ids,
            "settings": asdict(self.settings),
            "projection_run": self.projection_run,
            "assumptions": self.assumptions,
        }


class NoProjections(LookupError):
    """There is no current projection run yet."""


def load_projections(session: Session) -> tuple[pd.DataFrame, ProjectionRun]:
    """The current run's projections, indexed by player id, with names and teams."""
    run = session.scalar(select(ProjectionRun).where(ProjectionRun.is_current))
    if run is None:
        raise NoProjections("No projections yet; run chiron-project")
    stmt = (
        select(
            PlayerProjection.player_id,
            Player.full_name,
            Player.team_abbrev,
            Player.position,
            PlayerProjection.games_season,
            *(getattr(PlayerProjection, s) for s in PROJECTED_STATS),
        )
        .join(Player, Player.id == PlayerProjection.player_id)
        .where(PlayerProjection.projection_run_id == run.id)
    )
    df = pd.read_sql(stmt, session.connection()).set_index("player_id")
    return df, run


def _percentile(score: float) -> float:
    return 0.5 * (1 + math.erf(score / math.sqrt(2)))


def _label(percentile: float) -> str:
    if percentile >= STRONG_PERCENTILE:
        return STRONG
    if percentile <= PUNT_PERCENTILE:
        return PUNT
    return NEUTRAL


def _contributor(row: pd.Series, category: str, z: float) -> Contributor:
    if category in PERCENTAGES:
        made, attempted = PERCENTAGES[category]
        value = row[made] / row[attempted] if row[attempted] else 0.0
        attempts = round(float(row[attempted]), 2)
    else:
        value, attempts = row[COUNTING[category]], None
    return Contributor(
        player_id=int(row.name),
        full_name=row["full_name"],
        value=round(float(value), 3),
        attempts=attempts,
        z=round(float(z), 2),
    )


def _fmt(category: str, value: float) -> str:
    return f"{value:.1%}" if category in PERCENTAGES else f"{value:.1f}"


def _who(category: str, people: list[Contributor]) -> str:
    if category in PERCENTAGES:
        shot = "FGA" if category == "FG%" else "FTA"
        parts = [f"{p.full_name} ({p.value:.1%} on {p.attempts:.1f} {shot})" for p in people]
    else:
        parts = [f"{p.full_name} ({p.value:.1f})" for p in people]
    return ", ".join(parts)


def _standing(percentile: float) -> str:
    if percentile > 0.99:
        return "ahead of nearly every roster this size (over 99%, estimated)"
    if percentile < 0.01:
        return "behind nearly every roster this size (over 99%, estimated)"
    return f"better than an estimated {percentile:.0%} of rosters this size"


def explain(c: CategorySummary, players: int) -> str:
    if c.category in PERCENTAGES:
        shot = "FGA" if c.category == "FG%" else "FTA"
        numbers = (
            f"your roster shoots {_fmt(c.category, c.roster_value)} on {c.attempts:.1f} {shot} "
            f"per game, against {_fmt(c.category, c.average_value)} for the rostered pool"
        )
    else:
        numbers = (
            f"your {players} players project {_fmt(c.category, c.roster_value)} per game "
            f"combined, against {_fmt(c.category, c.average_value)} for an average "
            f"{players}-player roster"
        )
    beats = _standing(c.percentile)
    if c.label == STRONG:
        text = f"{c.category} is a strength: {numbers}, {beats}."
        if c.helps:
            text += f" Led by {_who(c.category, c.helps)}."
    elif c.label == PUNT:
        text = f"{c.category} is a punt candidate: {numbers}, {beats}."
        if c.hurts:
            text += f" Weakest: {_who(c.category, c.hurts)}."
    else:
        text = f"{c.category} is neutral: {numbers}, {beats}."
    return text


def _assumptions(settings: LeagueSettings, run: ProjectionRun) -> list[str]:
    return [
        f"Projections are per game played over each player's next {run.horizon_games} games, "
        f"as of {run.as_of_date.isoformat()}.",
        "Every player is assumed to play the same number of games; injuries, rest and the "
        "weekly schedule are not counted.",
        f"Categories are compared with rosters drawn from the top {settings.pool_size} players "
        f"({settings.teams} teams x {settings.roster_size}), ranked by total value across all "
        "eight categories.",
        f"Strong means better than {STRONG_PERCENTILE:.0%} of same-size rosters from that pool; "
        f"punt means worse than {1 - PUNT_PERCENTILE:.0%}.",
    ]


def _player_rows(df: pd.DataFrame, z: pd.DataFrame) -> list[dict]:
    rows = []
    for pid, row in df.iterrows():
        per_game = {s: round(float(row[s]), 2) for s in PROJECTED_STATS}
        by_category = {category: per_game[stat] for category, stat in COUNTING.items()}
        for category, (made, attempted) in PERCENTAGES.items():
            by_category[category] = round(row[made] / row[attempted], 3) if row[attempted] else None
        rows.append(
            {
                "player_id": int(pid),
                "full_name": row["full_name"],
                "team_abbrev": row["team_abbrev"],
                "position": row["position"],
                "games_season": int(row["games_season"]),
                "per_game": per_game,
                "by_category": by_category,
                "z": {c: round(float(z.at[pid, c]), 2) for c in (*CATEGORIES, "total")},
            }
        )
    return rows


def summarize_category(
    category: str, roster: pd.DataFrame, z: pd.Series, pool: Pool
) -> CategorySummary:
    n = len(roster)
    score = float(z.sum() / math.sqrt(n))
    percentile = _percentile(score)
    if category in PERCENTAGES:
        made, attempted = PERCENTAGES[category]
        attempts = float(roster[attempted].sum())
        roster_value = float(roster[made].sum() / attempts) if attempts else 0.0
        average_value = pool.pct[category]
    else:
        attempts = None
        roster_value = float(roster[COUNTING[category]].sum())
        average_value = n * pool.per_player[category]
    order = z.sort_values()
    summary = CategorySummary(
        category=category,
        label=_label(percentile),
        score=round(score, 2),
        percentile=round(percentile, 3),
        roster_value=round(roster_value, 3),
        average_value=round(average_value, 3),
        attempts=round(attempts, 2) if attempts is not None else None,
        helps=[
            _contributor(roster.loc[p], category, order[p])
            for p in order.index[::-1][:CONTRIBUTORS]
        ],
        hurts=[_contributor(roster.loc[p], category, order[p]) for p in order.index[:CONTRIBUTORS]],
    )
    summary.explanation = explain(summary, n)
    return summary


def summarize_roster(
    projections: pd.DataFrame,
    run: ProjectionRun,
    roster_ids: list[int],
    candidate_ids: list[int] | None = None,
    settings: LeagueSettings | None = None,
) -> RosterSummary:
    settings = settings or LeagueSettings()
    roster_ids = list(dict.fromkeys(roster_ids))[:MAX_PLAYERS]
    candidate_ids = [c for c in dict.fromkeys(candidate_ids or []) if c not in roster_ids]
    candidate_ids = candidate_ids[:MAX_PLAYERS]
    unknown = [i for i in (*roster_ids, *candidate_ids) if i not in projections.index]
    roster = projections.loc[[i for i in roster_ids if i in projections.index]]
    candidates = projections.loc[[i for i in candidate_ids if i in projections.index]]

    pool = build_pool(projections, settings)
    z = z_scores(pd.concat([roster, candidates]), pool)
    categories = (
        [summarize_category(c, roster, z.loc[roster.index, c], pool) for c in CATEGORIES]
        if len(roster)
        else []
    )
    return RosterSummary(
        players=_player_rows(roster, z),
        categories=categories,
        candidates=_player_rows(candidates, z),
        unknown_ids=unknown,
        settings=settings,
        projection_run={
            "id": run.id,
            "as_of_date": run.as_of_date.isoformat(),
            "horizon_games": run.horizon_games,
        },
        assumptions=_assumptions(settings, run),
    )
