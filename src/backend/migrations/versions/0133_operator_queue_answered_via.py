"""The door an answer to an ask came through (abilityai/trinity-enterprise#1631).

One nullable column on ``operator_queue``: ``answered_via``. No backfill: NULL
is "not answered, or answered before this column". ``IF NOT EXISTS`` on both
directions: a fresh PostgreSQL build meets a column that already exists (the
0052 rule). Mirrors the SQLite ``operator_queue_answered_via`` migration.

Revision ID: 0133_operator_queue_answered_via
Revises: 0132_agent_ownership_runtime
"""
from alembic import op

revision = "0133_operator_queue_answered_via"
down_revision = "0132_agent_ownership_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE operator_queue ADD COLUMN IF NOT EXISTS answered_via TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE operator_queue DROP COLUMN IF EXISTS answered_via")
