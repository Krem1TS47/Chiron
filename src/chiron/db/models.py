from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from chiron.db.base import Base


class Player(Base):
    __tablename__ = "players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    full_name: Mapped[str] = mapped_column(String(128), nullable=False)
    team_abbrev: Mapped[str | None] = mapped_column(String(8))
    position: Mapped[str | None] = mapped_column(String(8))
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    game_stats: Mapped[list["PlayerGameStat"]] = relationship(back_populates="player")


class Game(Base):
    __tablename__ = "games"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    game_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    season: Mapped[str] = mapped_column(String(16), nullable=False)
    home_team: Mapped[str | None] = mapped_column(String(8))
    away_team: Mapped[str | None] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    player_stats: Mapped[list["PlayerGameStat"]] = relationship(back_populates="game")


class PlayerGameStat(Base):
    __tablename__ = "player_game_stats"
    __table_args__ = (UniqueConstraint("player_id", "game_id", name="uq_player_game"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), nullable=False, index=True)
    game_id: Mapped[str] = mapped_column(ForeignKey("games.id"), nullable=False, index=True)
    minutes: Mapped[float | None] = mapped_column(Float)
    points: Mapped[int | None] = mapped_column(Integer)
    rebounds: Mapped[int | None] = mapped_column(Integer)
    assists: Mapped[int | None] = mapped_column(Integer)
    steals: Mapped[int | None] = mapped_column(Integer)
    blocks: Mapped[int | None] = mapped_column(Integer)
    turnovers: Mapped[int | None] = mapped_column(Integer)
    fg_made: Mapped[int | None] = mapped_column(Integer)
    fg_attempted: Mapped[int | None] = mapped_column(Integer)
    fg3_made: Mapped[int | None] = mapped_column(Integer)
    fg3_attempted: Mapped[int | None] = mapped_column(Integer)
    ft_made: Mapped[int | None] = mapped_column(Integer)
    ft_attempted: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    player: Mapped["Player"] = relationship(back_populates="game_stats")
    game: Mapped["Game"] = relationship(back_populates="player_stats")


class PipelineMetadata(Base):
    __tablename__ = "pipeline_metadata"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pipeline_name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(32))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SourceSnapshot(Base):
    """One version of an upstream data file, identified by its sha256."""

    __tablename__ = "source_snapshots"
    __table_args__ = (UniqueConstraint("asset_name", "sha256", name="uq_source_snapshot"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    release_tag: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    season: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    upstream_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    digest_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="downloaded")
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # When this version was last copied into a workflow artifact.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class SdvPlayerBox(Base):
    """Mirror of sportsdataverse player box scores (official NBA games only)."""

    __tablename__ = "sdv_player_box"
    __table_args__ = (UniqueConstraint("game_id", "athlete_id", name="uq_sdv_player_box"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    season: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    season_type: Mapped[int] = mapped_column(Integer, nullable=False)
    game_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    game_date: Mapped[date] = mapped_column(Date, nullable=False)
    athlete_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    athlete_name: Mapped[str | None] = mapped_column(String(128))
    team_id: Mapped[int] = mapped_column(Integer, nullable=False)
    team_abbreviation: Mapped[str | None] = mapped_column(String(8))
    opponent_team_id: Mapped[int] = mapped_column(Integer, nullable=False)
    home_away: Mapped[str | None] = mapped_column(String(8))
    position: Mapped[str | None] = mapped_column(String(8))
    starter: Mapped[bool | None] = mapped_column(Boolean)
    did_not_play: Mapped[bool] = mapped_column(Boolean, nullable=False)
    minutes: Mapped[float | None] = mapped_column(Float)
    points: Mapped[int | None] = mapped_column(Integer)
    fg_made: Mapped[int | None] = mapped_column(Integer)
    fg_attempted: Mapped[int | None] = mapped_column(Integer)
    fg3_made: Mapped[int | None] = mapped_column(Integer)
    fg3_attempted: Mapped[int | None] = mapped_column(Integer)
    ft_made: Mapped[int | None] = mapped_column(Integer)
    ft_attempted: Mapped[int | None] = mapped_column(Integer)
    offensive_rebounds: Mapped[int | None] = mapped_column(Integer)
    defensive_rebounds: Mapped[int | None] = mapped_column(Integer)
    rebounds: Mapped[int | None] = mapped_column(Integer)
    assists: Mapped[int | None] = mapped_column(Integer)
    steals: Mapped[int | None] = mapped_column(Integer)
    blocks: Mapped[int | None] = mapped_column(Integer)
    turnovers: Mapped[int | None] = mapped_column(Integer)
    fouls: Mapped[int | None] = mapped_column(Integer)
    plus_minus: Mapped[int | None] = mapped_column(Integer)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("source_snapshots.id"), nullable=False)


class SdvSchedule(Base):
    """Mirror of the sportsdataverse schedule (official NBA games, played or not)."""

    __tablename__ = "sdv_schedule"

    game_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    season: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    season_type: Mapped[int] = mapped_column(Integer, nullable=False)
    game_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    home_team_id: Mapped[int] = mapped_column(Integer, nullable=False)
    home_abbreviation: Mapped[str | None] = mapped_column(String(8))
    away_team_id: Mapped[int] = mapped_column(Integer, nullable=False)
    away_abbreviation: Mapped[str | None] = mapped_column(String(8))
    home_score: Mapped[int | None] = mapped_column(Integer)
    away_score: Mapped[int | None] = mapped_column(Integer)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("source_snapshots.id"), nullable=False)


class DataQualityCheck(Base):
    """One validation or freshness check result from a pipeline run."""

    __tablename__ = "data_quality_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    season: Mapped[int | None] = mapped_column(Integer)
    dataset: Mapped[str] = mapped_column(String(64), nullable=False)
    check_name: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    detail: Mapped[str | None] = mapped_column(String(1024))
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("source_snapshots.id"))


