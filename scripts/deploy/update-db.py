"""Database steps of an update, run INSIDE the running backend container (#3007).

`scripts/deploy/update.sh` pipes this file into the backend with a mode:

    docker exec -i trinity-backend python - backup < scripts/deploy/update-db.py
    docker exec -i trinity-backend python - schema < scripts/deploy/update-db.py

and reads the LAST line of stdout, a JSON object whose `status` is `ok` or
`failed`. The exit status mirrors it.

It runs in whichever backend is live — before an update that is the OLD release,
which may pre-date any helper in `src/backend` — so the SQLite arms are stdlib
only and must stay that way.

backup
  SQLite: an online `sqlite3` backup (never a raw copy of a live file), checked
  with `PRAGMA quick_check`, written to a tmp name and renamed into
  `<db dir>/backups/pre-migration-<UTC YYYYMMDD-HHMMSS>.db` — the #2216
  boot-hook name, so the nightly prune reclaims it.
  PostgreSQL: a fresh `pg_dump -Fc` on EVERY update (the nightly artifact is
  day-keyed, so reusing it would hand rollback a copy hours older than the
  update), verified by its PGDMP magic and renamed into
  `<backups>/pre-update-<UTC YYYYMMDD-HHMMSS>.dump`. `pre-update-*.dump` is in
  `db/backup_primitives.ARTIFACT_PATTERNS`, so the same retention prune
  (retention days + MIN_KEEP newest) reclaims it — no second policy. The URL
  is normalised by the #2216 service's own `_pg_conninfo_and_password`
  (driver suffix dropped, password moved to PGPASSWORD — never argv).

schema
  The schema position: every applied migration the database records, hashed.
  SQLite: `schema_migrations.name` (+ `enterprise_schema_migrations` rows when
  present). PostgreSQL: `alembic_version`, plus `enterprise_alembic_version` and
  `enterprise_schema_migrations` when they exist, via `psql`. On PostgreSQL the
  enterprise track keeps its own Alembic table, so an enterprise-only revision
  moves nothing else. A probe that cannot answer is a failure, never a smaller
  hash: "could not look" must not read as "no enterprise migrations".
  Two positions differ exactly when a migration ran between them, which is
  what decides whether rolling the CODE back alone is safe.

restore <copy>
  PostgreSQL only, run by the OPERATOR from the steps `update.sh --rollback`
  prints, in a one-off backend container with the writers stopped. Checks that
  the copy can be read, empties the `public` schema, restores the copy into it.
  Prints plain sentences, not JSON, and exits 0 only when the restore is
  complete (see `_only_the_unknown_setting` for the one error it accepts).
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone


def _emit(result, code):
    print(json.dumps(result, default=str))
    sys.exit(code)


def _fail(msg):
    _emit({"status": "failed", "error": msg}, 1)


def _database():
    """('sqlite', path) or ('postgresql', url)."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if url and not url.startswith("sqlite"):
        return "postgresql", url
    path = os.environ.get("TRINITY_DB_PATH", "/data/trinity.db")
    if url.startswith("sqlite:///"):
        path = url[len("sqlite:///"):] or path
    return "sqlite", path


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _backup_dir(db_path):
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")


def _sqlite_connect_ro(db_path):
    if not os.path.isfile(db_path):
        _fail("database file not found: %s" % db_path)
    # mode=ro: a missing or mistyped path must never create an empty DB.
    return sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)


def _pg_conn():
    try:
        from services.db_backup_service import _pg_conninfo_and_password
    except Exception as exc:  # noqa: BLE001
        _fail("this backend cannot normalise DATABASE_URL for libpq (%s: %s); take a pg_dump "
              "yourself and re-run with --skip-backup" % (type(exc).__name__, exc))
    conninfo, password = _pg_conninfo_and_password(os.environ["DATABASE_URL"])
    env = dict(os.environ)
    if password:
        env["PGPASSWORD"] = password  # env only — argv is world-readable via /proc
    return conninfo, env


