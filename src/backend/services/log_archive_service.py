"""
Log Archive Service for Trinity Vector Logs.

Handles automatic archival of old log files with compression.

A log file can be several GB, so every step that touches a file runs in a worker
thread, never on the event loop, and one worker runs the job at a time (#5234).
"""
import os
import gzip
import shutil
import hashlib
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .archive_storage import get_archive_storage
from redis_breaker_util import LeaseState, SingleFlightLock, get_breaker_redis
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)

# Configuration from environment
# #1039: 5-day community retention floor (was 90). Enterprise `retention`
# license unlocks longer windows; LOG_* env remains a self-host escape hatch.
LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", "5"))
LOG_ARCHIVE_ENABLED = os.getenv("LOG_ARCHIVE_ENABLED", "true").lower() == "true"
LOG_CLEANUP_HOUR = int(os.getenv("LOG_CLEANUP_HOUR", "3"))

LOG_DIR = Path("/data/logs")
# #2205 review finding: staging must not sit on the 100 MB `/tmp` tmpfs that both
# compose files mount (`- /tmp:noexec,nosuid,size=100m`). Measured on a real
# instance, platform JSON logs gzip about 42:1 — so the 2.0 GB file there stages to
# ~47 MB and fits, but the 4.6 GB file this issue was FILED against stages to
# ~110 MB and does not: `_compress_file` fails with ENOSPC, the error is swallowed
# (`logger.error` + `continue`), and the largest file — the whole reason the disk
# grew — is never archived. Fixing the directory ownership alone would not have
# pruned it.
#
# Staging inside the destination directory removes the ceiling AND makes the final
# `store_archive` a same-filesystem rename instead of a cross-device copy of the
# whole archive. `_staging_dir()` resolves it from the storage backend so the two
# cannot drift apart; the `/tmp` path stays as the fallback for a non-local backend.
_TMP_STAGING_FALLBACK = Path("/tmp/archives")


def _staging_dir() -> Path:
    """Where to gzip before handing the file to the storage backend.

    Beside the destination when the backend is local (same filesystem => rename),
    else the legacy tmp path. Never raises: a staging directory that cannot be
    created is reported by the caller, not at import.
    """
    try:
        from services.archive_storage import get_archive_storage, LocalArchiveStorage

        storage = get_archive_storage()
        if isinstance(storage, LocalArchiveStorage):
            return Path(storage.archive_path) / ".staging"
    except Exception:  # noqa: BLE001 — fall back rather than fail at import
        pass
    return _TMP_STAGING_FALLBACK


TEMP_ARCHIVE_DIR = _TMP_STAGING_FALLBACK

# #5234: the job is scheduled in every uvicorn worker, and one worker runs it.
# The lease is short and renewed while the run lasts, so a killed worker blocks
# the next run for two minutes, not for as long as the largest file takes.
# It fails open (no Redis: every worker runs), so it only saves duplicate work.
# What keeps two overlapping runs from damaging an archive is that each run
# stages in a directory of its own.
_LEASE_KEY = "log_archive:running"
_LEASE_TTL_SECONDS = 120
_LEASE_RENEW_SECONDS = 30
_RUN_DIR_PREFIX = "run-"
_STALE_STAGING_SECONDS = 24 * 3600
_CHUNK_BYTES = 1024 * 1024


def _sha256(stream) -> str:
    """Hash a binary stream in chunks: the file may not fit in memory."""
    sha256 = hashlib.sha256()
    for chunk in iter(lambda: stream.read(_CHUNK_BYTES), b''):
        sha256.update(chunk)
    return sha256.hexdigest()


def _sweep_stale_staging(staging: Path) -> None:
    """Remove what a killed run left in the staging directory. Never raises."""
    cutoff = time.time() - _STALE_STAGING_SECONDS
    try:
        for entry in staging.iterdir():
            if entry.stat().st_mtime >= cutoff:
                continue
            if entry.is_dir() and entry.name.startswith(_RUN_DIR_PREFIX):
                shutil.rmtree(entry, ignore_errors=True)
            elif entry.name.endswith(".json.gz"):  # staged before #5234
                entry.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("[LogArchive] stale staging sweep stopped: %s", exc)


