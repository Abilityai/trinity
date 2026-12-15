"""
Abstract storage interface for log archives.

Supports pluggable backends with local-only default for sovereign deployments.
"""
import asyncio
import os
import shutil
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional, Dict, List, Any
from datetime import datetime
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)


# #2205 alarm plumbing, mirroring db_backup_service (#2216). Since #3254 the
# alarm is a platform alert condition reported through
# `services.platform_alerts` as `log_archive_unwritable`, keyed by the archive
# path: one pending row per path, updated in place by each failing probe and
# ended by the platform when a probe succeeds. The sentinel host is
# uncreatable as an agent name (`sanitize_agent_name` strips a leading `_`)
# and is excluded from canary L-03's orphan scan; the id prefix is the kind's
# registered prefix and is reserved in
# `operator_queue_service._RESERVED_ID_PREFIXES`, so an agent cannot mint a
# row into it.
ALARM_AGENT_NAME = "_log-archive"
ALARM_ID_PREFIX = "log-archive-"
# #3254: the last probe that succeeded, the alarm's episode marker.
_LAST_WRITABLE_KEY = "log_archive_last_writable_at"


def _last_writable_at(db) -> Optional[str]:
    """The episode marker for a failing probe; None when unreadable (logged),
    which only an episode with no success on record shares."""
    try:
        return db.get_setting_value(_LAST_WRITABLE_KEY, None)
    except Exception:  # noqa: BLE001 — the probe must never raise
        logger.error("[ArchiveStorage] could not read the last writable probe", exc_info=True)
        return None


def probe_archive_writability() -> bool:
    """Re-check writability at the start of an archival run (review finding).

    The constructor's probe fires once per PROCESS. Under `restart:
    unless-stopped` a backend can run for weeks, so an operator who acknowledged
    the alarm without actually fixing ownership would never hear about it again
    while every nightly run kept failing — the #2216 sibling added
    `_staleness_check` for exactly this. Each failing run is a new reading of the
    one pending alarm, which keeps it alive while the fault persists; the first
    run whose probe succeeds ends it (#3254).
    """
    storage = get_archive_storage()
    if not isinstance(storage, LocalArchiveStorage):
        return True
    return storage._preflight_writable() is not False


