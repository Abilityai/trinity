"""GCHAT-QUIET — quiet hours on Google Chat webhook bindings.

Adds `quiet_hours` (JSON text: timezone, days, start, end,
bypass_min_priority; NULL = posts at any time) to `google_chat_webhooks`.

Mirrors the SQLite `google_chat_webhook_quiet_hours` migration.

Revision ID: 0130_google_chat_webhook_quiet_hours
Revises: 0129_google_chat_webhook_approval
"""
import sqlalchemy as sa
from alembic import op


revision = "0130_google_chat_webhook_quiet_hours"
down_revision = "0129_google_chat_webhook_approval"
branch_labels = None
depends_on = None

_HOOKS = "google_chat_webhooks"


def upgrade() -> None:
    # Guarded: 0001_baseline builds every table from the live db/tables.py
    # metadata, so on a FRESH PostgreSQL database the column already exists.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_HOOKS)}
    if "quiet_hours" not in columns:
        op.add_column(_HOOKS, sa.Column("quiet_hours", sa.Text()))


def downgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_HOOKS)}
    if "quiet_hours" in columns:
        op.drop_column(_HOOKS, "quiet_hours")
