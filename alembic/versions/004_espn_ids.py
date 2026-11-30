"""switch players and games to ESPN ids

Destructive: empties every table keyed by NBA player or game ids. The next
chiron-load-sdv run rebuilds players, games, stats and shots from the
sportsdataverse mirror using ESPN ids, and the next training run rebuilds
features and projections. Models trained on the NBA data are deactivated.

Revision ID: 004
Revises: 003
Create Date: 2026-11-30
"""

from typing import Sequence, Union

from alembic import op

revision: str = "004"
down_revision: Union[str, None] = "003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Children before parents, for the foreign keys to players and games.
NBA_ID_TABLES = (
    "fantasy_projections",
    "engineered_features",
    "cv_features",
    "shot_chart_images",
    "shot_events",
    "player_game_stats",
    "games",
    "players",
)


def upgrade() -> None:
    for table in NBA_ID_TABLES:
        op.execute(f"DELETE FROM {table}")
    op.execute("UPDATE model_runs SET is_active = false")
    op.execute("DELETE FROM pipeline_metadata WHERE pipeline_name = 'sdv_sync'")


def downgrade() -> None:
    # The NBA-sourced rows are gone; there is nothing to restore.
    pass