def _open_run_dir() -> Path:
    """A staging directory for this run alone.

    Staging is resolved per run, not at import: the storage backend is built
    lazily, and staging beside the destination is what keeps a large archive off
    the 100 MB `/tmp` tmpfs (see `_staging_dir`).
    """
    staging = _staging_dir()
    try:
        staging.mkdir(parents=True, exist_ok=True)
        run_dir = tempfile.mkdtemp(prefix=_RUN_DIR_PREFIX, dir=staging)
    except OSError as exc:
        logger.error(
            "[LogArchive] staging dir %s unusable (%s) — falling back to %s",
            staging, exc, _TMP_STAGING_FALLBACK,
        )
        staging = _TMP_STAGING_FALLBACK
        staging.mkdir(parents=True, exist_ok=True)
        run_dir = tempfile.mkdtemp(prefix=_RUN_DIR_PREFIX, dir=staging)
    _sweep_stale_staging(staging)
    return Path(run_dir)


async def _renew_lease(lock: SingleFlightLock) -> None:
    """Keep the lease while the run lasts; cancelled when it ends.

    A lapsed lease is not taken again: a renewal still in its thread when the run
    ends would take it right after the release, and block the next run.
    """
    while True:
        await asyncio.sleep(_LEASE_RENEW_SECONDS)
        state = await asyncio.to_thread(lock.refresh_if_owned)
        if state is LeaseState.LOST:
            logger.warning(
                "[LogArchive] archival lease lost; this run goes on, and another "
                "worker may start one in its own staging directory")
            return


