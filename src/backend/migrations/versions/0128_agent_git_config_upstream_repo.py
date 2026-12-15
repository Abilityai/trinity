"""agent_git_config_upstream_repo — a fork-to-own agent's template (#3633).

PostgreSQL half of the dual-track pair; the SQLite half is
``db/migrations.py::agent_git_config_upstream_repo``.

Adds the nullable ``agent_git_config.upstream_repo``: the template a
fork-to-own agent was copied from (trinity-enterprise#93). It was baked only
into the creating container's ``GIT_UPSTREAM_REPO`` env, so a container rebuilt
from nothing came back without it. No backfill.

Revision ID: 0128_agent_git_config_upstream_repo
Revises: 0127_operator_queue_raise_history
"""
from alembic import op


revision = "0128_agent_git_config_upstream_repo"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `IF NOT EXISTS`: a fresh PostgreSQL database is built from db/schema.py's
    # DDL, which already declares the column, and only THEN runs revisions.
    op.execute("ALTER TABLE agent_git_config ADD COLUMN IF NOT EXISTS upstream_repo TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE agent_git_config DROP COLUMN IF EXISTS upstream_repo")
