from datetime import date
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def compute_nba_season(today: date | None = None) -> str:
    """Return the latest NBA season string, e.g. 2025-26.

    Seasons start in October. Before October, use the season that just finished.
    """
    today = today or date.today()
    start_year = today.year if today.month >= 10 else today.year - 1
    return f"{start_year}-{str(start_year + 1)[-2:]}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://chiron:chiron@localhost:5432/chiron"
    nba_season: str = Field(default_factory=compute_nba_season)
    raw_data_dir: str = "data/raw"
    # Raw files first seen in a run, uploaded by the workflow as that run's artifact.
    archive_dir: str = "data/archive"
    # Completed seasons loaded before last season, for training the projection models.
    history_seasons: int = Field(default=3, ge=0)
    github_token: str = ""

    @field_validator("nba_season", mode="before")
    @classmethod
    def _default_nba_season(cls, value: object) -> object:
        if value in (None, ""):
            return compute_nba_season()
        return value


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
