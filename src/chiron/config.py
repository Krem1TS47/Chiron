import os
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ROOT_MARKER = Path("config") / "feature_definitions.yaml"


def find_project_root(cwd: Path | None = None) -> Path:
    """Locate the directory holding config/, powerbi/ and alembic/.

    A non-editable install (Docker, Render) puts this module in site-packages, so
    its own location says nothing about where the repo files are. Check CHIRON_ROOT,
    then the working directory and its parents, then the source checkout. Falls back
    to the working directory so reading a missing file fails loudly at the call site.
    """
    env_root = os.environ.get("CHIRON_ROOT")
    if env_root:
        return Path(env_root).resolve()
    cwd = (cwd or Path.cwd()).resolve()
    for candidate in (cwd, *cwd.parents, Path(__file__).resolve().parents[2]):
        if (candidate / _ROOT_MARKER).is_file():
            return candidate
    return cwd


PROJECT_ROOT = find_project_root()
CONFIG_DIR = PROJECT_ROOT / "config"


def compute_nba_season(today: date | None = None) -> str:
    """Return the latest NBA season string, e.g. 2025-26.

    Seasons start in October. Before October, use the season that just finished.
    """
    today = today or date.today()
    start_year = today.year if today.month >= 10 else today.year - 1
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def compute_espn_season(today: date | None = None) -> int:
    """Return the ESPN fantasy seasonId (season start year)."""
    today = today or date.today()
    return today.year if today.month >= 10 else today.year - 1


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://chiron:chiron@localhost:5432/chiron"
    espn_league_id: str = ""
    espn_season: int = Field(default_factory=compute_espn_season)
    espn_swid: str = ""
    espn_s2: str = ""
    nba_season: str = Field(default_factory=compute_nba_season)
    model_dir: str = "models"
    min_games_for_features: int = 5
    rolling_windows: str = "5,10,15"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    artifacts_dir: str = "artifacts"
    raw_data_dir: str = "data/raw"
    github_token: str = ""

    @field_validator("nba_season", mode="before")
    @classmethod
    def _default_nba_season(cls, value: object) -> object:
        if value in (None, ""):
            return compute_nba_season()
        return value

    @field_validator("espn_season", mode="before")
    @classmethod
    def _default_espn_season(cls, value: object) -> object:
        if value in (None, ""):
            return compute_espn_season()
        return value

    @property
    def rolling_window_list(self) -> list[int]:
        return [int(w.strip()) for w in self.rolling_windows.split(",") if w.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


def sdv_season(nba_season: str) -> int:
    """Map an NBA season string to the sportsdataverse season year, e.g. 2026-27 -> 2027."""
    start, sep, end = nba_season.partition("-")
    if not (sep and len(start) == 4 and start.isdigit() and len(end) == 2 and end.isdigit()):
        raise ValueError(f"Expected a season like '2026-27', got {nba_season!r}")
    if (int(start) + 1) % 100 != int(end):
        raise ValueError(f"Season years are not consecutive: {nba_season!r}")
    return int(start) + 1


def nba_season_label(sdv_year: int) -> str:
    """Inverse of ``sdv_season``: 2027 -> 2026-27."""
    return f"{sdv_year - 1}-{str(sdv_year)[-2:]}"


@lru_cache
def get_feature_config() -> dict:
    config_path = CONFIG_DIR / "feature_definitions.yaml"
    with config_path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
