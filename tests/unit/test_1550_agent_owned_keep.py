"""An edition module's agent-keyed record survives the purge cascade when
registered ``keep=True`` and still follows a rename (abilityai/trinity-enterprise#1550).

Drives the real ``cascade_rename`` / ``cascade_delete`` on a scratch SQLite
engine holding only the registered tables (absent OSS tables are skipped).
"""
import sqlalchemy as sa

from db import agent_cleanup


def _engine():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE keep_rec (agent_name TEXT)"))
        c.execute(sa.text("CREATE TABLE drop_rec (agent_name TEXT)"))
        c.execute(sa.text("CREATE TABLE agent_tags (agent_name TEXT, tag TEXT)"))  # the reports-to sweep
        c.execute(sa.text("INSERT INTO keep_rec VALUES ('a'), ('b')"))
        c.execute(sa.text("INSERT INTO drop_rec VALUES ('a'), ('b')"))
    return eng


def test_keep_follows_rename_and_survives_delete_while_default_is_deleted(monkeypatch):
    monkeypatch.setattr(agent_cleanup, "EXTRA_AGENT_REFS", [])
    monkeypatch.setattr(agent_cleanup, "EXTRA_KEEP_ON_DELETE", [])
    agent_cleanup.register_agent_owned_table("keep_rec", keep=True)
    agent_cleanup.register_agent_owned_table("drop_rec")
    eng = _engine()
    with eng.begin() as c:
        agent_cleanup.cascade_rename(c, "a", "a2")
        agent_cleanup.cascade_delete(c, "a2")
        keep = sorted(r[0] for r in c.execute(sa.text("SELECT agent_name FROM keep_rec")))
        drop = sorted(r[0] for r in c.execute(sa.text("SELECT agent_name FROM drop_rec")))
    assert keep == ["a2", "b"]
    assert drop == ["b"]
