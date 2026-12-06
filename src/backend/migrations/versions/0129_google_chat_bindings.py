"""GCHAT-001 — one Google Chat app binding per agent.

`google_chat_bindings` holds one row per agent. The service-account key, the
project id and the Pub/Sub subscription live only inside the AES-256-GCM
envelope in `credentials_encrypted` (Invariant #12).

Mirrors the SQLite `google_chat_bindings` migration. Chained after
0128_google_chat_webhooks (the one-way incoming-webhook table this branch is
stacked on) so the version-line keeps ONE head (#2068).

Revision ID: 0129_google_chat_bindings
Revises: 0128_google_chat_webhooks
"""
import sqlalchemy as sa
from alembic import op


revision = "0129_google_chat_bindings"
down_revision = "0128_google_chat_webhooks"
branch_labels = None
depends_on = None

_TABLE = "google_chat_bindings"


def upgrade() -> None:
    # Guarded: 0001_baseline builds every table from the live db/tables.py
    # metadata, so on a FRESH PostgreSQL database it already exists here.
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("agent_name", sa.Text(), primary_key=True),
            sa.Column("credentials_encrypted", sa.Text(), nullable=False),
            sa.Column("allowed_spaces", sa.Text()),
            sa.Column("allowed_emails", sa.Text()),
            sa.Column("allow_direct_messages", sa.Integer(), server_default="1"),
            sa.Column("allow_proactive", sa.Integer(), server_default="0"),
            sa.Column("enabled", sa.Integer(), server_default="1"),
            sa.Column("last_error", sa.Text()),
            sa.Column("last_event_at", sa.Text()),
            sa.Column("created_at", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.Text()),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table(_TABLE):
        op.drop_table(_TABLE)
