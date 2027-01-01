"""abilityai/trinity-enterprise#1625 — a door records the account it matched.

``schedule_executions.source_matched_user_id`` records, platform-side, the
account a channel DM, a public-link session or a keyless MCP caller verified
and matched at dispatch, so the turn is rated as that account. Nullable, no
backfill: old rows stay NULL and are rated as before. ``IF NOT EXISTS`` on both
directions: a fresh PostgreSQL build meets a column that already exists (the
0052 rule).

Mirrors the SQLite ``execution_source_matched_user`` migration.

Revision ID: 0128_execution_source_matched_user
Revises: 0127_operator_queue_raise_history
"""
from alembic import op


revision = "0128_execution_source_matched_user"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE schedule_executions "
        "ADD COLUMN IF NOT EXISTS source_matched_user_id INTEGER"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE schedule_executions DROP COLUMN IF EXISTS source_matched_user_id")
