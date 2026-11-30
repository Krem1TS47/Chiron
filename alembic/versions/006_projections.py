"""projection runs and per-player projections

Revision ID: 006
Revises: 005
Create Date: 2026-11-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "006"
down_revision: Union[str, None] = "005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PROJECTED_COLUMNS = (
    "minutes",
    "points",
    "rebounds",
    "assists",
    "steals",
    "blocks",
    "fg3_made",
    "fg_made",
    "fg_attempted",
    "ft_made",
    "ft_attempted",
)


def upgrade() -> None:
    op.create_table(
        "projection_runs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True
        ),
        sa.Column("as_of_date", sa.Date(), nullable=False),
        sa.Column("season", sa.String(length=16), nullable=False),
        sa.Column("model_version", sa.Integer(), nullable=False),
        sa.Column("horizon_games", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        sa.Column("methods", sa.JSON(), nullable=True),
        sa.Column("backtest", sa.JSON(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_projection_runs_run_id", "projection_runs", ["run_id"])

    op.create_table(
        "player_projections",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "projection_run_id",
            sa.Integer(),
            sa.ForeignKey("projection_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("player_id", sa.Integer(), sa.ForeignKey("players.id"), nullable=False),
        sa.Column("games_season", sa.Integer(), nullable=False),
        sa.Column("games_prev_season", sa.Integer(), nullable=False),
        sa.Column("last_game_date", sa.Date(), nullable=False),
        *[sa.Column(name, sa.Float(), nullable=False) for name in PROJECTED_COLUMNS],
        sa.Column("inputs", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("projection_run_id", "player_id", name="uq_player_projection"),
    )
    op.create_index(
        "ix_player_projections_projection_run_id", "player_projections", ["projection_run_id"]
    )
    op.create_index("ix_player_projections_player_id", "player_projections", ["player_id"])


def downgrade() -> None:
    op.drop_table("player_projections")
    op.drop_table("projection_runs")
