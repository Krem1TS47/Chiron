"""sportsdataverse mirror tables and data quality checks

Revision ID: 003
Revises: 002
Create Date: 2026-11-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _snapshot_fk() -> sa.Column:
    return sa.Column(
        "snapshot_id", sa.Integer(), sa.ForeignKey("source_snapshots.id"), nullable=False
    )


def upgrade() -> None:
    op.add_column("model_runs", sa.Column("source_snapshot_ids", sa.JSON(), nullable=True))

    op.create_table(
        "sdv_player_box",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("season", sa.Integer(), nullable=False),
        sa.Column("season_type", sa.Integer(), nullable=False),
        sa.Column("game_id", sa.BigInteger(), nullable=False),
        sa.Column("game_date", sa.Date(), nullable=False),
        sa.Column("athlete_id", sa.BigInteger(), nullable=False),
        sa.Column("athlete_name", sa.String(length=128), nullable=True),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("team_abbreviation", sa.String(length=8), nullable=True),
        sa.Column("opponent_team_id", sa.Integer(), nullable=False),
        sa.Column("home_away", sa.String(length=8), nullable=True),
        sa.Column("position", sa.String(length=8), nullable=True),
        sa.Column("starter", sa.Boolean(), nullable=True),
        sa.Column("did_not_play", sa.Boolean(), nullable=False),
        sa.Column("minutes", sa.Float(), nullable=True),
        *[
            sa.Column(name, sa.Integer(), nullable=True)
            for name in (
                "points",
                "fg_made",
                "fg_attempted",
                "fg3_made",
                "fg3_attempted",
                "ft_made",
                "ft_attempted",
                "offensive_rebounds",
                "defensive_rebounds",
                "rebounds",
                "assists",
                "steals",
                "blocks",
                "turnovers",
                "fouls",
                "plus_minus",
            )
        ],
        _snapshot_fk(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("game_id", "athlete_id", name="uq_sdv_player_box"),
    )
    op.create_index("ix_sdv_player_box_season", "sdv_player_box", ["season"])
    op.create_index("ix_sdv_player_box_game_id", "sdv_player_box", ["game_id"])
    op.create_index("ix_sdv_player_box_athlete_id", "sdv_player_box", ["athlete_id"])

    op.create_table(
        "sdv_shots",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("season", sa.Integer(), nullable=False),
        sa.Column("season_type", sa.Integer(), nullable=False),
        sa.Column("game_id", sa.BigInteger(), nullable=False),
        sa.Column("play_id", sa.BigInteger(), nullable=False),
        sa.Column("sequence_number", sa.Integer(), nullable=True),
        sa.Column("period", sa.Integer(), nullable=True),
        sa.Column("clock_minutes", sa.Integer(), nullable=True),
        sa.Column("clock_seconds", sa.Float(), nullable=True),
        sa.Column("athlete_id", sa.BigInteger(), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("shot_type", sa.String(length=64), nullable=True),
        sa.Column("made", sa.Boolean(), nullable=False),
        sa.Column("score_value", sa.Integer(), nullable=True),
        sa.Column("x_raw", sa.Float(), nullable=False),
        sa.Column("y_raw", sa.Float(), nullable=False),
        _snapshot_fk(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("game_id", "play_id", name="uq_sdv_shot"),
    )
    op.create_index("ix_sdv_shots_season", "sdv_shots", ["season"])
    op.create_index("ix_sdv_shots_game_id", "sdv_shots", ["game_id"])
    op.create_index("ix_sdv_shots_athlete_id", "sdv_shots", ["athlete_id"])

    op.create_table(
        "sdv_schedule",
        sa.Column("game_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("season", sa.Integer(), nullable=False),
        sa.Column("season_type", sa.Integer(), nullable=False),
        sa.Column("game_date", sa.Date(), nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed", sa.Boolean(), nullable=False),
        sa.Column("home_team_id", sa.Integer(), nullable=False),
        sa.Column("home_abbreviation", sa.String(length=8), nullable=True),
        sa.Column("away_team_id", sa.Integer(), nullable=False),
        sa.Column("away_abbreviation", sa.String(length=8), nullable=True),
        sa.Column("home_score", sa.Integer(), nullable=True),
        sa.Column("away_score", sa.Integer(), nullable=True),
        _snapshot_fk(),
        sa.PrimaryKeyConstraint("game_id"),
    )
    op.create_index("ix_sdv_schedule_season", "sdv_schedule", ["season"])
    op.create_index("ix_sdv_schedule_game_date", "sdv_schedule", ["game_date"])

    op.create_table(
        "data_quality_checks",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.Column("season", sa.Integer(), nullable=True),
        sa.Column("dataset", sa.String(length=64), nullable=False),
        sa.Column("check_name", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("detail", sa.String(length=1024), nullable=True),
        sa.Column("metrics", sa.JSON(), nullable=True),
        sa.Column(
            "snapshot_id", sa.Integer(), sa.ForeignKey("source_snapshots.id"), nullable=True
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_data_quality_checks_run_id", "data_quality_checks", ["run_id"])


def downgrade() -> None:
    op.drop_table("data_quality_checks")
    op.drop_table("sdv_schedule")
    op.drop_table("sdv_shots")
    op.drop_table("sdv_player_box")
    op.drop_column("model_runs", "source_snapshot_ids")
