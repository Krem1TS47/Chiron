"""How a roster's category numbers turn into scores, percentiles and labels.

A roster's score in a category is the sum of its players' z-scores divided by
the square root of the roster's size. For a roster of players drawn at random
from the pool, that score is roughly standard normal, so it converts to the
share of same-size rosters this one beats.
"""

import math

import numpy as np
import pandas as pd

from chiron.categories import COUNTING, PERCENTAGES

STRONG_PERCENTILE = 0.75
PUNT_PERCENTILE = 0.25

STRONG, NEUTRAL, PUNT = "strong", "neutral", "punt"


def roster_score(z_sum: float, players: int) -> float:
    return z_sum / math.sqrt(players) if players else 0.0


def percentile(score: float) -> float:
    """Estimated share of same-size rosters from the pool that this score beats."""
    return 0.5 * (1 + math.erf(score / math.sqrt(2)))


_erf = np.frompyfunc(math.erf, 1, 1)


def percentiles(scores: np.ndarray) -> np.ndarray:
    """``percentile`` for an array of scores."""
    return 0.5 * (1 + _erf(np.asarray(scores) / math.sqrt(2)).astype(float))


def label_for(share: float) -> str:
    if share >= STRONG_PERCENTILE:
        return STRONG
    if share <= PUNT_PERCENTILE:
        return PUNT
    return NEUTRAL


def roster_value(roster: pd.DataFrame, category: str) -> tuple[float, float | None]:
    """Per-game total, or the roster's percentage and its attempts per game."""
    if category in PERCENTAGES:
        made, attempted = PERCENTAGES[category]
        attempts = float(roster[attempted].sum())
        return (float(roster[made].sum() / attempts) if attempts else 0.0), attempts
    return float(roster[COUNTING[category]].sum()), None


def fmt(category: str, value: float) -> str:
    return f"{value:.1%}" if category in PERCENTAGES else f"{value:.1f}"


def shot_type(category: str) -> str:
    return "FGA" if category == "FG%" else "FTA"