class ArchiveStorage(ABC):
    """Abstract base class for archive storage backends."""

    @abstractmethod
    async def store_archive(
        self,
        source_path: Path,
        metadata: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """
        Store an archive file.

        Args:
            source_path: Path to the archive file to store
            metadata: Optional metadata to attach to the archive

        Returns:
            Dict with storage info (path, size, etc.)

        Raises:
            Exception if storage fails
        """
        pass

    @abstractmethod
    def list_archives(self, prefix: str = "") -> List[Dict[str, Any]]:
        """
        List stored archives.

        Args:
            prefix: Optional prefix to filter archives

        Returns:
            List of archive info dicts
        """
        pass

    @abstractmethod
    def delete_archive(self, archive_name: str):
        """
        Delete a stored archive.

        Args:
            archive_name: Name of the archive to delete
        """
        pass


class LocalArchiveStorage(ArchiveStorage):
    """
    Local filesystem storage for archives.

    Archives are moved to a specified local directory which can be:
    - A Docker volume for persistence
    - A mounted NAS/NFS share
    - A network-attached storage device
    """

    def __init__(self, archive_path: str = "/data/archives"):
        """
        Initialize local archive storage.

        Args:
            archive_path: Directory path for storing archives
        """
        self.archive_path = Path(archive_path)
        # Construction stays CHEAP and DB-free (CI finding). An earlier version
        # probed and alarmed right here, which meant: a touch+unlink on every
        # construction, and — on a host with no writable `/data`, i.e. exactly a CI
        # runner — the alarm path importing `database` at IMPORT time, since
        # `log_archive_service` is a module-level singleton. That produced three
        # cascading tracebacks per test process and put database initialisation on
        # the import path of anything that touches this module.
        #
        # So the constructor only records what it found; the operator alarm is
        # raised by `probe_archive_writability()` at the start of an archival RUN,
        # which is also where re-arming belongs.
        self.init_error: Optional[str] = None
        try:
            self.archive_path.mkdir(parents=True, exist_ok=True)
            logger.info(f"Local archive storage initialized: {self.archive_path}")
        except OSError as exc:
            self.init_error = f"{type(exc).__name__}: {exc}"
            logger.error(
                "[ArchiveStorage] cannot create %s: %s — log archival will fail "
                "and /data/logs will grow unbounded",
                self.archive_path, self.init_error,
            )

    def _preflight_writable(self):
        """Probe the archive directory: alarm while it is unwritable, and end
        the alarm as the platform once a probe succeeds (#3254).

        The alarm names the CAUSE (ownership) rather than the Nth failed write:
        by the time a write fails the run is already lost.

        Skipped when `LOG_ARCHIVE_ENABLED=false` (review finding): storage is
        constructed unconditionally while the flag is only read in
        `LogArchiveService.start()`, so an install that deliberately disables
        archival would get a `priority: high` alarm every boot asserting that
        "archival fails on every run and /data/logs grows without bound" — about a
        job that never runs. A false alarm that demands action is worse than none.

        The episode marker is the last probe that succeeded
        (``log_archive_last_writable_at`` in the settings, ``last_writable_at``
        in the context, a material key of the kind): after a person ends the
        row, re-reads of the same unwritable episode are snoozed, and one that
        follows a successful probe files at once.

        Never raises: a broken archive directory must not take the backend down —
        archival is a maintenance job, not a request path. It must simply stop being
        silent. (`observe` and `clear` never raise.)
        """
        if os.getenv("LOG_ARCHIVE_ENABLED", "true").lower() != "true":
            return True
        from database import db
        from services import platform_alerts

        path = str(self.archive_path)
        if self.init_error:
            # The directory could not even be created; nothing to probe.
            detail = self.init_error
        else:
            probe = self.archive_path / f".perm-probe-{os.getpid()}"
            try:
                probe.touch()
                probe.unlink()
            except OSError as exc:
                detail = f"{type(exc).__name__}: {exc}"
            else:
                # A write that landed: the fault the alarm names is fixed.
                try:
                    db.set_setting(_LAST_WRITABLE_KEY, utc_now_iso())
                except Exception:  # noqa: BLE001 — the probe must never raise
                    logger.error("[ArchiveStorage] could not record a writable probe",
                                 exc_info=True)
                platform_alerts.clear(ALARM_AGENT_NAME, "log_archive_unwritable", path)
                return True
            logger.error(
                "[ArchiveStorage] %s is NOT writable by this process (uid=%s) — log "
                "archival will fail and /data/logs will grow unbounded: %s",
                self.archive_path, getattr(os, "getuid", lambda: "?")(), detail,
            )
        outcome = platform_alerts.observe(
            ALARM_AGENT_NAME, "log_archive_unwritable", path,
            title="Log archival cannot write its archive directory",
            question=(
                f"{path} is not writable by the backend (UID 1000), so log archival "
                "fails on every run and /data/logs grows without bound. On the dev "
                "compose stack this is the `archives-init` one-shot (#2205); "
                "otherwise chown the directory to 1000:1000. Detail: " + detail
            ),
            context={"path": path, "detail": detail,
                     "last_writable_at": _last_writable_at(db)},
        )
        logger.warning("[ArchiveStorage] operator alarm %s for %s", outcome, path)
        return False

    async def store_archive(
        self,
        source_path: Path,
        metadata: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """
        Move archive to local storage directory.

        Args:
            source_path: Path to the archive file
            metadata: Optional metadata (stored as JSON sidecar file)

        Returns:
            Dict with storage location and size

        Raises:
            Exception if move fails
        """
        # #5234: off the event loop. Across filesystems the move is a copy of the
        # whole archive.
        return await asyncio.to_thread(self._store_blocking, source_path, metadata)

    def _store_blocking(
        self, source_path: Path, metadata: Optional[Dict[str, str]]
    ) -> Dict[str, Any]:
        if not source_path.exists():
            raise FileNotFoundError(f"Archive file not found: {source_path}")

        try:
            dest_path = self.archive_path / source_path.name
            file_size = source_path.stat().st_size

            # Move file to archive directory (atomic on same filesystem)
            shutil.move(str(source_path), str(dest_path))

            logger.info(
                f"Archived {source_path.name} to local storage "
                f"({file_size / 1024 / 1024:.1f} MB)"
            )

            # Store metadata as sidecar JSON if provided
            if metadata:
                metadata_path = dest_path.with_suffix(dest_path.suffix + '.meta')
                import json
                metadata_path.write_text(json.dumps(metadata, indent=2))

            return {
                "storage_type": "local",
                "path": str(dest_path),
                "size": file_size,
                "timestamp": utc_now_iso(),
            }

        except Exception as e:
            error_msg = f"Failed to store archive {source_path.name}: {e}"
            logger.error(error_msg)
            raise Exception(error_msg)

    def list_archives(self, prefix: str = "") -> List[Dict[str, Any]]:
        """
        List archives in local storage.

        Args:
            prefix: Filter archives by filename prefix

        Returns:
            List of archive info dicts
        """
        try:
            archives = []
            pattern = f"{prefix}*.json.gz" if prefix else "*.json.gz"

            for archive_path in self.archive_path.glob(pattern):
                stat = archive_path.stat()

                # Load metadata if available
                metadata_path = archive_path.with_suffix(archive_path.suffix + '.meta')
                metadata = {}
                if metadata_path.exists():
                    import json
                    try:
                        metadata = json.loads(metadata_path.read_text())
                    except Exception as e:
                        logger.debug(f"Could not load metadata for {archive_path.name}: {e}")

                archives.append({
                    "name": archive_path.name,
                    "path": str(archive_path),
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    "metadata": metadata,
                })

            return sorted(archives, key=lambda x: x["modified"], reverse=True)

        except Exception as e:
            logger.error(f"Failed to list archives: {e}")
            raise

    def delete_archive(self, archive_name: str):
        """
        Delete an archive from local storage.

        Args:
            archive_name: Name of the archive file to delete
        """
        try:
            archive_path = self.archive_path / archive_name

            if not archive_path.exists():
                logger.warning(f"Archive not found for deletion: {archive_name}")
                return

            # Delete metadata sidecar if exists
            metadata_path = archive_path.with_suffix(archive_path.suffix + '.meta')
            if metadata_path.exists():
                metadata_path.unlink()

            # Delete archive file
            archive_path.unlink()
            logger.info(f"Deleted archive: {archive_name}")

        except Exception as e:
            logger.error(f"Failed to delete archive {archive_name}: {e}")
            raise


def get_archive_storage() -> ArchiveStorage:
    """
    Factory function to get the configured archive storage backend.

    Currently only returns LocalArchiveStorage for sovereign deployment.
    Future backends can be added here based on configuration.

    Returns:
        Configured ArchiveStorage instance
    """
    # Get archive path from environment
    archive_path = os.getenv("LOG_ARCHIVE_PATH", "/data/archives")

    logger.info("Using local archive storage (sovereign mode)")
    return LocalArchiveStorage(archive_path=archive_path)