# --- backup ---------------------------------------------------------------------

def _sqlite_backup(db_path):
    src = _sqlite_connect_ro(db_path)
    backup_dir = _backup_dir(db_path)
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    final = os.path.join(backup_dir, "pre-migration-%s.db" % _stamp())
    tmp = "%s.tmp.%d" % (final, os.getpid())
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dst.close()
            src.close()
        if check != "ok":
            raise RuntimeError("quick_check on the copy returned %r" % check)
        os.replace(tmp, final)
    except Exception as exc:  # noqa: BLE001 — every failure is reported, not raised
        try:
            os.unlink(tmp)
        except OSError:
            pass
        _fail("%s: %s" % (type(exc).__name__, exc))
    _emit({"status": "ok", "path": final, "bytes": os.path.getsize(final)}, 0)


def _pg_backup():
    conninfo, env = _pg_conn()
    backup_dir = _backup_dir(os.environ.get("TRINITY_DB_PATH", "/data/trinity.db"))
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    final = os.path.join(backup_dir, "pre-update-%s.dump" % _stamp())
    tmp = "%s.tmp.%d" % (final, os.getpid())
    try:
        try:
            proc = subprocess.run(["pg_dump", "-Fc", "-d", conninfo, "-f", tmp],
                                  env=env, capture_output=True, timeout=3600)
        except FileNotFoundError:
            raise RuntimeError("pg_dump not found in this backend image (it predates #2216)")
        if proc.returncode != 0:
            raise RuntimeError("pg_dump exited %d: %s" % (
                proc.returncode, proc.stderr.decode("utf-8", "replace")[:500]))
        with open(tmp, "rb") as fh:
            if fh.read(5) != b"PGDMP":
                raise RuntimeError("pg_dump output is missing the PGDMP magic bytes")
        os.chmod(tmp, 0o600)
        os.replace(tmp, final)
    except Exception as exc:  # noqa: BLE001
        try:
            os.unlink(tmp)
        except OSError:
            pass
        _fail("%s: %s" % (type(exc).__name__, exc))
    _emit({"status": "ok", "path": final, "bytes": os.path.getsize(final)}, 0)


# --- restore --------------------------------------------------------------------

# pg_restore 17 writes this statement itself, whatever wrote the copy. A server older
# than 17 (the bundled one is 16) rejects it; pg_restore goes on and exits 1 (#5078).
_UNKNOWN_SETTING = (
    'pg_restore: error: could not execute query: ERROR:  unrecognized configuration '
    'parameter "transaction_timeout"\nCommand was: SET transaction_timeout = 0;\n'
)
_ONE_IGNORED = "pg_restore: warning: errors ignored on restore: 1"


def _only_the_unknown_setting(returncode, stderr):
    """Whether that statement is pg_restore's one and only complaint.

    Such a server always rejects it, so it takes one place in the count of ignored
    errors and a count of 1 means nothing else failed. Any other message from
    pg_restore, a missing count, or wording this does not know is a failure.
    """
    said = [line for line in stderr.splitlines() if line.startswith("pg_restore: ")]
    return (returncode == 1 and _UNKNOWN_SETTING in stderr
            and len(said) == 2 and said[1] == _ONE_IGNORED)


def _run_for_operator(argv, env):
    """(exit status, stderr). A missing tool is a failure like any other."""
    try:
        proc = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except FileNotFoundError:
        return 127, "%s not found in this backend image\n" % argv[0]
    return proc.returncode, proc.stderr.decode("utf-8", "replace")


