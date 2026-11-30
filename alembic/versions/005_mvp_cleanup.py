"""drop CV, ML and shot tables for the eight-category MVP

Destructive: drops the shot, CV, feature, model and projection tables and the
fantasy-point columns on player_game_stats. The next chiron-load-sdv run
rebuilds games and stats because MAPPING_VERSION changed.

Revision ID: 005
Revises: 004
Create Date: 2026-11-30
"""

from typing import Sequence, Union

from alembic import op

revision: str = "005"
down_revision: Union[str, None] = "004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Children before parents, for the foreign keys between them.
DROPPED_TABLES = (
    "fantasy_projections",
    "model_runs",
    "engineered_features",
    "cv_features",
    "shot_chart_images",
    "shot_events",
    "sdv_shots",
)
DROPPED_STAT_COLUMNS = ("usage_pct", "pace", "efg_pct", "ts_pct", "fantasy_points")
RETIRED_PIPELINES = ("ingestion", "cv", "training", "sdv_sync")


def upgrade() -> None:
    for table in DROPPED_TABLES:
        op.drop_table(table)
    with op.batch_alter_table("player_game_stats") as batch:
        for column in DROPPED_STAT_COLUMNS:
            batch.drop_column(column)
    names = ", ".join(f"'{name}'" for name in RETIRED_PIPELINES)
    op.execute(f"DELETE FROM pipeline_metadata WHERE pipeline_name IN ({names})")


def downgrade() -> None:
    raise NotImplementedError("005 drops tables and their data; restore from a backup instead")
