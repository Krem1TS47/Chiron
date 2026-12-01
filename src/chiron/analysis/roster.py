"""Summarize a roster's category strengths: strong, punt or neutral.

Scores and labels come from ``analysis.scoring``. Every sentence in an
explanation is built from the numbers returned with it.
"""

from dataclasses import asdict, dataclass, field
from datetime import timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from chiron.analysis.recommend import (
    CALIBER,
    LIMIT,
    MAX_LIMIT,
    Recommendation,
    expected_wins,
    recommend_swaps,
    strong_count,
)
from chiron.analysis.scoring import (
    NEUTRAL,
    PUNT,
    PUNT_PERCENTILE,
    STRONG,
    STRONG_PERCENTILE,
    fmt,
    label_for,
    percentile,
    roster_score,
    roster_value,
    shot_type,
)
from chiron.analysis.valuation import LeagueSettings, Pool, build_pool, z_scores
from chiron.categories import CATEGORIES, COUNTING, PERCENTAGES, PROJECTED_STATS
from chiron.db.models import Player, PlayerProjection, ProjectionRun

MAX_PLAYERS = 20
CONTRIBUTORS = 2
# Searching all players skips anyone without a game in this many days (likely injured or out).
RECENT_DAYS = 14
ALL, CANDIDATES = "all", "candidates"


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
    punts: list[str] = field(default_factory=list)
    expected_wins: float | None = None
    strong_count: int | None = None
    recommendation_source: str = ALL
    searched_players: int = 0
    caliber: float | None = CALIBER
    recommendations: list[Recommendation] = field(default_factory=list)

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
            "punts": self.punts,
            "expected_wins": self.expected_wins,
            "strong_count": self.strong_count,
            "counted_categories": len(CATEGORIES) - len(self.punts),
            "recommendation_source": self.recommendation_source,
            "searched_players": self.searched_players,
            "caliber": self.caliber,
            "recommendations": [r.to_dict() for r in self.recommendations],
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
            PlayerProjection.last_game_date,
            *(getattr(PlayerProjection, s) for s in PROJECTED_STATS),
        )
        .join(Player, Player.id == PlayerProjection.player_id)
        .where(PlayerProjection.projection_run_id == run.id)
    )
    df = pd.read_sql(stmt, session.connection()).set_index("player_id")
    return df, run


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


def _who(category: str, people: list[Contributor]) -> str:
    if category in PERCENTAGES:
        shot = shot_type(category)
        parts = [f"{p.full_name} ({p.value:.1%} on {p.attempts:.1f} {shot})" for p in people]
    else:
        parts = [f"{p.full_name} ({p.value:.1f})" for p in people]
    return ", ".join(parts)


def _standing(share: float) -> str:
    if share > 0.99:
        return "ahead of nearly every roster this size (over 99%, estimated)"
    if share < 0.01:
        return "behind nearly every roster this size (over 99%, estimated)"
    return f"better than an estimated {share:.0%} of rosters this size"


def explain(c: CategorySummary, players: int) -> str:
    if c.category in PERCENTAGES:
        numbers = (
            f"your roster shoots {fmt(c.category, c.roster_value)} on {c.attempts:.1f} "
            f"{shot_type(c.category)} per game, against {fmt(c.category, c.average_value)} "
            "for the rostered pool"
        )
    else:
        numbers = (
            f"your {players} players project {fmt(c.category, c.roster_value)} per game "
            f"combined, against {fmt(c.category, c.average_value)} for an average "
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
        "Recommendations aim for as many strong categories as possible among the ones you "
        "don't punt, then for more expected category wins. A swap that would cost a strong "
        "category is never recommended.",
        "Expected category wins treat the share of rosters you beat in a category as your chance "
        "of winning it against a typical opponent; weekly swings and how categories move "
        "together are not modelled.",
        f"Searching all players skips anyone without a game in the {RECENT_DAYS} days before "
        f"{run.as_of_date.isoformat()}. Players who aren't your candidates are treated as on "
        "another team, so they are only matched with a roster player of equal caliber: overall "
        "values (sum of the eight category z-scores) within the caliber range. Your candidates "
        "are treated as free agents and can replace anyone. Any roster player can be dropped.",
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


def search_pool(
    projections: pd.DataFrame, run: ProjectionRun, roster: pd.DataFrame, candidates: pd.DataFrame
) -> pd.DataFrame:
    """Players to try adding: everyone recently active and not rostered, plus the candidates."""
    active = projections["games_season"] > 0
    if "last_game_date" in projections:
        recent = pd.to_datetime(projections["last_game_date"]) >= pd.Timestamp(
            run.as_of_date - timedelta(days=RECENT_DAYS)
        )
        active &= recent
    pool = projections[active & ~projections.index.isin(roster.index)]
    return pd.concat([candidates, pool.drop(index=candidates.index, errors="ignore")])


def summarize_category(
    category: str, roster: pd.DataFrame, z: pd.Series, pool: Pool
) -> CategorySummary:
    n = len(roster)
    score = roster_score(float(z.sum()), n)
    share = percentile(score)
    value, attempts = roster_value(roster, category)
    if category in PERCENTAGES:
        average_value = pool.pct[category]
    else:
        average_value = n * pool.per_player[category]
    order = z.sort_values()
    summary = CategorySummary(
        category=category,
        label=label_for(share),
        score=round(score, 2),
        percentile=round(share, 3),
        roster_value=round(value, 3),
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
    punts: list[str] | None = None,
    limit: int = LIMIT,
    source: str = ALL,
    caliber: float | None = CALIBER,
) -> RosterSummary:
    """``source`` is where recommended adds come from: ALL players or only the CANDIDATES."""
    settings = settings or LeagueSettings()
    limit = min(max(limit, 1), MAX_LIMIT)
    source = CANDIDATES if source == CANDIDATES else ALL
    punted = frozenset(c for c in punts or [] if c in CATEGORIES)
    if len(punted) == len(CATEGORIES):
        punted = frozenset()  # Punting everything leaves nothing to compare.
    roster_ids = list(dict.fromkeys(roster_ids))[:MAX_PLAYERS]
    candidate_ids = [c for c in dict.fromkeys(candidate_ids or []) if c not in roster_ids]
    candidate_ids = candidate_ids[:MAX_PLAYERS]
    unknown = [i for i in (*roster_ids, *candidate_ids) if i not in projections.index]
    roster = projections.loc[[i for i in roster_ids if i in projections.index]]
    candidates = projections.loc[[i for i in candidate_ids if i in projections.index]]

    pool = build_pool(projections, settings)
    z = z_scores(projections, pool)
    search = (
        candidates if source == CANDIDATES else search_pool(projections, run, roster, candidates)
    )
    categories = (
        [summarize_category(c, roster, z.loc[roster.index, c], pool) for c in CATEGORIES]
        if len(roster)
        else []
    )
    shares = {c.category: c.percentile for c in categories}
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
        punts=[c for c in CATEGORIES if c in punted],
        expected_wins=round(expected_wins(shares, punted), 3) if categories else None,
        strong_count=strong_count(shares, punted) if categories else None,
        recommendation_source=source,
        searched_players=len(search) if len(roster) else 0,
        caliber=caliber,
        recommendations=recommend_swaps(
            roster,
            search,
            z,
            punted,
            limit,
            candidates={int(i) for i in candidates.index},
            caliber=caliber,
        ),
    )
