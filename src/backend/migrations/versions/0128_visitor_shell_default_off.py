"""visitor_shell_default_off — existing agents keep their visitor_shell answer
(abilityai/trinity-enterprise#1624).

PostgreSQL half of the dual-track pair; the SQLite half is
``db/migrations.py::visitor_shell_default_off``. Both run the shared
``run_visitor_shell_default_off``: every ``agent_ownership.guardrails_config``
that read ``visitor_shell`` on only because the value was missing (NULL, empty
text, JSON ``null``, an object without the key) gets ``"visitor_shell": true``
written, so the new default (off) changes no existing agent. The live,
non-ephemeral agents that are on afterwards are recorded in ``system_settings``
for the boot step that files one alert each, in this same transaction. Data
only — no DDL. Chained after 0127 so the version-line keeps ONE head (#2068).

Revision ID: 0128_visitor_shell_default_off
Revises: 0127_operator_queue_raise_history
"""
from alembic import op
from sqlalchemy import text


revision = "0128_visitor_shell_default_off"
down_revision = "0127_operator_queue_raise_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from db.migrations import run_visitor_shell_default_off
    from utils.helpers import utc_now_iso

    bind = op.get_bind()

    def _run(sql, params, fetch=False):
        result = bind.execute(text(sql), params)
        return result.fetchall() if fetch else None

    run_visitor_shell_default_off(_run, now_iso=utc_now_iso())


def downgrade() -> None:
    # Deliberately a no-op: a written `true` cannot be told apart from an
    # owner's own later choice of `true`, and removing it would turn the shell
    # off for an owner who chose it.
    pass
