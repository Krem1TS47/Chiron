# Chiron

Chiron is an NBA fantasy analytics project that collects third-party player data, engineers features, and trains models. It turns data into useful decisions for a user's fantasy roster.

## Product Rules

- Handles head-to-head eight-category format
- Let users manually enter their roster, and available player candidates
- Summarize rosters strengths and weaknessses, specifically strong, punt, and neutral categories
- Explain recommendations with project impact and tradeoffs, and relevant assumptions
- Any generated explanation should be grounded in the underlying calculations.



## Architecture



**Orchestration:** GitHub Actions cron (daily download → validate → load → CV → train)  


## Quick Start

### 1. Configure environment

```bash
cp .env.example .env
# Edit .env with your ESPN league credentials if needed
```

### 2. Start the stack

```bash
docker compose up -d
```

Services:

| Service | URL |
|---------|-----|
| API | http://localhost:8000 |
| API docs | http://localhost:8000/docs |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 (admin/admin) |
| PostgreSQL | localhost:5432 |

### 3. Run the pipeline

```bash
docker compose --profile pipeline run --rm pipeline
```

Or run stages individually:

```bash
docker compose run --rm api chiron-ingest   # download, validate, load, sync
docker compose run --rm api chiron-cv
docker compose run --rm api chiron-train
```


## Local Development

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
alembic upgrade head
uvicorn chiron.api.main:app --reload
pytest tests/ -v
```

Docker images, CI and Render install exact versions from `requirements.lock` /
`requirements-dev.lock` (Linux, Python 3.11). After changing dependencies in
`pyproject.toml`, regenerate both with `scripts/lock.sh` (needs [uv](https://docs.astral.sh/uv/))
and commit them. Builds run `pip check`, so a stale lock fails the build.

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/metrics` | Prometheus metrics |
| GET | `/api/v1/players/{id}/projections` | Fantasy point simulations |
| GET | `/api/v1/players/{id}/features` | CV + engineered features |
| GET | `/api/v1/model/runs/latest` | Active model metadata |

## Feature Engineering

Custom metrics (configurable in `config/feature_definitions.yaml`):

- **effort_score** — stocks, rebound rate, minutes trend, shot dispersion
- **overall_shooting_score** — eFG%, TS%, CV zone efficiency, FT rate
- **usage_efficiency** — points per usage %
- **fantasy_volatility** — rolling std of fantasy points

CV features from shot charts:

- `zone_efficiency_score`, `hot_zone_density`, `shot_dispersion`
- `rim_pressure_index`, `left_right_bias`, `cv_overall_shooting_score`

## GitHub Actions

- **CI** (`.github/workflows/ci.yml`) — lint + test on PR
- **Scrape & Train** (`.github/workflows/scrape-train.yml`) — daily cron at 08:00 UTC. Downloads
  [sportsdataverse](https://github.com/sportsdataverse/sportsdataverse-data) NBA files
  (`chiron-fetch-sdv`), verifies each against its published sha256, records every file version in
  `source_snapshots`, and archives the raw files as a `raw-sdv-<run id>` artifact for 90 days.
  It then loads them (`chiron-load-sdv`) into the `sdv_player_box`, `sdv_shots` and
  `sdv_schedule` mirror tables. Each season is validated before anything is written: schema,
  nulls, constant columns, value ranges, made ≤ attempted, points that add up, NBA teams only,
  shots per game, and no lost rows compared with the last load. A season that fails stays as it
  was, the file versions are marked `rejected`, and the workflow fails. Every check result is
  stored in `data_quality_checks`, and each model run records the snapshot ids it trained on.
  Unchanged files are skipped. A rejected file version stays rejected until it changes upstream,
  or until someone runs `chiron-load-sdv --retry-rejected`.
  Finally it rebuilds `players`, `games`, `player_game_stats` and `shot_events` from the mirror
  for any season whose data changed, then runs CV and training (`chiron-pipeline --skip-ingest`).
- **Data Source Spike** (`.github/workflows/spike.yml`) — checks the runner can download and
  verify the sportsdataverse files

### Ids and coordinates

Players and games use ESPN ids (`players.id` is the ESPN athlete id, `games.id` the ESPN game
id), the same ids ESPN Fantasy uses. Migration `004` empties every table that held NBA ids, so
on a database with old stats.nba.com data run `alembic upgrade head` and then `chiron-ingest`.

Shot coordinates are converted from ESPN's raw feet (hoop at x=25, y=1) to NBA's convention:
tenths of a foot with the hoop at (0, 0). Shot distance comes from the converted coordinates.
`shot_zone` is left empty; CV derives zones itself. If you change the mapping in
`ingestion/sdv_domain.py`, bump `MAPPING_VERSION` so every season is rebuilt on the next run
(`chiron-load-sdv --resync` forces a rebuild).

Required secrets for cloud pipeline:

- `DATABASE_URL` — Neon Postgres connection string (also set on the Render web service)

## Project Structure

```
src/chiron/
├── ingestion/     # sportsdataverse download, validation, load + ESPN league settings
├── cv/            # Shot chart heatmaps + OpenCV features
├── ml/            # EDA, feature engineering, selection, training
├── api/           # FastAPI + Prometheus
└── db/            # SQLAlchemy models + Alembic
monitoring/        # Prometheus + Grafana configs
powerbi/           # SQL views + connection docs
```

## Tech Stack

- Python 3.11, FastAPI, SQLAlchemy, Alembic, Pydantic
- pandas, scikit-learn, XGBoost, OpenCV, nba_api, Playwright
- PostgreSQL, Docker Compose
- GitHub Actions



### Possible future additions

- Weekly matchup planning that accounts for the opponent, close categories, schedules, and usable lineup slots.
- What-if scenarios for changes in minutes, injuries, and category priorities.
- Recommendation history comparing projected and actual outcomes.
- Alternative recommendations that make the tradeoff between a safer move and a higher-upside move clear.
- League integrations to reduce manual entry, once the core workflow is useful.

Roster analysis and waiver tools already exist, so differentiation is an open question. Chiron can test whether clear explanations, league-specific recommendations, and explicit uncertainty help managers make decisions. Validate the MVP with fantasy managers making real add/drop decisions, observing whether they return and what information they still seek elsewhere. Review the upstream data source's terms and reliability before relying on it for a commercial product.