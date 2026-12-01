# Architecture

```mermaid
flowchart TD
    subgraph Source["sportsdataverse-data (GitHub releases)"]
        SRC[Player box scores<br/>Schedules]
    end

    subgraph Actions["GitHub Actions: Refresh Data (daily 08:00 UTC)"]
        CHECK[check DB connection] --> MIG[alembic migrations]
        MIG --> FETCH[chiron-fetch-sdv<br/>download + verify sha256]
        FETCH --> LOAD[chiron-load-sdv<br/>validate + load season]
        LOAD --> FRESH[chiron-check-freshness<br/>compare with schedule]
        FRESH --> PROJ[chiron-project<br/>features, backtest, models]
        FETCH --> ARCH[archive new file versions<br/>artifact, 90 days]
    end

    subgraph DB["Postgres (Neon)"]
        SNAP[(source_snapshots)]
        MIRROR[(sdv_player_box<br/>sdv_schedule)]
        DQ[(data_quality_checks<br/>pipeline_metadata)]
        DOMAIN[(players, games<br/>player_game_stats)]
        PRUNS[(projection_runs<br/>player_projections)]
    end

    subgraph Proj["projections/"]
        FEAT[features.py<br/>l5, l10, ewm, season, prev] --> BASE[baseline<br/>season + prev blend]
        FEAT --> MODEL[model.py<br/>per-stat gradient boosting]
        BASE --> PICK{backtest:<br/>model ≥ 1% better?}
        MODEL --> PICK
        PICK --> OUT[per-game projections<br/>11 stats, next 10 games]
    end

    subgraph Analysis["analysis/"]
        VAL[valuation.py<br/>pool + z-scores<br/>FG%/FT% impact] --> SCORE[scoring.py<br/>roster score → percentile<br/>strong / neutral / punt]
        SCORE --> SUM[roster.py<br/>category summary<br/>explanations + assumptions]
        SCORE --> REC[recommend.py<br/>every add × drop<br/>expected category wins]
        REC --> SUM
    end

    subgraph App["FastAPI on Render"]
        API[api/routes.py<br/>/api/v1/projections<br/>/api/v1/analysis/roster]
        WEB[web/pages.py<br/>/roster page]
    end

    USER([User: roster, candidates,<br/>league size, punts])

    SRC --> FETCH
    FETCH --> SNAP
    LOAD --> MIRROR
    LOAD --> DQ
    MIRROR --> DOMAIN
    FRESH --> DQ
    DOMAIN --> FEAT
    PROJ --> Proj
    OUT --> PRUNS

    USER --> WEB
    USER --> API
    WEB --> SUM
    API --> SUM
    PRUNS --> VAL
    SUM --> WEB
    SUM --> API
```
