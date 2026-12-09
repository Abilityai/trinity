"""A script playbook run is marked on its execution row (#1512).

One nullable TEXT column on ``schedule_executions``, ``script_run``: a JSON
object (playbook, script, exit code, commit, ...) written by the script runner;
NULL means a model run, so every existing row reads as before. No default, no
backfill, no index. ``IF NOT EXISTS`` on both directions: a fresh PostgreSQL
build meets a column that already exists (the 0052 rule). Mirrors the SQLite
``execution_script_run`` migration.

Revision ID: 0128_execution_script_run
Revises: 0127_operator_queue_raise_history
"""
from alembic import op

revision = "0128_execution_script_run"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE schedule_executions ADD COLUMN IF NOT EXISTS script_run TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE schedule_executions DROP COLUMN IF EXISTS script_run")
