from datetime import date

import pytest

from chiron.config import compute_nba_season, nba_season_label, sdv_season


def test_nba_season_offseason_uses_completed_year():
    assert compute_nba_season(date(2026, 8, 16)) == "2025-26"


def test_nba_season_october_starts_new_year():
    assert compute_nba_season(date(2026, 10, 15)) == "2026-27"


def test_sdv_season_maps_to_end_year():
    assert sdv_season("2026-27") == 2027
    assert sdv_season("1999-00") == 2000
    assert nba_season_label(2027) == "2026-27"
    assert nba_season_label(2000) == "1999-00"


@pytest.mark.parametrize("bad", ["2026", "2026-28", "26-27", "2026-2027", "abcd-ef"])
def test_sdv_season_rejects_malformed(bad):
    with pytest.raises(ValueError):
        sdv_season(bad)
