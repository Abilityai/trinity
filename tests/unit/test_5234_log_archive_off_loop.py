"""Log archival must not hold the event loop, and one worker runs it (#5234).

The nightly job hashed, compressed and verified multi-GB files directly in a
coroutine, in every uvicorn worker. Both workers froze for ~100 s each night, so
every schedule that fired at 03:00 UTC timed out at the scheduler and was lost.
The two workers also staged the same file at the same path: one could truncate
the archive the other had just verified and was about to store, after which the
other deleted the original log.

These tests run the real service on real files in a temporary directory. Only
Redis and the alarm probe's database are replaced.
"""
from __future__ import annotations

import asyncio
import gzip
import os
import threading
import time
import tracemalloc
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

OLD_LOG = "agents-2020-01-01.json"
OLD_ARCHIVE = OLD_LOG + ".gz"


class _FakeRedis:
    """Just the commands `SingleFlightLock` sends."""

    def __init__(self):
        self.keys: dict = {}
        self.refreshes = 0

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    def register_script(self, source):
        import redis_breaker_util as rbu

        def _run(keys, args, client=None):
            mine = self.keys.get(keys[0]) == args[0]
            if source == rbu.LEASE_RELEASE_LUA:
                if mine:
                    del self.keys[keys[0]]
                return int(mine)
            self.refreshes += 1
            return int(mine)

        return _run


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A service over temporary log and archive directories, and its Redis."""
    from services import archive_storage, log_archive_service as las

    logs = tmp_path / "logs"
    logs.mkdir()
    storage = archive_storage.LocalArchiveStorage(str(tmp_path / "archives"))
    redis = _FakeRedis()
    probe_threads = []
    monkeypatch.setattr(las, "LOG_DIR", logs)
    monkeypatch.setattr(las, "get_breaker_redis", lambda: redis, raising=False)
    monkeypatch.setattr(archive_storage, "get_archive_storage", lambda: storage)
    monkeypatch.setattr(
        archive_storage, "probe_archive_writability",
        lambda: probe_threads.append(threading.get_ident()) or True,
    )

    def service():
        s = las.LogArchiveService()
        s.storage = storage
        return s

    ns = MagicMock()
    ns.las, ns.logs, ns.storage, ns.redis = las, logs, storage, redis
    ns.archives, ns.service, ns.probe_threads = storage.archive_path, service, probe_threads
    return ns


def _write_old_log(env, payload=b'{"message": "x"}\n' * 2000):
    path = env.logs / OLD_LOG
    path.write_bytes(payload)
    return payload


def _staged(env):
    staging = env.archives / ".staging"
    return [p for p in staging.rglob("*")] if staging.exists() else []


@pytest.mark.asyncio
async def test_no_file_work_runs_on_the_event_loop_thread(env, monkeypatch):
    payload = _write_old_log(env)
    from services import archive_storage

    seen: dict = {"probe": env.probe_threads}

    def _spy(owner, name, label):
        real = getattr(owner, name)

        def _wrapped(*a, **kw):
            seen.setdefault(label, []).append(threading.get_ident())
            return real(*a, **kw)

        monkeypatch.setattr(owner, name, _wrapped)

    service = env.service()
    _spy(service, "_calculate_checksum", "checksum")
    _spy(env.las.gzip, "open", "gzip")
    _spy(archive_storage.shutil, "move", "move")
    _spy(env.las.Path, "unlink", "unlink")

    result = await service.archive_old_logs(retention_days=1)

    assert result["files_processed"] == 1 and result["errors"] == []
    assert gzip.decompress((env.archives / OLD_ARCHIVE).read_bytes()) == payload
    assert not (env.logs / OLD_LOG).exists()
    loop_thread = threading.get_ident()
    assert set(seen) == {"probe", "checksum", "gzip", "move", "unlink"}
    on_loop = sorted(label for label, ids in seen.items() if loop_thread in ids)
    assert on_loop == []


@pytest.mark.asyncio
async def test_the_loop_keeps_running_while_a_file_is_hashed(env, monkeypatch):
    _write_old_log(env)
    service = env.service()
    real = service._calculate_checksum
    monkeypatch.setattr(
        service, "_calculate_checksum", lambda p: time.sleep(0.4) or real(p))

    run = asyncio.create_task(service.archive_old_logs(retention_days=1))
    ticks = 0
    while not run.done():
        await asyncio.sleep(0.01)
        ticks += 1

    assert (await run)["files_processed"] == 1
    assert ticks >= 10, f"the loop woke only {ticks} times in 0.4 s"


@pytest.mark.asyncio
async def test_a_second_worker_skips_while_one_is_archiving(env, monkeypatch):
    _write_old_log(env)
    real = env.las.LogArchiveService._calculate_checksum
    monkeypatch.setattr(env.las.LogArchiveService, "_calculate_checksum",
                        lambda self, p: time.sleep(0.3) or real(self, p))
    first, second = await asyncio.gather(
        env.service().archive_old_logs(retention_days=1),
        env.service().archive_old_logs(retention_days=1),
    )

    ran, skipped = sorted((first, second), key=lambda r: r["files_processed"], reverse=True)
    assert ran["files_processed"] == 1 and ran["errors"] == []
    assert skipped["skipped"] is True
    assert skipped["files_processed"] == 0 and skipped["errors"] == []
    # Released at the end, so the next run (or an admin's) is not refused.
    assert env.redis.keys == {}


@pytest.mark.asyncio
async def test_the_lease_is_released_when_the_run_fails(env, monkeypatch):
    service = env.service()
    monkeypatch.setattr(
        service, "_expired_files", MagicMock(side_effect=RuntimeError("boom")), raising=False)
    with pytest.raises(RuntimeError):
        await service.archive_old_logs(retention_days=1)
    assert env.redis.keys == {}


@pytest.mark.asyncio
async def test_the_lease_is_renewed_during_a_long_file(env, monkeypatch):
    """One file can take longer than the lease. Without a renewal a second
    worker would start on it half way through."""
    _write_old_log(env)
    monkeypatch.setattr(env.las, "_LEASE_RENEW_SECONDS", 0.05, raising=False)
    service = env.service()
    real = service._calculate_checksum
    monkeypatch.setattr(
        service, "_calculate_checksum", lambda p: time.sleep(0.4) or real(p))

    await service.archive_old_logs(retention_days=1)
    assert env.redis.refreshes >= 2


@pytest.mark.asyncio
async def test_without_redis_two_runs_cannot_damage_each_others_archive(env, monkeypatch):
    """The lease fails open, so two workers can still overlap. Held at the worst
    point: B opens its staging file after A verified its own and before A stores
    it. With one shared staging path B would truncate A's verified archive."""
    payload = _write_old_log(env)
    monkeypatch.setattr(env.las, "get_breaker_redis", lambda: None, raising=False)
    a, b = env.service(), env.service()
    a_verified, b_opened = threading.Event(), threading.Event()
    at_store = {}

    real_store = env.storage.store_archive

    async def _store(path, metadata=None):
        if not a_verified.is_set():
            a_verified.set()
            await asyncio.to_thread(b_opened.wait, 5)
            at_store["a"] = gzip.decompress(path.read_bytes())
        return await real_store(path, metadata)

    monkeypatch.setattr(env.storage, "store_archive", _store)

    real_open = gzip.open
    opened_for_write = []

    def _open(path, mode="rb", **kw):
        if "w" not in mode:
            return real_open(path, mode, **kw)
        opened_for_write.append(path)
        if len(opened_for_write) == 1:
            return real_open(path, mode, **kw)
        a_verified.wait(5)
        handle = real_open(path, mode, **kw)
        b_opened.set()
        return handle

    monkeypatch.setattr(env.las.gzip, "open", _open)

    results = await asyncio.gather(
        a.archive_old_logs(retention_days=1), b.archive_old_logs(retention_days=1))

    assert len(opened_for_write) == 2, "the two runs did not overlap"
    assert at_store["a"] == payload
    assert [r["errors"] for r in results] == [[], []]
    assert gzip.decompress((env.archives / OLD_ARCHIVE).read_bytes()) == payload


