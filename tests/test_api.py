from datetime import date
from urllib.parse import unquote, unquote_plus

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
    assert client.post("/api/v1/analysis/roster", json={"roster": [1]}).status_code == 404
    assert b"No projections yet" in client.get("/roster").content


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


def _seed_projections(n=60):
    """A fresh current run with n synthetic players; returns their ids."""
    from sqlalchemy import update

    from tests.test_analysis import make_projections

    df = make_projections(n=n, seed=3)
    df.index = df.index + 50_000
    session = TestingSessionLocal()
    session.execute(update(ProjectionRun).values(is_current=False))
    run = ProjectionRun(
        run_id="analysis",
        as_of_date=date(2026, 11, 30),
        season="2026-27",
        model_version=1,
        horizon_games=10,
        status="completed",
        is_current=True,
    )
    session.add(run)
    session.flush()
    for pid, row in df.iterrows():
        session.merge(Player(id=int(pid), full_name=row.full_name, team_abbrev="T", position="G"))
        session.add(
            PlayerProjection(
                projection_run_id=run.id,
                player_id=int(pid),
                games_season=10,
                games_prev_season=60,
                last_game_date=date(2026, 11, 28),
                **{s: float(row[s]) for s in PROJECTED},
            )
        )
    session.commit()
    session.close()
    return [int(i) for i in df.index]


PROJECTED = (
    "minutes", "points", "rebounds", "assists", "steals", "blocks", "fg3_made",
    "fg_made", "fg_attempted", "ft_made", "ft_attempted",
)  # fmt: skip


def test_analyze_roster_api():
    ids = _seed_projections()
    response = client.post(
        "/api/v1/analysis/roster",
        json={"roster": ids[:8], "candidates": [ids[9]], "teams": 4, "roster_size": 10},
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["categories"]) == 8
    assert sorted(body["strong"] + body["neutral"] + body["punt"]) == sorted(
        c["category"] for c in body["categories"]
    )
    assert body["candidates"][0]["player_id"] == ids[9]
    assert body["settings"] == {"teams": 4, "roster_size": 10}
    assert client.post("/api/v1/analysis/roster", json={"roster": []}).status_code == 422


def test_roster_page_adds_and_removes_players_through_the_url():
    ids = _seed_projections()
    first = client.get("/roster", params={"add_roster": "Player 0 (T)"}, follow_redirects=False)
    assert first.status_code == 303
    assert f"roster={ids[0]}" in first.headers["location"]

    second = client.get(
        "/roster",
        params={"roster": str(ids[0]), "add_candidate": "player 1"},  # names match loosely
        follow_redirects=False,
    )
    assert f"candidates={ids[1]}" in second.headers["location"]

    unknown = client.get("/roster", params={"add_roster": "Nobody"}, follow_redirects=False)
    assert "error=" in unknown.headers["location"]

    page = client.get(
        "/roster", params={"roster": ",".join(map(str, ids[:5])), "candidates": str(ids[6])}
    )
    assert page.status_code == 200
    assert b"Strong:" in page.content and b"Assumptions" in page.content
    assert b"Player 6" in page.content

    removed = client.get(
        "/roster", params={"roster": f"{ids[0]},{ids[1]}", "remove": ids[0]}, follow_redirects=False
    )
    assert f"roster={ids[1]}" in removed.headers["location"]


def test_analyze_roster_api_recommends_and_punts():
    ids = _seed_projections()
    body = client.post(
        "/api/v1/analysis/roster",
        json={"roster": ids[-10:], "candidates": ids[:20], "teams": 4, "roster_size": 10,
              "punts": ["FT%"]},
    ).json()  # fmt: skip
    assert body["punts"] == ["FT%"] and body["counted_categories"] == 7
    assert body["recommendations"], "a 60-player pool has better players than the last 10"
    rec = body["recommendations"][0]
    assert rec["drop"]["player_id"] in ids[-10:] and rec["gain"] > 0
    bad = {"roster": ids[:3], "punts": ["TO"]}
    assert client.post("/api/v1/analysis/roster", json=bad).status_code == 422


