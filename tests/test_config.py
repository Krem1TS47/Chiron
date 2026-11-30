from datetime import date
from unittest.mock import patch

import pytest

from chiron.config import compute_espn_season, compute_nba_season, find_project_root, sdv_season
from chiron.ingestion.nba_http import with_retry


def test_nba_season_offseason_uses_completed_year():
    assert compute_nba_season(date(2026, 8, 16)) == "2025-26"


def test_nba_season_october_starts_new_year():
    assert compute_nba_season(date(2026, 10, 15)) == "2026-27"


def test_espn_season_matches_nba_start_year():
    assert compute_espn_season(date(2026, 8, 16)) == 2025
    assert compute_espn_season(date(2026, 10, 15)) == 2026


@patch("chiron.ingestion.nba_http.reset_nba_session")
def test_with_retry_succeeds_after_transient_error(mock_reset):
    calls = {"n": 0}

    def flaky() -> int:
        calls["n"] += 1
        if calls["n"] < 2:
            raise RuntimeError("transient")
        return 42

    assert with_retry(flaky, attempts=3, delay=0) == 42
    assert calls["n"] == 2
    mock_reset.assert_called_once()


def test_find_project_root_from_subdirectory(tmp_path, monkeypatch):
    monkeypatch.delenv("CHIRON_ROOT", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "feature_definitions.yaml").write_text("version: '1.0'\n")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert find_project_root(nested) == tmp_path.resolve()


def test_find_project_root_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("CHIRON_ROOT", str(tmp_path))
    assert find_project_root() == tmp_path.resolve()


def test_find_project_root_resolves_repo_checkout():
    assert (find_project_root() / "powerbi" / "views.sql").is_file()


def test_sdv_season_maps_to_end_year():
    assert sdv_season("2026-27") == 2027
    assert sdv_season("1999-00") == 2000


@pytest.mark.parametrize("bad", ["2026", "2026-28", "26-27", "2026-2027", "abcd-ef"])
def test_sdv_season_rejects_malformed(bad):
    with pytest.raises(ValueError):
        sdv_season(bad)
