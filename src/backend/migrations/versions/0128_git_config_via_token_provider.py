"""Mark agents created on the repo-token provider's credential (abilityai/trinity-enterprise#1279).

Such an agent never held the platform PAT, and a rebuild from nothing has no old
container to read that from. Existing rows default to 0 and keep the platform PAT.

`IF NOT EXISTS` on both directions: a fresh PostgreSQL build runs
`init_schema_postgres` first and then meets a column that already exists (the
0052 rule).

Revision ID: 0128_git_config_via_token_provider
Revises: 0127_operator_queue_raise_history
"""
from alembic import op

revision = "0128_git_config_via_token_provider"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE agent_git_config ADD COLUMN IF NOT EXISTS via_token_provider INTEGER DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE agent_git_config DROP COLUMN IF EXISTS via_token_provider")
