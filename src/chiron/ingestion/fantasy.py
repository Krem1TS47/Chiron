import pandas as pd

from chiron.ingestion.schemas import FantasyScoringRules, PlayerGameStatSchema

_RULE_COLUMNS = ("points", "rebounds", "assists", "steals", "blocks", "turnovers", "fg3_made")


def compute_fantasy_points(
    stat: PlayerGameStatSchema,
    rules: FantasyScoringRules | None = None,
) -> float:
    rules = rules or FantasyScoringRules()
    return sum((getattr(stat, col) or 0) * getattr(rules, col) for col in _RULE_COLUMNS)


def fantasy_points_frame(df: pd.DataFrame, rules: FantasyScoringRules | None = None) -> pd.Series:
    """Vectorised ``compute_fantasy_points`` over a frame of box score columns."""
    rules = rules or FantasyScoringRules()
    return sum(df[col].fillna(0).astype(float) * getattr(rules, col) for col in _RULE_COLUMNS)
