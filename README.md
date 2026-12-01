# Chiron

Chiron is an NBA fantasy analytics project that collects third-party player data, engineers features, and trains models. It turns data into useful decisions for a user's fantasy roster.

## Product Rules

- Handles head-to-head eight-category format
- Let users manually enter their roster and available player candidates
- Summarize roster strengths and weaknesses, specifically strong, punt, and neutral categories
- Explain recommendations with projected impact, tradeoffs, and relevant assumptions
- Any generated explanation should be grounded in the underlying calculations.



## Architecture

```
sportsdataverse-data (GitHub releases: player box scores, schedules)
   │  chiron-fetch-sdv: download, verify sha256, record in source_snapshots
   ▼
Raw files ──▶ new versions to GitHub Actions artifact raw-sdv-<run id> (kept 90 days)
   │  chiron-load-sdv: validate, then replace the season in one transaction
   ▼
Mirror tables (sdv_player_box, sdv_schedule) + data_quality_checks
   │  rebuild changed seasons
   ▼
Chiron tables (players, games, player_game_stats) ──▶ FastAPI app on Render
   │  chiron-check-freshness: compare with the schedule
   │  chiron-project: features, backtest, per-category projections
   ▼
projection_runs + player_projections ──▶ /api/v1/projections
```

- **Data:** NBA box scores and schedules for the current season, last season and the 3 seasons
  before it (`HISTORY_SEASONS`, used to train the projection models), from
  [sportsdataverse](https://github.com/sportsdataverse/sportsdataverse-data) (ESPN data).
  Players and games use ESPN ids.
- **Database:** Postgres. Neon in the cloud, Docker Compose locally.
- **App:** FastAPI with server-rendered Jinja pages, hosted on Render.
- **Orchestration:** the GitHub Actions **Refresh Data** workflow, daily at 08:00 UTC.

### Data safeguards

- **Pinned inputs:** every downloaded file is checked against the sha256 GitHub publishes for it
  and recorded in `source_snapshots`. A run archives a file version as its workflow artifact
  (kept 90 days) only if that version is new, or if its last archived copy is 80 days old. Every
  version therefore always has a copy that hasn't expired, while unchanged past seasons aren't
  re-uploaded daily. Each artifact's `manifest.json` lists every file the run used, by sha256.
- **Validation before load:** a season is checked before anything is written. The checks cover
  schema, nulls, constant columns, value ranges, made ≤ attempted, points that add up, NBA teams
  only, players per team, and no lost rows compared with the last load. Results go to
  `data_quality_checks`.
- **Last good data wins:** a season that fails keeps its previous rows, its file versions are
  marked `rejected`, and the workflow fails. A rejected version stays rejected until upstream
  changes it, or until someone runs `chiron-load-sdv --retry-rejected`.
- **Rebuilds only on change:** `players`, `games` and `player_game_stats` are rebuilt for a season
  only when its mirror data changes. If you change the mapping in `ingestion/sdv_domain.py`,
  bump `MAPPING_VERSION`; `chiron-load-sdv --resync` forces a rebuild.
- **Freshness and completeness:** after each load, `chiron-check-freshness` compares Chiron's
  tables with the schedule. It fails the workflow if a completed game is missing player stats
  36 hours after it started, if the newest game with stats is more than a day behind the
  schedule, or if, during the season, a mirrored file was last published upstream more than
  48 hours ago. Games from the last 7 days that are past their start but not marked completed
  (usually postponements) are warnings. When no games were scheduled in the last 7 days, the
  upstream age check is skipped. Results go to `data_quality_checks` (dataset `freshness`).

### Projections

`chiron-project` projects each player's per-game stats over their next 10 games played, for
the eight categories (PTS, REB, AST, STL, BLK, 3PM, FG%, FT%) plus minutes. FG% and FT% are
projected as makes and attempts, because a team's percentage is total makes over total attempts.

- **Features** (`projections/features.py`) use only games before the one being predicted:
  averages over the last 5 and 10 games, a recent-form average, this season's and last season's
  averages, games played, rest days and how far into the season it is.
- **Baseline:** this season's average blended with last season's. The weight on this season is
  `games this season / (games this season + min(games last season, 10))`, so last season counts as
  at most 10 games. The numbers behind it are stored with each projection (`inputs`) so that
  explanations can quote them.
- **Models** (`projections/model.py`): one gradient-boosted model per stat (scikit-learn). Each run
  backtests on the latest quarter of games, training only on targets that end before that period.
  A model replaces the baseline for a stat only if its error is at least 1% lower. Makes and
  attempts share one choice, judged on the percentage they imply. The results are stored in
  `projection_runs.backtest`.
- **Checks:** a run must project at least 50 players, with no missing, negative or implausible
  values. Otherwise it is stored as `rejected` without projections, the previous run stays
  current, and the workflow fails.
- **Assumptions:** projections are per game played. They do not cover missed games, injuries or
  the schedule. Playoff and play-in games count in the averages.
- **Retention:** player projection rows are kept for 30 days, and the current run's are never
  deleted. Older runs keep their `projection_runs` row (methods and backtest) and are marked
  `pruned`.
- If you change features, targets or model settings, bump `MODEL_VERSION`. It is recorded on each run.

### Roster analysis

The **Roster** page (`/roster`) lets you enter your roster and the candidates available to you by
name. The lists live in the page URL, so a link always reopens the same roster on any device.

**Save roster** stores the roster, candidates, league settings and punts in `saved_rosters`, and
the home page lists them. There are no accounts: saved rosters belong to a browser through a
random id in an HTTP-only cookie (`chiron_owner`, kept for a year from the last save). Other
visitors can't see, edit or delete them, and clearing cookies loses them. Up to 20 per browser.

- **Player values** (`analysis/valuation.py`): each player's projected per-game number in each
  category is turned into a z-score against the pool a league would roster: the top
  `teams x roster size` players (default 12 x 13) by total value. Only players who have played
  this season are in the pool. FG% and FT% are valued by impact, `(player % - pool %) x attempts`,
  so volume counts.
- **Category summary** (`analysis/roster.py`): a roster's score in a category is the sum of its
  players' z-scores divided by the square root of the roster size. That converts to the share of
  same-size rosters from the pool it beats. **Strong** means better than 75% of them, **punt**
  worse than 75%, and **neutral** anything in between.
- **Explanations** are built only from the numbers returned with them: the roster's per-game total
  or percentage, the average roster's, the estimated share it beats, and the players who help or
  hurt most. The page and API list the assumptions behind them (per game played, no injuries or
  schedule, the pool definition).
- **Page order:** (1) enter the roster and, optionally, candidates; (2) see the current strong,
  neutral and punt categories, sorted in the standard order, best first, worst first, or grouped
  strong, neutral, punt; (3) choose which categories to punt, how many players to
  recommend (1–20, default 5) and, if you entered candidates, whether to search only them;
  (4) get the recommended players.
- **Add and drop recommendations** (`analysis/recommend.py`): the goal is as many strong
  categories as possible among the ones you don't punt. Swaps are ranked by that count, then by
  expected category wins: the sum over counted categories of the share of rosters beaten, used
  as the chance of winning that category against a typical opponent. A swap is recommended only
  if it adds a strong category, or keeps the same number and raises expected wins by at least
  0.01, so it never costs a strong category. Every player searched is tried against every roster
  player (vectorized, about 40 ms for 400+ players) and shown with their best drop. Each one
  gives the categories that become strong, the change in expected wins, the gains and costs per
  category (per-game totals or percentages, and share of rosters beaten), and tradeoffs such as
  a category changing label. **Make this move** applies the swap to the roster in the URL.
- **Who is searched:** by default every projected player not on your roster who played in the 14
  days before the projection date, plus your candidates. You can limit the search to your
  candidates to stick to your actual waiver wire.
- **Equal caliber:** players who aren't your candidates are probably on another team, so they are
  recommended as trades, only for a roster player of similar overall value (sum of the eight
  category z-scores). The default range is ±1.0, about 20 places in the middle of the pool;
  the page offers ±0.5, ±1 and ±2, and the API takes any `caliber` (or `null` for no limit).
  Nobody trades Wembanyama (+12.6) for Collin Sexton (−6.5). Your candidates are free agents, so
  they can replace anyone.
- **Punts**: categories you punt on purpose are left out of the strong count and expected wins,
  so a recommendation never trades for them; changes to them are still listed as tradeoffs.
  Punting all eight is ignored.

## Quick Start

```bash
cp .env.example .env
docker compose up -d                                 # Postgres + app on http://localhost:8000
docker compose run --rm api chiron-fetch-sdv         # download and verify the files
docker compose run --rm api chiron-load-sdv          # validate and load them
docker compose run --rm api chiron-project           # train, backtest and project
```

The app runs migrations on start. API docs are at http://localhost:8000/docs.

## Local Development

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
docker compose up -d postgres
alembic upgrade head
uvicorn chiron.api.main:app --reload
pytest
ruff check src tests scripts
```

Docker, CI, the workflow and Render install exact versions from `requirements.lock` /
`requirements-dev.lock` (Linux, Python 3.11). After changing dependencies in `pyproject.toml`,
regenerate both with `scripts/lock.sh` (needs [uv](https://docs.astral.sh/uv/)) and commit them.
Builds run `pip check`, so a stale lock fails the build.

## API

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Home page: your saved rosters and data status |
| GET | `/health` | Health check, including the database |
| GET | `/api/v1/players` | Players with team and position |
| GET | `/api/v1/pipeline/status` | Last run of each pipeline |
| GET | `/api/v1/projections` | Current per-game projections (`?player_id=`, `?include_inputs=true`) |
| GET | `/api/v1/projections/run` | Current run: method per stat and backtest results |
| GET | `/manual` | Manual: what the player table colors and the ± numbers mean, and which are general or roster-specific |
| GET | `/roster` | Roster page: enter a roster, candidates and punts; see the category summary and add and drop recommendations |
| POST | `/roster/save` | Save the roster on the page, or update the saved roster it came from (form) |
| POST | `/roster/saved/{id}/delete` | Delete one of your saved rosters (form) |
| POST | `/api/v1/analysis/roster` | Category summary and recommendations for `{"roster": [ids], "candidates": [ids], "teams", "roster_size", "punts": ["FT%", ...], "limit": 5, "source": "all" \| "candidates", "caliber": 1.0}` |

## Deployment

- **CI** (`.github/workflows/ci.yml`): lint and tests on pushes and pull requests to `main`.
- **Refresh Data** (`.github/workflows/refresh-data.yml`): checks the database connection, runs
  migrations, then `chiron-fetch-sdv`, `chiron-load-sdv`, `chiron-check-freshness` and
  `chiron-project`, and archives the raw files. Any failed check fails the run. GitHub emails
  failed scheduled runs to whoever last changed the cron schedule, and the errors appear as
  annotations on the run. Needs the `DATABASE_URL` secret (the Neon connection string).
- **Render** (`render.yaml`): Python web service built from `requirements.lock`. It runs
  migrations, then starts the app. Set `DATABASE_URL` in the Render dashboard.

## Project Structure

```
src/chiron/
├── ingestion/    # sportsdataverse download, validation, mirror load, table rebuild, freshness
├── projections/  # features, baseline, per-stat models and backtest, projection runs
├── analysis/     # player values, roster category summary, add and drop recommendations
├── categories.py # the eight categories and the stats behind them
├── db/           # SQLAlchemy models and session
├── api/          # FastAPI app and JSON routes
└── web/          # Jinja templates and static files
alembic/          # Database migrations
scripts/          # App entrypoint, DB connection check, lock file generation
tests/            # pytest suite with synthetic sportsdataverse fixtures
```

## Tech Stack

- Python 3.11, FastAPI, Jinja, SQLAlchemy, Alembic, Pydantic
- pandas, pyarrow, httpx, scikit-learn
- PostgreSQL (Neon), Render, Docker Compose, GitHub Actions



### Possible future additions

- Weekly matchup planning that accounts for the opponent, close categories, schedules, and usable lineup slots.
- What-if scenarios for changes in minutes, injuries, and category priorities.
- Recommendation history comparing projected and actual outcomes.
- Alternative recommendations that make the tradeoff between a safer move and a higher-upside move clear.
- League integrations to reduce manual entry, once the core workflow is useful.
- More data sources via Playwright: browse or screenshot stats sites and other pages that have no file or API (injury reports, depth charts, news), with a parsing step that turns them into rows. Storage would have to change to hold raw pages and screenshots, and to track where each parsed value came from. Check each site's terms first.

Roster analysis and waiver tools already exist, so differentiation is an open question. Chiron can test whether clear explanations, league-specific recommendations, and explicit uncertainty help managers make decisions. Validate the MVP with fantasy managers making real add/drop decisions, observing whether they return and what information they still seek elsewhere. Review the upstream data source's terms and reliability before relying on it for a commercial product.