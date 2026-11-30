"""Synthetic sportsdataverse season files that pass every load check by default."""

import hashlib
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from chiron.ingestion.sdv_source import DATASETS, DownloadedFile, ReleaseAsset, write_manifest

PLAYERS_PER_TEAM = 10
SHOTS_PER_GAME = 150


def make_tables(season: int, n_games: int = 30, seed: int = 0) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed + season)
    first_day = date(season - 1, 11, 1)
    schedule, box, pbp = [], [], []

    for i in range(n_games):
        game_id = season * 10_000 + i
        game_date = first_day + timedelta(days=i)
        home = (i % 15) * 2 + 1
        away = home + 1
        team_points = {}
        for team, opponent, side in ((home, away, "home"), (away, home, "away")):
            total = 0
            for k in range(PLAYERS_PER_TEAM):
                dnp = k == PLAYERS_PER_TEAM - 1
                row = {
                    "game_id": game_id,
                    "season": season,
                    "season_type": 2,
                    "game_date": game_date,
                    "athlete_id": float(team * 100 + k),
                    "athlete_display_name": f"Player {team}-{k}",
                    "team_id": team,
                    "team_abbreviation": f"T{team}",
                    "opponent_team_id": opponent,
                    "home_away": side,
                    "athlete_position_abbreviation": "G",
                    "starter": k < 5,
                    "did_not_play": dnp,
                    "plus_minus": f"+{k}",
                }
                if dnp:
                    stats = dict.fromkeys(
                        (
                            "minutes",
                            "points",
                            "field_goals_made",
                            "field_goals_attempted",
                            "three_point_field_goals_made",
                            "three_point_field_goals_attempted",
                            "free_throws_made",
                            "free_throws_attempted",
                            "offensive_rebounds",
                            "defensive_rebounds",
                            "rebounds",
                            "assists",
                            "steals",
                            "blocks",
                            "turnovers",
                            "fouls",
                        ),
                        np.nan,
                    )
                else:
                    fgm = int(rng.integers(0, 11))
                    fg3m = int(rng.integers(0, fgm + 1))
                    ftm = int(rng.integers(0, 7))
                    oreb, dreb = int(rng.integers(0, 4)), int(rng.integers(0, 8))
                    points = 2 * fgm + fg3m + ftm
                    total += points
                    stats = {
                        "minutes": float(rng.integers(5, 41)),
                        "points": float(points),
                        "field_goals_made": float(fgm),
                        "field_goals_attempted": float(fgm + rng.integers(0, 9)),
                        "three_point_field_goals_made": float(fg3m),
                        "three_point_field_goals_attempted": float(fg3m + rng.integers(0, 5)),
                        "free_throws_made": float(ftm),
                        "free_throws_attempted": float(ftm + rng.integers(0, 3)),
                        "offensive_rebounds": float(oreb),
                        "defensive_rebounds": float(dreb),
                        "rebounds": float(oreb + dreb),
                        "assists": float(rng.integers(0, 10)),
                        "steals": float(rng.integers(0, 4)),
                        "blocks": float(rng.integers(0, 4)),
                        "turnovers": float(rng.integers(0, 5)),
                        "fouls": float(rng.integers(0, 6)),
                    }
                box.append({**row, **stats})
            team_points[team] = total

        schedule.append(
            {
                "game_id": game_id,
                "season": season,
                "season_type": 2,
                "game_date": game_date,
                "date": f"{game_date.isoformat()}T00:30Z",
                "status_type_completed": True,
                "home_id": home,
                "home_abbreviation": f"T{home}",
                "away_id": away,
                "away_abbreviation": f"T{away}",
                "home_score": team_points[home],
                "away_score": team_points[away],
            }
        )

        for j in range(SHOTS_PER_GAME + 6):
            team = home if j % 2 else away
            free_throw = j >= SHOTS_PER_GAME
            pbp.append(
                {
                    "game_id": game_id,
                    "season": season,
                    "season_type": 2,
                    "id": game_id * 1000 + j,
                    "sequence_number": j,
                    "period": 1 + j * 4 // (SHOTS_PER_GAME + 6),
                    "clock_minutes": int(rng.integers(0, 12)),
                    "clock_seconds": float(rng.integers(0, 60)),
                    "athlete_id_1": float(team * 100 + int(rng.integers(0, PLAYERS_PER_TEAM - 1))),
                    "team_id": float(team),
                    "type_text": "Free Throw 1 of 2" if free_throw else "Jump Shot",
                    "shooting_play": True,
                    "scoring_play": bool(rng.integers(0, 2)),
                    "score_value": 1 if free_throw else int(rng.choice([2, 3])),
                    "coordinate_x_raw": float(rng.integers(0, 51)),
                    "coordinate_y_raw": float(rng.integers(-1, 40)),
                }
            )

    return {
        "schedule": pd.DataFrame(schedule),
        "player_box": pd.DataFrame(box),
        "shots": pd.DataFrame(pbp),
    }


_FILE_FOR = {
    "player_box": DATASETS[0],
    "shots": DATASETS[1],
    "schedule": DATASETS[2],
}


def write_raw_dir(raw_dir: Path, tables_by_season: dict[int, dict[str, pd.DataFrame]]) -> Path:
    """Write parquet files plus manifest.json the way chiron-fetch-sdv does."""
    files = []
    for season, tables in tables_by_season.items():
        for dataset, df in tables.items():
            tag, template = _FILE_FOR[dataset]
            name = template.format(season=season)
            path = raw_dir / tag / name
            path.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(path, index=False)
            body = path.read_bytes()
            sha256 = hashlib.sha256(body).hexdigest()
            asset = ReleaseAsset(tag, name, season, len(body), sha256, None, f"https://x/{name}")
            files.append(DownloadedFile(asset, path, sha256, len(body), True))
    write_manifest(files, raw_dir)
    return raw_dir
