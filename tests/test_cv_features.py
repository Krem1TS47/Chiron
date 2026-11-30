from datetime import date

import pandas as pd

from chiron.cv.features import extract_cv_features_from_shots
from chiron.ingestion.schemas import FantasyScoringRules, PlayerGameStatSchema


def test_compute_fantasy_points():
    from chiron.ingestion.fantasy import compute_fantasy_points

    stat = PlayerGameStatSchema(
        player_id=1,
        game_id="001",
        points=20,
        rebounds=10,
        assists=5,
        steals=2,
        blocks=1,
        turnovers=3,
        fg3_made=4,
    )
    fp = compute_fantasy_points(stat)
    rules = FantasyScoringRules()
    expected = (
        20 * rules.points
        + 10 * rules.rebounds
        + 5 * rules.assists
        + 2 * rules.steals
        + 1 * rules.blocks
        + 3 * rules.turnovers
        + 4 * rules.fg3_made
    )
    assert fp == expected


def test_cv_features_from_shots():
    shots_df = pd.DataFrame(
        [
            {"x": 0, "y": 50, "shot_made": True, "shot_distance": 3},
            {"x": 100, "y": 200, "shot_made": False, "shot_distance": 23},
            {"x": -100, "y": 200, "shot_made": True, "shot_distance": 24},
        ]
    )
    features = extract_cv_features_from_shots(1, date.today(), 5, shots_df)
    assert features.player_id == 1
    assert features.rim_pressure_index is not None
    assert features.cv_overall_shooting_score is not None
    assert 0 <= features.cv_overall_shooting_score <= 1.5


def test_cv_features_empty_shots():
    features = extract_cv_features_from_shots(1, date.today(), 5, pd.DataFrame())
    assert features.zone_efficiency_score is None


def test_cv_features_handle_shots_at_the_court_edges():
    from chiron.cv.heatmap import generate_density_heatmap_array

    shots_df = pd.DataFrame(
        [
            {"x": -250, "y": -47.5, "shot_made": False, "shot_distance": 25},
            {"x": 240, "y": 30, "shot_made": True, "shot_distance": 24},  # corner three
            {"x": 250, "y": 422.5, "shot_made": False, "shot_distance": 50},
        ]
    )
    features = extract_cv_features_from_shots(1, date.today(), 5, shots_df)
    assert features.hot_zone_density is not None
    heat = generate_density_heatmap_array(shots_df)
    assert heat.shape == (120, 128)
    assert heat[0, 0] > 0 and heat[-1, -1] > 0