@pytest.mark.asyncio
async def test_verifying_does_not_load_the_whole_file(env):
    """The verify step read the decompressed file in one piece: 2.3 GB of memory
    for the log in the report."""
    source = env.logs / OLD_LOG
    size = 64 * 1024 * 1024
    with open(source, "wb") as f:
        f.truncate(size)
    dest = env.archives / OLD_ARCHIVE

    tracemalloc.start()
    try:
        assert await env.service()._compress_file(source, dest)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < size / 4, f"peak {peak / 1024 / 1024:.0f} MB for a 64 MB file"


@pytest.mark.asyncio
async def test_a_corrupt_archive_keeps_the_original(env, monkeypatch):
    payload = _write_old_log(env)
    service = env.service()
    monkeypatch.setattr(service, "_calculate_checksum", lambda p: "not-the-checksum")

    result = await service.archive_old_logs(retention_days=1)

    assert result["files_processed"] == 0
    assert result["errors"] == [f"Compression failed: {OLD_LOG}"]
    assert (env.logs / OLD_LOG).read_bytes() == payload
    assert not (env.archives / OLD_ARCHIVE).exists()
    assert _staged(env) == []


@pytest.mark.asyncio
async def test_staging_left_by_a_killed_run_is_swept_and_a_live_one_is_not(env):
    _write_old_log(env)
    staging = env.archives / ".staging"
    dead, live = staging / "run-dead", staging / "run-live"
    legacy = staging / "agents-2019-12-31.json.gz"   # the old flat layout
    for d in (dead, live):
        d.mkdir(parents=True)
        (d / OLD_ARCHIVE).write_bytes(b"partial")
    legacy.write_bytes(b"partial")
    two_days_ago = time.time() - 2 * 86400
    os.utime(dead, (two_days_ago, two_days_ago))
    os.utime(legacy, (two_days_ago, two_days_ago))

    await env.service().archive_old_logs(retention_days=1)

    assert sorted(p.name for p in staging.iterdir()) == ["run-live"]


@pytest.mark.asyncio
async def test_a_manual_run_is_refused_while_another_is_in_progress(env, monkeypatch):
    """It archived nothing, so it must not answer `status: success`."""
    from fastapi import HTTPException
    from models import ArchiveRequest
    from routers import logs

    monkeypatch.setattr(logs, "log_archive_service", env.service())
    env.redis.keys[getattr(env.las, "_LEASE_KEY", "?")] = "another-worker"
    with pytest.raises(HTTPException) as exc:
        await logs.trigger_archive(ArchiveRequest(retention_days=1), MagicMock(username="admin"))
    assert exc.value.status_code == 409

    env.redis.keys.clear()
    _write_old_log(env)
    answer = await logs.trigger_archive(
        ArchiveRequest(retention_days=1), MagicMock(username="admin"))
    assert answer["status"] == "success" and answer["files_processed"] == 1
