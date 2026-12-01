from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from chiron.analysis import recommend
from chiron.analysis import roster as roster_mod
from chiron.analysis.roster import ALL, CANDIDATES, RECENT_DAYS, summarize_roster
from chiron.analysis.scoring import NEUTRAL, PUNT, STRONG, label_for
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
    assert label_for(0.80) == STRONG
    assert label_for(0.50) == NEUTRAL
    assert label_for(0.20) == PUNT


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


def _weakest(df, n=SMALL.roster_size):
    z = z_scores(df, build_pool(df, SMALL))
    return [int(i) for i in z["total"].nsmallest(n).index], z


def _key(summary):
    return summary.strong_count, summary.expected_wins


def test_a_clearly_better_candidate_is_recommended_for_the_best_drop():
    df = make_projections()
    roster_ids, z = _weakest(df)
    best = int(z["total"].idxmax())
    summary = summarize_roster(df, RUN, roster_ids, [best], SMALL, source=CANDIDATES)
    (rec,) = summary.recommendations
    assert rec.add["player_id"] == best and rec.add["is_candidate"]
    assert rec.strong_before == summary.strong_count
    assert rec.expected_wins_before == pytest.approx(summary.expected_wins, abs=1e-3)

    # The chosen drop leaves the most strong categories, then the most expected wins,
    # and the fast search agrees with re-summarizing the swapped roster.
    def after(drop):
        swapped = [best if i == drop else i for i in roster_ids]
        return _key(summarize_roster(df, RUN, swapped, settings=SMALL))

    chosen = after(rec.drop["player_id"])
    assert chosen[0] == rec.strong_after
    assert chosen[1] == pytest.approx(rec.expected_wins_after, abs=1e-3)
    assert all(after(d) <= (chosen[0], chosen[1] + 1e-9) for d in roster_ids)

    assert rec.explanation.startswith(f"Add Player {best - 1000}, drop ")
    assert rec.gains and rec.gains[0] in rec.explanation


def test_recommendations_aim_for_more_strong_categories():
    df = make_projections()
    roster_ids, _ = _weakest(df)
    summary = summarize_roster(df, RUN, roster_ids, settings=SMALL, limit=8, caliber=None)
    recs = summary.recommendations
    assert len(recs) == 8 and summary.recommendation_source == ALL
    assert summary.searched_players == len(df) - len(roster_ids)
    keys = [(r.strong_after, r.expected_wins_after) for r in recs]
    assert keys == sorted(keys, reverse=True)
    assert len({r.add["player_id"] for r in recs}) == len(recs)
    assert not {r.add["player_id"] for r in recs} & set(roster_ids)
    for r in recs:
        # Never costs a strong category; without a new one it must raise expected wins.
        assert r.strong_after > r.strong_before or (
            r.strong_after == r.strong_before and r.gain >= recommend.MIN_GAIN
        )
    top = recs[0]
    if top.strong_after > top.strong_before:
        assert top.becomes_strong
        assert f"strong categories go from {top.strong_before} to {top.strong_after}" in (
            top.explanation
        )


def test_recommendation_count_is_limited():
    df = make_projections()
    roster_ids, _ = _weakest(df)
    assert len(summarize_roster(df, RUN, roster_ids, settings=SMALL, limit=2).recommendations) == 2
    assert len(summarize_roster(df, RUN, roster_ids, settings=SMALL, limit=99).recommendations) <= (
        recommend.MAX_LIMIT
    )


def test_candidates_that_do_not_help_are_not_recommended():
    df = make_projections()
    roster_ids, _ = _weakest(df)
    # Worse than every roster player in every category, so no swap can help.
    roster = df.loc[roster_ids]
    dud = roster.iloc[0].copy()
    for stat in ("points", "rebounds", "assists", "steals", "blocks", "fg3_made"):
        dud[stat] = roster[stat].min() / 2
    dud["fg_attempted"], dud["fg_made"] = roster["fg_attempted"].max() * 2, 0.0
    dud["ft_attempted"], dud["ft_made"] = roster["ft_attempted"].max() * 2, 0.0
    dud.name = 9999
    df = pd.concat([df, dud.to_frame().T.astype(df.dtypes.to_dict())])
    summary = summarize_roster(df, RUN, roster_ids, [9999], SMALL, source=CANDIDATES)
    assert summary.recommendations == [] and summary.searched_players == 1