def _pg_restore(path):
    conninfo, env = _pg_conn()
    env["LC_ALL"] = "C"  # pg_restore's messages are read below

    rc, err = _run_for_operator(["pg_restore", "--list", path], env)
    if rc != 0:
        sys.exit("%sThe copy %s cannot be read. The database was not touched." % (err, path))

    # Empty the schema first: --clean drops only what the copy holds, so tables from
    # the newer migrations would survive while alembic_version goes back, and the next
    # update's CREATE TABLE crash-loops the backend. Enterprise tables live here too.
    rc, err = _run_for_operator(
        ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", conninfo,
         "-c", "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"], env)
    if rc != 0:
        sys.exit("%sThe restore FAILED: the old contents could not be removed. "
                 "Do not go on with the next step." % err)

    rc, err = _run_for_operator(["pg_restore", "--no-owner", "--dbname", conninfo, path], env)
    if rc != 0 and not _only_the_unknown_setting(rc, err):
        sys.exit("%sThe restore FAILED (pg_restore exited %d, its messages are above). "
                 "Do not go on with the next step. Once the cause is fixed, this step can be "
                 "run again." % (err, rc))
    print("The database is restored from %s. Go on with the next step." % path)


# --- schema position --------------------------------------------------------------

def _position(lines):
    digest = hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()[:16]
    return digest


def _sqlite_schema(db_path):
    conn = _sqlite_connect_ro(db_path)
    try:
        lines = ["oss:%s" % r[0] for r in conn.execute("SELECT name FROM schema_migrations")]
        oss = len(lines)
        has_ent = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='enterprise_schema_migrations'"
        ).fetchone()
        ent = []
        if has_ent:
            ent = ["ent:%s" % "|".join(str(c) for c in r)
                   for r in conn.execute("SELECT * FROM enterprise_schema_migrations")]
    except sqlite3.Error as exc:
        _fail("could not read the migration history: %s" % exc)
    finally:
        conn.close()
    _emit({"status": "ok", "backend": "sqlite", "position": _position(lines + ent),
           "oss": oss, "enterprise": len(ent)}, 0)


def _psql(conninfo, env, sql):
    try:
        proc = subprocess.run(["psql", "-X", "-At", "-d", conninfo, "-c", sql],
                              env=env, capture_output=True, timeout=60)
    except FileNotFoundError:
        _fail("psql not found in this backend image")
    return proc.returncode, proc.stdout.decode("utf-8", "replace").splitlines()


def _pg_table_exists(conninfo, env, table):
    rc, out = _psql(conninfo, env, "SELECT to_regclass('%s') IS NOT NULL" % table)
    if rc != 0 or out not in (["t"], ["f"]):
        _fail("could not tell whether %s exists" % table)
    return out == ["t"]


def _pg_schema():
    conninfo, env = _pg_conn()
    rc, heads = _psql(conninfo, env, "SELECT version_num FROM alembic_version")
    if rc != 0:
        _fail("could not read alembic_version")
    lines = ["alembic:%s" % h for h in heads if h]
    ent = []
    if _pg_table_exists(conninfo, env, "enterprise_alembic_version"):
        rc, rows = _psql(conninfo, env, "SELECT version_num FROM enterprise_alembic_version")
        if rc != 0:
            _fail("could not read enterprise_alembic_version")
        ent += ["ent-alembic:%s" % r for r in rows if r]
    if _pg_table_exists(conninfo, env, "enterprise_schema_migrations"):
        rc, rows = _psql(conninfo, env, "SELECT * FROM enterprise_schema_migrations")
        if rc != 0:
            _fail("could not read enterprise_schema_migrations")
        ent += ["ent:%s" % r for r in rows if r]
    _emit({"status": "ok", "backend": "postgresql", "position": _position(lines + ent),
           "oss": ",".join(sorted(h for h in heads if h)), "enterprise": len(ent)}, 0)


def main(argv):
    mode = argv[1] if len(argv) > 1 else "backup"
    kind, target = _database()
    if mode == "backup":
        _pg_backup() if kind == "postgresql" else _sqlite_backup(target)
    elif mode == "schema":
        _pg_schema() if kind == "postgresql" else _sqlite_schema(target)
    elif mode == "restore":
        if kind != "postgresql" or len(argv) != 3:
            _fail("restore takes the path of one copy, on a PostgreSQL install")
        _pg_restore(argv[2])
    else:
        _fail("unknown mode %r (expected backup, schema or restore)" % mode)


main(sys.argv)
