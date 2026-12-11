"""GCHAT-WEBHOOK — per-agent named Google Chat incoming-webhook bindings.

``google_chat_webhooks`` holds one row per (agent, binding name). The webhook
URL is the credential, so it is stored only inside the AES-256-GCM envelope in
``webhook_url_encrypted`` (Invariant #12).

Mirrors the SQLite ``google_chat_webhooks`` migration. Chained after
0127_operator_queue_raise_history so the version-line keeps ONE head (#2068).

Revision ID: 0128_google_chat_webhooks
Revises: 0127_operator_queue_raise_history
"""
import sqlalchemy as sa
from alembic import op


revision = "0128_google_chat_webhooks"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None

_TABLE = "google_chat_webhooks"


def upgrade() -> None:
    # Guarded: 0001_baseline builds every table from the live db/tables.py
    # metadata, so on a FRESH PostgreSQL database it already exists here.
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("agent_name", sa.Text(), nullable=False),
            sa.Column("name", sa.Text(), nullable=False),
            sa.Column("space", sa.Text(), nullable=False),
            sa.Column("webhook_url_encrypted", sa.Text(), nullable=False),
            sa.Column("token_hint", sa.Text()),
            sa.Column("message_prefix", sa.Text()),
            sa.Column("notify_min_priority", sa.Text()),
            sa.Column("enabled", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("last_error", sa.Text()),
            sa.Column("last_posted_at", sa.Text()),
            sa.Column("created_at", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.Text(), nullable=False),
            sa.UniqueConstraint("agent_name", "name"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table(_TABLE):
        op.drop_table(_TABLE)
