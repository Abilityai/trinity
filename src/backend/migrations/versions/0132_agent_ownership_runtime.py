"""The runtime an agent runs on, on its ownership row (#5118).

Two nullable columns on ``agent_ownership``: ``runtime`` and ``runtime_model``.
NULL runtime = not on record. No backfill here: only the agent's container
knows the value, so ``services/agent_runtime_record.py`` fills it at boot.
``IF NOT EXISTS`` on both directions: a fresh PostgreSQL build meets columns
that already exist (the 0052 rule). Mirrors the SQLite
``agent_ownership_runtime`` migration.

Revision ID: 0132_agent_ownership_runtime
Revises: 0131_git_config_via_token_provider
"""
from alembic import op

revision = "0132_agent_ownership_runtime"
down_revision = "0131_git_config_via_token_provider"
branch_labels = None
depends_on = None

_COLUMNS = ("runtime", "runtime_model")


def upgrade() -> None:
    for name in _COLUMNS:
        op.execute(f"ALTER TABLE agent_ownership ADD COLUMN IF NOT EXISTS {name} TEXT")


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE agent_ownership DROP COLUMN IF EXISTS {name}")
