"""Spike: can a GitHub-hosted runner reach the NBA stats endpoints the Trade Lab needs?

Fetches the league-wide player game log for the last completed season and the
current season, plus the current season schedule. Each call is made once (no
retry) so the timings and failures are raw. Prints a JSON summary and, on
GitHub Actions, writes a markdown table to the job summary.

Exit code 1 if any endpoint fails.
"""

import json
import logging
import os
import sys
import time
from collections.abc import Callable

from chiron.config import compute_nba_season
from chiron.ingestion.nba_http import configure_nba_http

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

TIMEOUT = 30


def _previous_season(season: str) -> str:
    start_year = int(season[:4]) - 1
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def _game_log_rows(season: str) -> int:
    from nba_api.stats.endpoints import leaguegamelog

    data = leaguegamelog.LeagueGameLog(
        season=season,
        player_or_team_abbreviation="P",
        timeout=TIMEOUT,
    ).get_normalized_dict()
    return len(data.get("LeagueGameLog", []))


def _schedule_rows(season: str) -> int:
    from nba_api.stats.endpoints import scheduleleaguev2

    # get_normalized_dict() returns {} for this nested payload; read the raw JSON.
    data = scheduleleaguev2.ScheduleLeagueV2(season=season, timeout=TIMEOUT).get_dict()
    game_dates = data.get("leagueSchedule", {}).get("gameDates", [])
    # Regular-season game IDs start with "002" (preseason is "001").
    return sum(
        1
        for game_date in game_dates
        for game in game_date.get("games", [])
        if str(game.get("gameId", "")).startswith("002")
    )


def _probe(name: str, fn: Callable[[], int]) -> dict:
    started = time.monotonic()
    try:
        rows = fn()
        result = {"endpoint": name, "ok": True, "rows": rows}
    except Exception as exc:
        result = {"endpoint": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    result["seconds"] = round(time.monotonic() - started, 1)
    logger.info("%s", result)
    return result


def _write_step_summary(backend: str, results: list[dict]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        "## NBA data-source spike",
        "",
        f"HTTP backend: `{backend}`",
        "",
        "| Endpoint | OK | Rows | Seconds | Error |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        error = r.get("error", "").replace("|", "/")
        rows = r.get("rows", "")
        lines.append(f"| {r['endpoint']} | {r['ok']} | {rows} | {r['seconds']} | {error} |")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    current = compute_nba_season()
    previous = _previous_season(current)
    backend = configure_nba_http()
    logger.info("HTTP backend=%s current=%s previous=%s", backend, current, previous)

    results = [
        _probe(f"LeagueGameLog {previous}", lambda: _game_log_rows(previous)),
        _probe(f"LeagueGameLog {current}", lambda: _game_log_rows(current)),
        _probe(f"ScheduleLeagueV2 {current}", lambda: _schedule_rows(current)),
    ]

    print(json.dumps({"backend": backend, "results": results}, indent=2))
    _write_step_summary(backend, results)
    if not all(r["ok"] for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
