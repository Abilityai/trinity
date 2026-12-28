"""Whose turn an agent ended its own ask in (abilityai/trinity-enterprise#1632).

One nullable column on ``operator_queue``: ``ended_for``, written in the same
UPDATE as the ending when the agent withdraws or replaces its own pending ask.
No default, no backfill: NULL means "not known". ``IF NOT EXISTS`` on both
directions: a fresh PostgreSQL build meets a column that already exists (the
0052 rule). Mirrors the SQLite ``operator_queue_ended_for`` migration.

Revision ID: 0134_operator_queue_ended_for
Revises: 0133_operator_queue_answered_via
"""
from alembic import op

revision = "0134_operator_queue_ended_for"
down_revision = "0133_operator_queue_answered_via"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE operator_queue ADD COLUMN IF NOT EXISTS ended_for TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE operator_queue DROP COLUMN IF EXISTS ended_for")
