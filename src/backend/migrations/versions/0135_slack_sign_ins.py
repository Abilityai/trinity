"""Who confirmed an emailed code in a Slack direct message
(abilityai/trinity-enterprise#1688).

One row per Slack user and workspace. A new table with no backfill. ``IF NOT
EXISTS``: a fresh PostgreSQL build meets the table already made from the schema
(the 0052 rule). Mirrors the SQLite ``slack_sign_ins`` migration.

Revision ID: 0135_slack_sign_ins
Revises: 0133_operator_queue_answered_via
"""
from alembic import op

revision = "0135_slack_sign_ins"
down_revision = "0133_operator_queue_answered_via"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS slack_sign_ins (
            team_id TEXT NOT NULL,
            slack_user_id TEXT NOT NULL,
            verified_email TEXT NOT NULL,
            verified_at TEXT NOT NULL,
            PRIMARY KEY (team_id, slack_user_id)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS slack_sign_ins")
