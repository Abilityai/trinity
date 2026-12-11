"""requirements/github.md §11.22 — the host an agent's repository lives on.

``agent_git_config.git_base_url``: nullable, no backfill. NULL means the
template host, which every existing row was bound to.

Mirrors the SQLite ``agent_git_config_git_base_url`` migration.

Revision ID: 0128_agent_git_config_git_base_url
Revises: 0127_operator_queue_raise_history
"""
from alembic import op


revision = "0128_agent_git_config_git_base_url"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agent_git_config "
        "ADD COLUMN IF NOT EXISTS git_base_url TEXT"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agent_git_config DROP COLUMN IF EXISTS git_base_url")