class ProjectionRun(Base):
    """One training and projection run: how each stat was projected and how well it backtested."""

    __tablename__ = "projection_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    season: Mapped[str] = mapped_column(String(16), nullable=False)
    model_version: Mapped[int] = mapped_column(Integer, nullable=False)
    horizon_games: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # stat -> "baseline" | "model"
    methods: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # stat -> {"baseline_mae", "model_mae", "test_rows", ...}
    backtest: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    projections: Mapped[list["PlayerProjection"]] = relationship(back_populates="run")


class PlayerProjection(Base):
    """A player's projected per-game stats over their next ``horizon_games`` games played."""

    __tablename__ = "player_projections"
    __table_args__ = (
        UniqueConstraint("projection_run_id", "player_id", name="uq_player_projection"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    projection_run_id: Mapped[int] = mapped_column(
        ForeignKey("projection_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), nullable=False, index=True)
    games_season: Mapped[int] = mapped_column(Integer, nullable=False)
    games_prev_season: Mapped[int] = mapped_column(Integer, nullable=False)
    last_game_date: Mapped[date] = mapped_column(Date, nullable=False)
    minutes: Mapped[float] = mapped_column(Float, nullable=False)
    points: Mapped[float] = mapped_column(Float, nullable=False)
    rebounds: Mapped[float] = mapped_column(Float, nullable=False)
    assists: Mapped[float] = mapped_column(Float, nullable=False)
    steals: Mapped[float] = mapped_column(Float, nullable=False)
    blocks: Mapped[float] = mapped_column(Float, nullable=False)
    fg3_made: Mapped[float] = mapped_column(Float, nullable=False)
    fg_made: Mapped[float] = mapped_column(Float, nullable=False)
    fg_attempted: Mapped[float] = mapped_column(Float, nullable=False)
    ft_made: Mapped[float] = mapped_column(Float, nullable=False)
    ft_attempted: Mapped[float] = mapped_column(Float, nullable=False)
    # The numbers behind the baseline, for grounded explanations: season and
    # previous-season averages per stat and the weight given to this season.
    inputs: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    run: Mapped["ProjectionRun"] = relationship(back_populates="projections")


class SavedRoster(Base):
    """A roster a visitor saved, tied to their browser by a random owner id in a cookie."""

    __tablename__ = "saved_rosters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    roster: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    candidates: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    teams: Mapped[int] = mapped_column(Integer, nullable=False)
    roster_size: Mapped[int] = mapped_column(Integer, nullable=False)
    punts: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
