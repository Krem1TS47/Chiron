from datetime import date

import numpy as np
import pandas as pd
import pytest

from chiron.analysis import roster as roster_mod
from chiron.analysis.roster import NEUTRAL, PUNT, STRONG, summarize_roster
from chiron.analysis.valuation import LeagueSettings, build_pool, raw_values, z_scores
from chiron.categories import CATEGORIES
from chiron.db.models import ProjectionRun

RUN = ProjectionRun(id=1, as_of_date=date(2026, 11, 30), horizon_games=10)
SMALL = LeagueSettings(teams=4, roster_size=10)


def make_projections(n: int = 120, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    fga = rng.uniform(4, 20, n)
    fta = rng.uniform(1, 8, n)
    df = pd.DataFrame(
        {
            "full_name": [f"Player {i}" for i in range(n)],
            "team_abbrev": "T",
            "position": "G",
            "games_season": 10,
            "minutes": rng.uniform(15, 36, n),
            "points": rng.uniform(5, 30, n),
            "rebounds": rng.uniform(2, 12, n),
            "assists": rng.uniform(1, 9, n),
            "steals": rng.uniform(0.3, 2, n),
            "blocks": rng.uniform(0.1, 2.5, n),
            "fg3_made": rng.uniform(0, 4, n),
            "fg_attempted": fga,
            "fg_made": fga * rng.uniform(0.40, 0.60, n),
            "ft_attempted": fta,
            "ft_made": fta * rng.uniform(0.6, 0.92, n),
        },
        index=pd.Index(range(1000, 1000 + n), name="player_id"),
    )
    return df


def test_pool_is_the_top_players_and_centres_their_values():
    df = make_projections()
    pool = build_pool(df, SMALL)
    assert len(pool.player_ids) == SMALL.pool_size
    z = z_scores(df.loc[sorted(pool.player_ids)], pool)
    for c in CATEGORIES:
        assert z[c].mean() == pytest.approx(0, abs=1e-9)
        assert z[c].std(ddof=0) == pytest.approx(1)
    outside = df.index.difference(sorted(pool.player_ids))
    assert z_scores(df.loc[outside], pool)["total"].max() < z["total"].max()


def test_players_who_have_not_played_this_season_stay_out_of_the_pool():
    df = make_projections()
    best = z_scores(df, build_pool(df, SMALL))["total"].idxmax()
    df.loc[best, "games_season"] = 0
    assert best not in build_pool(df, SMALL).player_ids


def test_percentage_value_is_volume_weighted_impact():
    df = pd.DataFrame(
        {
            "points": 0.0, "rebounds": 0.0, "assists": 0.0, "steals": 0.0, "blocks": 0.0,
            "fg3_made": 0.0, "ft_made": 0.0, "ft_attempted": 0.0,
            "fg_made": [1.2, 9.36, 5.0], "fg_attempted": [2.0, 18.0, 10.0],
        }
    )  # fmt: skip
    raw = raw_values(df, {"FG%": 0.5, "FT%": 0.8})["FG%"]
    # 60% on 2 attempts moves a team less than 52% on 18; a 50% shooter moves it not at all.
    assert raw[0] == pytest.approx(0.2) and raw[1] == pytest.approx(0.36)
    assert raw[1] > raw[0] and raw[2] == 0


def _ids(df, column, n=SMALL.roster_size, largest=True):
    ranked = df[column].nlargest(n) if largest else df[column].nsmallest(n)
    return [int(i) for i in ranked.index]


def test_roster_of_rebounders_is_strong_in_rebounds():
    df = make_projections()
    summary = summarize_roster(df, RUN, _ids(df, "rebounds"), settings=SMALL)
    reb = next(c for c in summary.categories if c.category == "REB")
    assert reb.label == STRONG and reb.percentile >= 0.75
    assert reb.roster_value == pytest.approx(df.loc[_ids(df, "rebounds"), "rebounds"].sum(), 1e-3)
    assert reb.helps[0].value >= reb.helps[1].value
    assert "REB is a strength" in reb.explanation
    assert f"{reb.roster_value:.1f}" in reb.explanation


def test_roster_of_poor_free_throw_shooters_is_a_ft_punt():
    df = make_projections()
    df["ft_pct"] = df["ft_made"] / df["ft_attempted"]
    ids = _ids(df, "ft_pct", largest=False)
    ft = next(
        c for c in summarize_roster(df, RUN, ids, settings=SMALL).categories if c.category == "FT%"
    )
    assert ft.label == PUNT
    assert ft.roster_value == pytest.approx(
        df.loc[ids, "ft_made"].sum() / df.loc[ids, "ft_attempted"].sum(), 1e-3
    )
    assert "punt candidate" in ft.explanation and "FTA" in ft.explanation


def test_labels_follow_the_percentile_thresholds():
    assert roster_mod._label(0.80) == STRONG
    assert roster_mod._label(0.50) == NEUTRAL
    assert roster_mod._label(0.20) == PUNT


def test_extreme_standings_read_naturally():
    assert "nearly every" in roster_mod._standing(0.999)
    assert roster_mod._standing(0.42) == "better than an estimated 42% of rosters this size"


def test_inputs_are_cleaned():
    df = make_projections()
    a, b, c = (int(i) for i in df.index[:3])
    summary = summarize_roster(df, RUN, [a, a, b, 9], candidate_ids=[b, c, c], settings=SMALL)
    assert [p["player_id"] for p in summary.players] == [a, b]
    assert [p["player_id"] for p in summary.candidates] == [c]  # b is already rostered
    assert summary.unknown_ids == [9]
    assert len(summary.categories) == len(CATEGORIES)
    assert any("same number of games" in a for a in summary.assumptions)


def test_empty_roster_has_no_categories():
    summary = summarize_roster(make_projections(), RUN, [], settings=SMALL)
    assert summary.categories == [] and summary.to_dict()["strong"] == []