def test_roster_page_shows_recommendations_and_makes_the_move():
    ids = _seed_projections()
    params = {
        "roster": ",".join(map(str, ids[-10:])),
        "candidates": ",".join(map(str, ids[:20])),
        "teams": 4,
        "roster_size": 10,
        "punt": ["FT%", "BLK"],
    }
    page = client.get("/roster", params=params)
    assert page.status_code == 200
    assert b"Make this move" in page.content and b"expected category wins" in page.content
    assert b"punting BLK, FT%" in page.content
    assert page.content.count(b'name="punt" value="FT%" checked') == 1

    body = client.post(
        "/api/v1/analysis/roster",
        json={"roster": ids[-10:], "candidates": ids[:20], "teams": 4, "roster_size": 10,
              "punts": ["FT%", "BLK"]},
    ).json()  # fmt: skip
    rec = body["recommendations"][0]
    add, drop = rec["add"]["player_id"], rec["drop"]["player_id"]
    moved = client.get(
        "/roster", params={**params, "swap": f"{add}:{drop}"}, follow_redirects=False
    )
    assert moved.status_code == 303
    location = unquote(moved.headers["location"])
    roster = location.split("roster=")[1].split("&")[0].split(",")
    assert str(add) in roster and str(drop) not in roster
    assert str(add) not in location.split("candidates=")[1].split("&")[0].split(",")
    assert "punt=BLK" in location and "punt=FT%" in location


def _save(c, ids, **fields):
    form = {"roster": ",".join(map(str, ids)), "candidates": "", "teams": "4",
            "roster_size": "10", "name": "My league", "action": "new", **fields}  # fmt: skip
    return c.post("/roster/save", data=form, follow_redirects=False)


def test_saved_rosters_belong_to_the_browser_that_saved_them():
    ids = _seed_projections()
    mine, other = TestClient(app), TestClient(app)

    saved = _save(mine, ids[:3], punt="FT%")
    assert saved.status_code == 303
    assert "chiron_owner" in mine.cookies
    location = unquote_plus(saved.headers["location"])
    assert "saved=" in location and "Saved “My league”" in location and "punt=FT%" in location

    home = mine.get("/")
    assert "My league" in home.text and "FT%" in home.text
    assert "My league" not in other.get("/").text  # another browser sees nothing
    assert "No saved rosters yet" in other.get("/").text

    saved_id = int(location.split("saved=")[1].split("&")[0])
    page = mine.get("/roster", params={"roster": ",".join(map(str, ids[:3])), "saved": saved_id})
    assert "Update saved roster" in page.text
    # Another browser can't edit or delete it, even with the id.
    assert "Update saved roster" not in other.get("/roster", params={"saved": saved_id}).text
    other.post(f"/roster/saved/{saved_id}/delete")
    assert "My league" in mine.get("/").text


def test_saved_roster_updates_in_place_or_saves_as_new():
    ids = _seed_projections()
    c = TestClient(app)
    first = unquote_plus(_save(c, ids[:3]).headers["location"])
    saved_id = first.split("saved=")[1].split("&")[0]

    _save(c, ids[:4], saved=saved_id, action="update", name="Renamed")
    home = c.get("/").text
    assert "Renamed" in home and "My league" not in home

    _save(c, ids[:2], saved=saved_id, action="new", name="Second")
    home = c.get("/").text
    assert "Renamed" in home and "Second" in home

    deleted = c.post(f"/roster/saved/{saved_id}/delete", follow_redirects=False)
    assert deleted.status_code == 303 and "Deleted" in unquote_plus(deleted.headers["location"])
    home = c.get("/").text
    assert "Renamed" not in home and "Second" in home


def test_saving_an_empty_roster_is_refused():
    c = TestClient(app)
    response = _save(c, [])
    assert "Add at least one roster player" in unquote_plus(response.headers["location"])
    assert "saved=" not in response.headers["location"]


def test_api_recommendation_count_and_source():
    ids = _seed_projections()
    base = {"roster": ids[-10:], "candidates": ids[:2], "teams": 4, "roster_size": 10}
    everyone = client.post("/api/v1/analysis/roster", json={**base, "limit": 3}).json()
    assert everyone["recommendation_source"] == "all" and len(everyone["recommendations"]) == 3
    assert everyone["searched_players"] == 50  # 60 seeded, minus the 10 rostered
    mine = client.post("/api/v1/analysis/roster", json={**base, "source": "candidates"}).json()
    assert mine["searched_players"] == 2
    assert {r["add"]["player_id"] for r in mine["recommendations"]} <= set(ids[:2])
    loose = client.post("/api/v1/analysis/roster", json={**base, "caliber": None}).json()
    assert loose["caliber"] is None and everyone["caliber"] == 1.0
    for bad in ({"limit": 0}, {"limit": 21}, {"source": "league"}, {"caliber": 0}):
        assert client.post("/api/v1/analysis/roster", json={**base, **bad}).status_code == 422