class LogArchiveService:
    """Service for archiving old Vector log files."""

    def __init__(self):
        self.scheduler = AsyncIOScheduler()
        self.storage = get_archive_storage()
        logger.info("Archive storage initialized")

    def start(self):
        """Start the archival scheduler."""
        if not LOG_ARCHIVE_ENABLED:
            logger.info("Log archival disabled (LOG_ARCHIVE_ENABLED=false)")
            return

        # Ensure temp archive directory exists for compression staging
        TEMP_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

        # #1478: retention archives then unlink()s the originals. If the logs
        # volume is mounted read-only on this container the archive succeeds but
        # every delete fails (Errno 30) and the volume grows unbounded. Surface
        # that once at startup instead of only as silent per-file errors at
        # cleanup_hour.
        try:
            if LOG_DIR.exists() and not os.access(LOG_DIR, os.W_OK):
                logger.warning(
                    "Log directory %s is NOT writable — retention will archive old "
                    "logs but cannot delete the originals, so disk usage grows "
                    "unbounded (Issue #1478). Mount the logs volume read-write on "
                    "the backend container (docker-compose: 'trinity-logs:/data/logs', "
                    "not ':ro').",
                    LOG_DIR,
                )
        except OSError:
            pass  # never block startup on a permission probe

        # Schedule nightly archival
        self.scheduler.add_job(
            self.archive_old_logs,
            CronTrigger(hour=LOG_CLEANUP_HOUR, minute=0),
            id="log_archival",
            name="Nightly Log Archival",
            replace_existing=True,
            misfire_grace_time=3600,  # 1 hour grace period
        )

        self.scheduler.start()
        logger.info(
            f"Log archival scheduler started: Daily at {LOG_CLEANUP_HOUR:02d}:00 UTC "
            f"(retention: {LOG_RETENTION_DAYS} days)"
        )

    def stop(self):
        """Stop the archival scheduler."""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("Log archival scheduler stopped")

    async def archive_old_logs(
        self, retention_days: Optional[int] = None, delete_after_archive: bool = True
    ) -> Dict[str, Any]:
        """
        Archive log files older than retention period.

        Args:
            retention_days: Override default retention days
            delete_after_archive: Delete originals after successful archive

        Returns:
            Dict with archive statistics. ``skipped`` is True, and every count
            zero, when another run is in progress (in any worker).
        """
        lock = SingleFlightLock(
            _LEASE_KEY, _LEASE_TTL_SECONDS,
            client=await asyncio.to_thread(get_breaker_redis),
        )
        if not await asyncio.to_thread(lock.acquire):
            logger.info("[LogArchive] skipped: another run is in progress")
            return {
                "skipped": True,
                "files_processed": 0,
                "bytes_before": 0,
                "bytes_after": 0,
                "bytes_saved": 0,
                "files_stored": 0,
                "errors": [],
            }
        renewal = asyncio.create_task(_renew_lease(lock))
        try:
            return await self._archive_expired(retention_days, delete_after_archive)
        finally:
            renewal.cancel()
            await asyncio.to_thread(lock.release_if_owned)

    async def _archive_expired(
        self, retention_days: Optional[int], delete_after_archive: bool
    ) -> Dict[str, Any]:
        """One archival run. The caller holds the lease."""
        if retention_days is None:
            retention_days = LOG_RETENTION_DAYS

        cutoff_date = datetime.utcnow() - timedelta(days=retention_days)

        if not LOG_DIR.exists():
            logger.warning(f"Log directory not found: {LOG_DIR}")
            return {"error": "Log directory not found"}

        # Review finding: re-arm the writability alarm per RUN, not once per process.
        # The constructor probes at import; under `restart: unless-stopped` a backend
        # can run for weeks, so an operator who acknowledged the alarm without fixing
        # ownership would never hear about it again while every nightly run failed.
        # The alarm id is bucketed per day, so this re-alarms at most daily while the
        # fault persists and goes quiet as soon as it is fixed (#2216's
        # `_staleness_check` is the sibling precedent).
        try:
            from services.archive_storage import probe_archive_writability

            await asyncio.to_thread(probe_archive_writability)
        except Exception:  # noqa: BLE001 — never let the probe break the run
            logger.debug("[LogArchive] writability probe skipped", exc_info=True)

        run_dir = await asyncio.to_thread(_open_run_dir)
        try:
            return await self._archive_files(
                run_dir, cutoff_date, retention_days, delete_after_archive)
        finally:
            await asyncio.to_thread(shutil.rmtree, run_dir, ignore_errors=True)

    def _expired_files(self, cutoff: date) -> List[Tuple[Path, int]]:
        """Log files dated before ``cutoff``, each with its size."""
        expired = []
        for log_file in LOG_DIR.glob("*.json"):
            # Extract date from filename: platform-2025-10-06.json or agents-2025-10-06.json
            file_date = self._extract_date_from_filename(log_file.name)
            if not file_date or file_date >= cutoff:
                continue
            try:
                expired.append((log_file, log_file.stat().st_size))
            except FileNotFoundError:
                continue  # an overlapping run has just archived it
        return expired

    async def _archive_files(
        self, run_dir: Path, cutoff_date: datetime, retention_days: int,
        delete_after_archive: bool,
    ) -> Dict[str, Any]:
        """Compress, verify, store and delete each expired file in turn."""
        files_processed = 0
        bytes_before = 0
        bytes_after = 0
        files_stored = 0
        errors = []

        expired = await asyncio.to_thread(self._expired_files, cutoff_date.date())
        for log_file, original_size in expired:
            try:
                # Compress the file to this run's staging directory
                archive_path = run_dir / f"{log_file.stem}.json.gz"

                logger.info(f"Archiving {log_file.name} ({original_size / 1024 / 1024:.1f} MB)")

                # Compress with integrity check
                if await self._compress_file(log_file, archive_path):
                    compressed_size = (await asyncio.to_thread(archive_path.stat)).st_size
                    bytes_before += original_size
                    bytes_after += compressed_size

                    # Store archive using storage backend
                    try:
                        metadata = {
                            "original_size": str(original_size),
                            "compressed_size": str(compressed_size),
                            "archived_at": utc_now_iso(),
                            "retention_days": str(retention_days),
                            "original_file": log_file.name,
                        }

                        await self.storage.store_archive(archive_path, metadata)
                        files_stored += 1

                    except Exception as e:
                        # The staged copy goes with the run's directory.
                        logger.error(f"Storage failed for {archive_path.name}: {e}")
                        errors.append(f"Storage failed: {archive_path.name}")
                        continue

                    # Delete original if requested. Already gone is fine: an
                    # overlapping run archived the same file (no Redis).
                    if delete_after_archive:
                        await asyncio.to_thread(log_file.unlink, missing_ok=True)
                        logger.info(f"Deleted original: {log_file.name}")

                    files_processed += 1
                else:
                    errors.append(f"Compression failed: {log_file.name}")

            except Exception as e:
                logger.error(f"Error archiving {log_file.name}: {e}")
                errors.append(f"Error: {log_file.name} - {str(e)}")

        # Log summary
        bytes_saved = bytes_before - bytes_after
        logger.info(
            f"Archival complete: {files_processed} files, "
            f"{bytes_saved / 1024 / 1024:.1f} MB saved "
            f"({files_stored} files stored)"
        )

        return {
            "files_processed": files_processed,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "bytes_saved": bytes_saved,
            "files_stored": files_stored,
            "errors": errors,
            "retention_days": retention_days,
            "cutoff_date": cutoff_date.isoformat(),
        }

    async def _compress_file(self, source: Path, dest: Path) -> bool:
        """
        Compress a file with gzip and verify integrity.

        Args:
            source: Source file path
            dest: Destination archive path

        Returns:
            True if compression and verification succeeded
        """
        return await asyncio.to_thread(self._compress_file_blocking, source, dest)

    def _compress_file_blocking(self, source: Path, dest: Path) -> bool:
        """`_compress_file`'s work; minutes of it for a multi-GB file."""
        try:
            # Calculate checksum of original
            original_checksum = self._calculate_checksum(source)

            # Compress using gzip level 9
            with open(source, 'rb') as f_in:
                with gzip.open(dest, 'wb', compresslevel=9) as f_out:
                    shutil.copyfileobj(f_in, f_out, length=_CHUNK_BYTES)

            # Verify by decompressing and checking checksum
            with gzip.open(dest, 'rb') as f:
                decompressed_checksum = _sha256(f)

            if original_checksum != decompressed_checksum:
                logger.error(f"Integrity check failed for {dest}")
                dest.unlink()  # Delete corrupt archive
                return False

            return True

        except Exception as e:
            logger.error(f"Compression failed for {source}: {e}")
            if dest.exists():
                dest.unlink()
            return False

    def _calculate_checksum(self, file_path: Path) -> str:
        """Calculate SHA256 checksum of a file."""
        with open(file_path, 'rb') as f:
            return _sha256(f)

    def _extract_date_from_filename(self, filename: str) -> Optional[datetime.date]:
        """
        Extract date from log filename.

        Expected format: platform-2025-10-06.json or agents-2025-10-06.json

        Args:
            filename: Log filename

        Returns:
            datetime.date object or None if parsing fails
        """
        try:
            # Remove extension and split by hyphen
            parts = filename.replace('.json', '').split('-')

            # Last 3 parts should be YYYY-MM-DD
            if len(parts) >= 4:
                year = int(parts[-3])
                month = int(parts[-2])
                day = int(parts[-1])
                return datetime(year, month, day).date()
        except (ValueError, IndexError):
            logger.debug(f"Could not extract date from filename: {filename}")

        return None

    def get_log_stats(self) -> Dict[str, Any]:
        """Get statistics about log files."""
        stats = {
            "log_files": [],
            "archive_files": [],
            "total_log_size": 0,
            "total_archive_size": 0,
            "oldest_log": None,
            "newest_log": None,
        }

        if LOG_DIR.exists():
            log_files = list(LOG_DIR.glob("*.json"))
            for log_file in log_files:
                file_size = log_file.stat().st_size
                file_date = self._extract_date_from_filename(log_file.name)

                stats["log_files"].append({
                    "name": log_file.name,
                    "size": file_size,
                    "date": file_date.isoformat() if file_date else None,
                })
                stats["total_log_size"] += file_size

                if file_date:
                    if not stats["oldest_log"] or file_date < datetime.fromisoformat(stats["oldest_log"]).date():
                        stats["oldest_log"] = file_date.isoformat()
                    if not stats["newest_log"] or file_date > datetime.fromisoformat(stats["newest_log"]).date():
                        stats["newest_log"] = file_date.isoformat()

        # Get archived files from storage backend
        try:
            archives = self.storage.list_archives()
            for archive in archives:
                stats["archive_files"].append({
                    "name": archive["name"],
                    "size": archive["size"],
                })
                stats["total_archive_size"] += archive["size"]
        except Exception as e:
            logger.error(f"Failed to list archives: {e}")

        return stats


# Global instance
log_archive_service = LogArchiveService()

