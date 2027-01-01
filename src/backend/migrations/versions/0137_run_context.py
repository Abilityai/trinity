"""What admission noted about an agent's call, on everything it starts
(trinity-enterprise#1987).

``run_context TEXT`` on ``schedule_executions`` and on ``agent_loops``: an
opaque value the run-context admitter may hand back for a call it admits. A loop
keeps it because later iterations run after the starter's turn has ended. NULL =
nothing noted; no backfill. ``IF NOT EXISTS`` on both directions: a fresh
PostgreSQL build meets columns that already exist (the 0052 rule). Mirrors the
SQLite ``run_context`` migration.

Revision ID: 0137_run_context
Revises: 0136_agent_ownership_opencode_provider
"""
from alembic import op

revision = "0137_run_context"
down_revision = "0136_agent_ownership_opencode_provider"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE schedule_executions ADD COLUMN IF NOT EXISTS run_context TEXT")
    op.execute("ALTER TABLE agent_loops ADD COLUMN IF NOT EXISTS run_context TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE agent_loops DROP COLUMN IF EXISTS run_context")
    op.execute("ALTER TABLE schedule_executions DROP COLUMN IF EXISTS run_context")