def test_roster_page_is_ordered_and_keeps_the_plan():
    ids = _seed_projections()
    params = {"roster": ",".join(map(str, ids[-10:])), "teams": 4, "roster_size": 10, "recs": 3}
    page = client.get("/roster", params={**params, "punt": "FT%"}).text
    sections = ["1. Your roster", "2. Current categories", "3. Choose your punts",
                "4. Recommended players"]  # fmt: skip
    positions = [page.index(s) for s in sections]
    assert positions == sorted(positions)
    assert page.count("Make this move") == 3
    assert '<option value="3" selected>' in page
    assert '<option value="1" selected>Equal (±1)' in page
    tight = client.get("/roster", params={**params, "caliber": "0.5"}).text
    assert '<option value="0.5" selected>' in tight and "within ±0.5" in tight
    assert "Only my candidates" not in page  # no candidates entered, so no toggle

    removed = client.get("/roster", params={**params, "remove": ids[-1]}, follow_redirects=False)
    assert "recs=3" in removed.headers["location"]


def test_category_summaries_can_be_sorted():
    ids = _seed_projections()
    params = {"roster": ",".join(map(str, ids[-10:])), "teams": 4, "roster_size": 10}
    body = client.post(
        "/api/v1/analysis/roster", json={"roster": ids[-10:], "teams": 4, "roster_size": 10}
    ).json()
    share = {c["category"]: c["percentile"] for c in body["categories"]}
    label = {c["category"]: c["label"] for c in body["categories"]}

    def order(sort):
        page = client.get("/roster", params={**params, "sort": sort} if sort else params).text
        cats = page.split('<ul class="categories">')[1].split("</ul>")[0]
        return [c for c in sorted(share, key=lambda c: cats.index(f"<strong>{c}</strong>"))]

    assert order("") == order("nonsense") == list(share)  # standard order
    assert [share[c] for c in order("best")] == sorted(share.values(), reverse=True)
    assert [share[c] for c in order("worst")] == sorted(share.values())
    ranks = {"strong": 0, "neutral": 1, "punt": 2}
    grouped = [ranks[label[c]] for c in order("label")]
    assert grouped == sorted(grouped)

    # The sort is kept when the roster changes.
    moved = client.get(
        "/roster", params={**params, "sort": "worst", "remove": ids[-1]}, follow_redirects=False
    )
    assert "sort=worst" in moved.headers["location"]


def test_players_can_be_reordered():
    ids = _seed_projections()
    roster = [ids[0], ids[1], ids[2]]
    params = {"roster": ",".join(map(str, roster)), "candidates": f"{ids[5]},{ids[6]}"}

    def moved(move):
        r = client.get("/roster", params={**params, "move": move}, follow_redirects=False)
        location = r.headers["location"]
        lists = {k: v for k, v in (p.split("=", 1) for p in location.split("?")[1].split("&"))}
        return unquote(lists["roster"]), unquote(lists["candidates"])

    assert moved(f"{ids[2]}:up") == (f"{ids[0]},{ids[2]},{ids[1]}", f"{ids[5]},{ids[6]}")
    assert moved(f"{ids[0]}:down")[0] == f"{ids[1]},{ids[0]},{ids[2]}"
    assert moved(f"{ids[0]}:up")[0] == f"{ids[0]},{ids[1]},{ids[2]}"  # already first
    assert moved(f"{ids[6]}:up")[1] == f"{ids[6]},{ids[5]}"

    # The page shows players in URL order, with drag handles and the script.
    page = client.get("/roster", params={**params, "roster": f"{ids[2]},{ids[0]}"}).text
    assert page.index(f'data-id="{ids[2]}"') < page.index(f'data-id="{ids[0]}"')
    assert 'data-list="roster"' in page and "/static/reorder.js" in page
    assert client.get("/static/reorder.js").status_code == 200


def test_manual_page():
    page = client.get("/manual")
    assert page.status_code == 200
    for text in ("Green and red cells", "The Value column", "Roster-specific", "General"):
        assert text in page.text
    assert 'href="/manual"' in client.get("/").text  # linked from the nav
