"""The eight head-to-head categories and the box score stats behind them."""

# Category -> per-game stat summed over a matchup.
COUNTING = {
    "PTS": "points",
    "REB": "rebounds",
    "AST": "assists",
    "STL": "steals",
    "BLK": "blocks",
    "3PM": "fg3_made",
}

# Category -> (makes, attempts). A team's percentage is total makes over total
# attempts, so these are projected as volumes, never as per-player averages.
PERCENTAGES = {
    "FG%": ("fg_made", "fg_attempted"),
    "FT%": ("ft_made", "ft_attempted"),
}

CATEGORIES = (*COUNTING, *PERCENTAGES)

# Every stat Chiron projects per game. Minutes are not a category but explain the rest.
PROJECTED_STATS = (
    "minutes",
    *COUNTING.values(),
    *(stat for pair in PERCENTAGES.values() for stat in pair),
)
