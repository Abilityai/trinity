"""The owner's own OpenCode model provider, on the agent's ownership row
(trinity-enterprise#1385).

One nullable column on ``agent_ownership``: ``opencode_provider``, JSON
``{id, base_url}``; NULL = none. No key is stored. No backfill. ``IF NOT
EXISTS`` on both directions: a fresh PostgreSQL build meets a column that
already exists (the 0052 rule). Mirrors the SQLite
``agent_ownership_opencode_provider`` migration.

Revision ID: 0133_agent_ownership_opencode_provider
Revises: 0132_agent_ownership_runtime
"""
from alembic import op

revision = "0133_agent_ownership_opencode_provider"
down_revision = "0132_agent_ownership_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE agent_ownership ADD COLUMN IF NOT EXISTS opencode_provider TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE agent_ownership DROP COLUMN IF EXISTS opencode_provider")