def test_search_skips_players_without_a_recent_game_unless_entered():
    df = make_projections()
    df["last_game_date"] = RUN.as_of_date - timedelta(days=1)
    roster_ids, z = _weakest(df)
    best = int(z["total"].idxmax())
    df.loc[best, "last_game_date"] = RUN.as_of_date - timedelta(days=RECENT_DAYS + 1)

    adds = {
        r.add["player_id"]
        for r in summarize_roster(df, RUN, roster_ids, settings=SMALL, limit=20).recommendations
    }
    assert best not in adds
    entered = summarize_roster(df, RUN, roster_ids, [best], SMALL, limit=20)
    assert best in {r.add["player_id"] for r in entered.recommendations}


def test_punted_categories_are_not_counted():
    df = make_projections()
    roster_ids, z = _weakest(df)
    # A candidate whose value is mostly FT%: punting FT% should take the swap away.
    shooter = int(z["FT%"].idxmax())
    kwargs = {"settings": SMALL, "source": CANDIDATES}
    full = summarize_roster(df, RUN, roster_ids, [shooter], **kwargs)
    punted = summarize_roster(df, RUN, roster_ids, [shooter], punts=["FT%"], **kwargs)
    assert punted.punts == ["FT%"] and punted.to_dict()["counted_categories"] == 7
    assert punted.expected_wins == pytest.approx(
        full.expected_wins - next(c.percentile for c in full.categories if c.category == "FT%"),
        abs=1e-3,
    )
    for rec in punted.recommendations:
        ft = next(c for c in rec.changes if c.category == "FT%")
        assert not ft.counted and "FT%" not in rec.becomes_strong
        assert "FT%" not in " ".join(rec.gains + rec.costs)
        if abs(ft.change) >= recommend.MENTION:
            assert any("because you punt it" in t for t in rec.tradeoffs)


def test_invalid_or_total_punts_are_ignored():
    df = make_projections()
    ids = [int(i) for i in df.index[:5]]
    assert summarize_roster(df, RUN, ids, settings=SMALL, punts=["TO", "PTS"]).punts == ["PTS"]
    assert summarize_roster(df, RUN, ids, settings=SMALL, punts=list(CATEGORIES)).punts == []


def test_recommendation_serializes_with_gain():
    df = make_projections()
    roster_ids, _ = _weakest(df)
    data = summarize_roster(df, RUN, roster_ids, settings=SMALL).to_dict()
    rec = data["recommendations"][0]
    assert rec["gain"] == pytest.approx(
        rec["expected_wins_after"] - rec["expected_wins_before"], abs=1e-3
    )
    assert {c["category"] for c in rec["changes"]} == set(CATEGORIES)
    assert all("change" in c for c in rec["changes"])
    assert data["strong_count"] == rec["strong_before"]


def test_trades_are_between_players_of_equal_caliber():
    df = make_projections()
    roster_ids, z = _weakest(df)
    star = int(z["total"].idxmax())
    kwargs = {"settings": SMALL, "limit": 20, "caliber": 1.0}

    recs = summarize_roster(df, RUN, roster_ids, **kwargs).recommendations
    assert recs and star not in {r.add["player_id"] for r in recs}
    for r in recs:
        assert not r.free_agent
        assert abs(r.add_value - r.drop_value) <= 1.0 + 1e-6
        assert abs(z.at[r.add["player_id"], "total"] - z.at[r.drop["player_id"], "total"]) <= 1.0
        assert "Equal caliber: overall value" in r.explanation

    # The same star entered as a candidate is a free agent: no caliber match needed.
    entered = summarize_roster(df, RUN, roster_ids, [star], **kwargs).recommendations
    (rec,) = [r for r in entered if r.add["player_id"] == star]
    assert rec.free_agent and abs(rec.add_value - rec.drop_value) > 1.0
    assert "one of your candidates" in rec.explanation

    unlimited = summarize_roster(df, RUN, roster_ids, settings=SMALL, limit=20, caliber=None)
    assert star in {r.add["player_id"] for r in unlimited.recommendations}
