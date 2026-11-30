from datetime import date

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from chiron.api.main import app
from chiron.db.base import Base
from chiron.db.models import Player, PlayerProjection, ProjectionRun
from chiron.db.session import get_db, normalize_database_url

engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base.metadata.create_all(engine)


def override_get_db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


app.dependency_overrides[get_db] = override_get_db
client = TestClient(app)


def test_health_endpoint_structure():
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert "status" in data
    assert "database" in data


def test_list_players_empty():
    response = client.get("/api/v1/players")
    assert response.status_code == 200
    assert response.json() == []


def test_pipeline_status_empty():
    response = client.get("/api/v1/pipeline/status")
    assert response.status_code == 200
    assert response.json() == []


def test_home_page():
    response = client.get("/")
    assert response.status_code == 200
    assert b"Chiron" in response.content
    assert b"/docs" in response.content


def test_players_listed():
    session = TestingSessionLocal()
    session.add(Player(id=1966, full_name="LeBron James", team_abbrev="LAL", position="F"))
    session.commit()
    session.close()

    listed = client.get("/api/v1/players")
    assert listed.status_code == 200
    assert [row["full_name"] for row in listed.json()] == ["LeBron James"]
    assert b"1 players loaded" in client.get("/").content


def test_projections_404_before_first_run():
    assert client.get("/api/v1/projections").status_code == 404
    assert client.get("/api/v1/projections/run").status_code == 404


def test_projections_listed_with_percentages():
    session = TestingSessionLocal()
    session.add(Player(id=3112335, full_name="Nikola Jokic", team_abbrev="DEN", position="C"))
    run = ProjectionRun(
        run_id="t",
        as_of_date=date(2026, 11, 30),
        season="2026-27",
        model_version=1,
        horizon_games=10,
        status="completed",
        is_current=True,
        methods={"points": "baseline"},
        backtest={"stats": {}},
    )
    session.add(run)
    session.flush()
    stats = dict(
        minutes=36.0, points=27.0, rebounds=12.0, assists=10.0, steals=1.5, blocks=0.8,
        fg3_made=1.5, fg_made=10.0, fg_attempted=17.0, ft_made=5.0, ft_attempted=6.0,
    )  # fmt: skip
    session.add(
        PlayerProjection(
            projection_run_id=run.id,
            player_id=3112335,
            games_season=18,
            games_prev_season=70,
            last_game_date=date(2026, 11, 28),
            inputs={"season_weight": 0.64},
            **stats,
        )
    )
    session.commit()
    session.close()

    body = client.get("/api/v1/projections", params={"player_id": 3112335}).json()
    assert body["run"]["horizon_games"] == 10
    [row] = body["players"]
    assert row["per_game"]["points"] == 27.0
    assert row["per_game"]["FG%"] == round(10 / 17, 4)
    assert "inputs" not in row
    with_inputs = client.get("/api/v1/projections", params={"include_inputs": True}).json()
    assert with_inputs["players"][0]["inputs"]["season_weight"] == 0.64
    assert client.get("/api/v1/projections/run").json()["backtest"] == {"stats": {}}


def test_normalize_database_url_hosted():
    url = normalize_database_url("postgres://user:pass@ep-abc.us-east-2.aws.neon.tech/chiron")
    assert url.startswith("postgresql+psycopg2://")
    assert "sslmode=require" in url


def test_normalize_database_url_keeps_explicit_driver():
    url = normalize_database_url("postgresql+psycopg2://chiron:chiron@localhost/chiron")
    assert url == "postgresql+psycopg2://chiron:chiron@localhost/chiron"


def test_normalize_database_url_local():
    local = normalize_database_url("postgresql://chiron:chiron@localhost:5432/chiron")
    compose = normalize_database_url("postgresql://chiron:chiron@postgres:5432/chiron")
    assert "sslmode" not in local
    assert "sslmode" not in compose
    assert local.startswith("postgresql+psycopg2://")
