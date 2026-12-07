"""GCHAT-APPROVAL — approval-gated Google Chat webhook bindings.

Adds `requires_approval` and `approval_notice` to `google_chat_webhooks` and
creates `google_chat_webhook_held_posts`, the posts held until a person
approves them.

Mirrors the SQLite `google_chat_webhook_approval` migration. Chained after
0128_google_chat_webhooks so the version-line keeps ONE head (#2068).

Revision ID: 0129_google_chat_webhook_approval
Revises: 0128_google_chat_webhooks
"""
import sqlalchemy as sa
from alembic import op


revision = "0129_google_chat_webhook_approval"
down_revision = "0128_google_chat_webhooks"
branch_labels = None
depends_on = None

_HOOKS = "google_chat_webhooks"
_HELD = "google_chat_webhook_held_posts"


def upgrade() -> None:
    # Guarded: 0001_baseline builds every table from the live db/tables.py
    # metadata, so on a FRESH PostgreSQL database these already exist here.
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns(_HOOKS)}
    if "requires_approval" not in columns:
        op.add_column(_HOOKS, sa.Column("requires_approval", sa.Integer(), nullable=False, server_default="0"))
    if "approval_notice" not in columns:
        op.add_column(_HOOKS, sa.Column("approval_notice", sa.Text()))
    if not inspector.has_table(_HELD):
        op.create_table(
            _HELD,
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("agent_name", sa.Text(), nullable=False),
            sa.Column("webhook_name", sa.Text(), nullable=False),
            sa.Column("ask_id", sa.Text()),
            sa.Column("request_id", sa.Text(), nullable=False, unique=True),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("card_json", sa.Text()),
            sa.Column("thread_key", sa.Text()),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("detail", sa.Text()),
            sa.Column("decided_by", sa.Text()),
            sa.Column("message_name", sa.Text()),
            sa.Column("created_at", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.Text(), nullable=False),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table(_HELD):
        op.drop_table(_HELD)
    columns = {c["name"] for c in inspector.get_columns(_HOOKS)}
    if "approval_notice" in columns:
        op.drop_column(_HOOKS, "approval_notice")
    if "requires_approval" in columns:
        op.drop_column(_HOOKS, "requires_approval")
