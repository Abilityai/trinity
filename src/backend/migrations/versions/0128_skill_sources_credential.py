"""A skills-library source may carry its own clone credential (requirements/skills.md §21.1.7).

One nullable column on ``skill_sources``: ``credential_encrypted``, an
AES-256-GCM envelope (Invariant #12) over the source's token, optional
basic-auth username and the host the credential is bound to. NULL means the
platform token for the host, else anonymous, which is what every existing row
means today, so there is no backfill. ``IF NOT EXISTS`` on both directions: a
fresh PostgreSQL build meets a column that already exists (the 0052 rule).
Mirrors the SQLite ``skill_sources_credential`` migration.

Revision ID: 0128_skill_sources_credential
Revises: 0127_operator_queue_raise_history
"""
from alembic import op

revision = "0128_skill_sources_credential"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE skill_sources ADD COLUMN IF NOT EXISTS credential_encrypted TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE skill_sources DROP COLUMN IF EXISTS credential_encrypted")
