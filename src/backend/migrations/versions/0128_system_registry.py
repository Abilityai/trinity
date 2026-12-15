"""system_registry — the systems a deploy or apply wrote, recorded rather than inferred.

PostgreSQL half of the dual-track pair; the SQLite half is
``db/migrations.py::system_registry_table``.

``GET /api/systems`` listed a tag as a system when some carrier was named
``<tag>-*``, so a role tag equal to an agent-name prefix listed a phantom
system. Deploy and apply now write one row per system name, and the list reads
it. Additive, no backfill: systems written before it keep their view, audit or
legacy evidence. Chained after 0127_operator_queue_raise_history so the
version-line keeps ONE head (#2068).

Revision ID: 0128_system_registry
Revises: 0127_operator_queue_raise_history
"""
import sqlalchemy as sa
from alembic import op


revision = "0128_system_registry"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None

_TABLE = "system_registry"


def upgrade() -> None:
    # Guarded: a FRESH PostgreSQL database is built from the live schema before
    # the revisions run, so the table can already exist here.
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("name", sa.Text(), primary_key=True),
            sa.Column("naming", sa.Text(), nullable=False),
            sa.Column("recorded_by", sa.Text()),
            sa.Column("recorded_at", sa.Text(), nullable=False),
        )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS system_registry")
