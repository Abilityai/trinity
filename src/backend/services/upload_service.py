"""
Shared file upload processing for web chat and channel adapters.

Extracted from adapters/message_router.py so that both the channel adapter path
(Telegram/Slack/WhatsApp) and the web chat path (/task, /api/public/chat) can
share the same validation, MIME-checking, and container-write logic.
"""

import base64
import io
import logging
import os
import re
import tarfile
import unicodedata
from typing import List, Optional, Tuple

from config import ALLOW_PDF_UPLOADS
from services import file_path_policy
from services.docker_utils import container_put_archive, container_exec_run
from services.platform_audit_service import platform_audit_service, AuditEventType
from utils.zip_signature import is_zip_container

logger = logging.getLogger(__name__)

# Try to import python-magic for MIME validation; graceful fallback if unavailable
try:
    import magic
    _MAGIC_AVAILABLE = True
except ImportError:
    _MAGIC_AVAILABLE = False
    logger.warning("[UPLOAD] python-magic not installed; MIME validation will trust declared MIME")

# ---------------------------------------------------------------------------
# Limits — channel adapter uses the larger set; web uses WEB_* constants
# ---------------------------------------------------------------------------

CHANNEL_MAX_FILE_SIZE = 10 * 1024 * 1024        # 10 MB per non-image file
CHANNEL_MAX_IMAGE_SIZE = 5 * 1024 * 1024         # 5 MB per image
CHANNEL_MAX_TOTAL_IMAGE_SIZE = 10 * 1024 * 1024  # 10 MB total images
CHANNEL_MAX_FILES = 10

WEB_MAX_FILE_SIZE = 5 * 1024 * 1024              # 5 MB per non-image file
WEB_MAX_IMAGE_SIZE = 5 * 1024 * 1024             # 5 MB per image
WEB_MAX_TOTAL_IMAGE_SIZE = 10 * 1024 * 1024      # 10 MB total images
WEB_MAX_FILES = 3

UNSUPPORTED_MIMES = {
    "application/x-tar",
    "application/gzip", "application/x-rar-compressed",
    "video/", "audio/",
}

UPLOAD_BASE = "/home/developer/uploads"

# Filename sanitization constants (same rules as the original message_router)
_FILENAME_MAX_LENGTH = 200
_FILENAME_SAFE_CHARS_RE = re.compile(r'[^\w.\-()]')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fit(name: str) -> str:
    """`name` cut to _FILENAME_MAX_LENGTH, keeping a short extension."""
    if len(name) <= _FILENAME_MAX_LENGTH:
        return name
    stem, dot, ext = name.rpartition('.')
    if dot and len(ext) <= 16:
        keep = _FILENAME_MAX_LENGTH - len(ext) - 1
        return f"{stem[:keep]}.{ext}"
    return name[:_FILENAME_MAX_LENGTH]


def _unique(name: str, taken) -> str:
    """`name`, or `name` with `-1`, `-2`, … before its extension, not in `taken`."""
    if name not in taken:
        return name
    stem, dot, ext = name.rpartition('.')
    if not dot:
        stem, ext = name, ""
    suffix_n = 1
    while True:
        suffix = f"-{suffix_n}"
        candidate_stem = stem
        max_stem = _FILENAME_MAX_LENGTH - len(suffix) - (len(ext) + 1 if ext else 0)
        if len(candidate_stem) > max_stem:
            candidate_stem = candidate_stem[:max_stem]
        candidate = f"{candidate_stem}{suffix}.{ext}" if ext else f"{candidate_stem}{suffix}"
        if candidate not in taken:
            return candidate
        suffix_n += 1


def upload_name(dest_dir: str, name: str, taken=frozenset()) -> Optional[str]:
    """The name an upload is saved under in `dest_dir`, or None.

    Every upload writer (chat, sessions, public links, channels, Workspace
    documents) asks this, so one rule names every upload: the path policy, at
    the share tier, for whoever uploads. `name` is tried first; if the policy
    does not allow it there, `<stem>-upload.<ext>` (`<name>.upload` for a name
    a build or test tool loads, `file_path_policy.is_code_loader`). Each is made unique against
    `taken` before the policy is asked, so the name returned is exactly the
    name that was checked. None when neither is allowed, or when `name` is not
    one plain file name.
    """
    if not name or "/" in name or name in (".", ".."):
        return None
    stem, dot, ext = name.rpartition(".")
    adjusted = f"{stem}-upload.{ext}" if dot and stem else f"{name}-upload"
    if file_path_policy.is_code_loader(name):
        # A build or test tool loads this name from any folder it walks
        # (abilityai/trinity-enterprise#1967): `<name>.upload` keeps the
        # content and a name no tool loads; `test_x-upload.py` would not.
        adjusted = f"{name}.upload"
    for base in (name, adjusted):
        candidate = _unique(_fit(base), taken)
        if file_path_policy.decide(
            file_path_policy.SHARE, file_path_policy.WRITE, f"{dest_dir}/{candidate}"
        ).allowed:
            return candidate
    return None


def sanitize_filename(
    name: str, file_id: str, used_names: set, dest_dir: str = UPLOAD_BASE
) -> Optional[str]:
    """
    Sanitize a user-supplied filename for safe placement in the agent workspace.

    Steps: NFKC normalize → basename → strip unsafe chars → truncate, dedup and
    path policy for `dest_dir` (`upload_name`). None when no name is allowed.
    Rejects hidden filenames (.env, .gitignore, …) to preserve security posture.
    """
    normalized = unicodedata.normalize("NFKC", name or "")
    base = os.path.basename(normalized)
    safe = _FILENAME_SAFE_CHARS_RE.sub('_', base)

    stripped = safe.strip('._')
    if not stripped or safe.startswith('.'):
        safe = _FILENAME_SAFE_CHARS_RE.sub('_', f"file_{file_id}")

    return upload_name(dest_dir, safe, used_names)


def format_file_size(size_bytes: int) -> str:
    """Format bytes as human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.0f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"


# ---------------------------------------------------------------------------
# Core upload processor
# ---------------------------------------------------------------------------

async def process_file_uploads(
    raw_files: List[dict],
    agent_name: str,
    container,
    session_id: str,
    uploader: str,
    source: str = "web",
    sender_id: str = "",
    channel_id: str = "",
    max_files: int = CHANNEL_MAX_FILES,
    max_file_size: int = CHANNEL_MAX_FILE_SIZE,
    max_image_size: int = CHANNEL_MAX_IMAGE_SIZE,
    max_total_image_size: int = CHANNEL_MAX_TOTAL_IMAGE_SIZE,
) -> Tuple[List[str], Optional[str], bool, List[dict]]:
    """
    Validate and store uploaded files for an agent.

    Each entry in raw_files must have:
      - name: str
      - mimetype: str (declared; magic-byte validated if python-magic available)
      - size: int (declared; actual size validated from data)
      - data: Optional[bytes] — None means download failed (channel adapter path)
      - id: str (used for fallback filename generation)

    Returns (descriptions, upload_dir, all_writes_failed, image_data):
      - descriptions: list of context strings injected into the prompt
      - upload_dir: container path to clean up after execution, or None
      - all_writes_failed: True iff at least one write was attempted but all failed
      - image_data: list of {"media_type": str, "data": base64_str} for vision blocks
    """
    safe_session_id = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)
    upload_dir = f"{UPLOAD_BASE}/{safe_session_id}"
    descriptions: List[str] = []
    image_data: List[dict] = []
    dir_created = False
    total_image_bytes = 0
    used_names: set = set()
    write_attempted = 0
    write_succeeded = 0

    for f in raw_files[:max_files]:
        name = f.get("name", "")
        mimetype = f.get("mimetype", "application/octet-stream")
        data: Optional[bytes] = f.get("data")
        file_id = f.get("id", f"file_{len(used_names)}")

        safe_name = sanitize_filename(name, file_id, used_names, dest_dir=upload_dir)
        if safe_name is None:
            descriptions.append("[File upload failed]: a file could not be saved under its name")
            continue
        used_names.add(safe_name)

        # Handle download failures (channel adapter path)
        if data is None:
            descriptions.append(f"{safe_name} — download failed")
            continue

        is_image = mimetype.startswith("image/")
        has_pdf_header = bool(re.match(rb"%PDF-[0-9]\.[0-9](?:\r\n?|\n)", data))
        # PDF readers can tolerate a preamble. The disabled policy checks a
        # bounded prefix even when libmagic is missing or cannot identify it.
        if not ALLOW_PDF_UPLOADS and (
            mimetype == "application/pdf"
            or re.search(rb"%PDF-[0-9]\.[0-9](?:\r\n?|\n)", data[:1024])
        ):
            descriptions.append(f"{safe_name} — PDF uploads are disabled by the operator")
            continue

        # Reject unsupported binary formats
        if any(
            mimetype.startswith(m) if m.endswith("/") else mimetype == m
            for m in UNSUPPORTED_MIMES
        ):
            descriptions.append(
                f"{safe_name} — unsupported format ({mimetype}). "
                f"Text, CSV, JSON, {'PDF, ' if ALLOW_PDF_UPLOADS else ''}ZIP, and image files are supported."
            )
            continue

        # Actual size validation (TOCTOU defense — declared size is advisory only)
        actual_size = len(data)
        size_limit = max_image_size if is_image else max_file_size
        if actual_size > size_limit:
            logger.warning(f"[UPLOAD] Rejecting {safe_name}: {actual_size} bytes > {size_limit}")
            descriptions.append(
                f"{safe_name} — rejected (exceeds {format_file_size(size_limit)} limit)"
            )
            continue

        # Magic-byte MIME validation
        actual_mime = mimetype
        detected_mime = None
        if mimetype == "application/zip" and is_zip_container(data):
            # libmagic 5.46 (Debian trixie) detects ZIPs as application/octet-stream
            # from a buffer, so trust the container signature for a declared ZIP (#3046).
            pass
        elif _MAGIC_AVAILABLE:
            try:
                detected_mime = magic.from_buffer(data, mime=True)
                declared_is_image = mimetype.startswith("image/")
                detected_is_image = detected_mime.startswith("image/")

                if detected_mime != mimetype:
                    if mimetype == "application/octet-stream" and detected_mime == "application/pdf":
                        # Channels may deliver PDF documents with a generic MIME.
                        # Do not extend this exception to other detected formats.
                        actual_mime = detected_mime
                    elif declared_is_image and detected_is_image:
                        # JPEG vs PNG mislabel — both images, accept with detected MIME
                        logger.debug(
                            f"[UPLOAD] Image MIME mismatch {safe_name}: "
                            f"declared={mimetype}, detected={detected_mime} (allowing)"
                        )
                        actual_mime = detected_mime
                        is_image = True
                    elif mimetype.startswith("text/") and detected_mime.startswith("text/"):
                        # text/plain vs text/csv — both text, accept
                        actual_mime = detected_mime
                    else:
                        logger.warning(
                            f"[UPLOAD] MIME mismatch for {safe_name}: "
                            f"declared={mimetype}, detected={detected_mime}"
                        )
                        descriptions.append(f"{safe_name} — rejected (file type mismatch)")
                        continue
            except Exception as e:
                logger.warning(f"[UPLOAD] MIME detection failed for {safe_name}: {e}")

        if detected_mime is None and mimetype in {"application/pdf", "application/octet-stream"}:
            # Without libmagic, require the standard PDF header before trusting
            # a PDF declaration or upgrading a generic MIME. This identifies the
            # container only; parsing/extraction remains the receiving agent's job.
            if has_pdf_header:
                actual_mime = "application/pdf"
            elif mimetype == "application/pdf":
                descriptions.append(f"{safe_name} — rejected (file type mismatch)")
                continue

        if actual_mime == "application/pdf" and not ALLOW_PDF_UPLOADS:
            descriptions.append(f"{safe_name} — PDF uploads are disabled by the operator")
            continue

        size_str = format_file_size(actual_size)

        if is_image:
            if total_image_bytes + actual_size > max_total_image_size:
                descriptions.append(
                    f"{safe_name} ({size_str}) — skipped (total image size limit reached)"
                )
                continue

            write_attempted += 1
            total_image_bytes += actual_size
            b64 = base64.b64encode(data).decode()
            image_data.append({"media_type": actual_mime, "data": b64})
            descriptions.append(
                f"[File uploaded by {uploader}]: {safe_name} ({size_str}) — image provided for visual analysis"
            )
            write_succeeded += 1
            logger.info(f"[UPLOAD] Queued {safe_name} ({size_str}) as vision block for {agent_name}")

            await platform_audit_service.log(
                event_type=AuditEventType.EXECUTION,
                event_action="file_upload",
                source=source,
                target_type="agent",
                target_id=agent_name,
                details={
                    "filename": safe_name,
                    "size_bytes": actual_size,
                    "mime_type": actual_mime,
                    "storage": "stream_json_vision",
                    "sender_id": sender_id,
                    "channel_id": channel_id,
                    "uploader": uploader,
                },
            )

        else:
            # Non-image: write to per-session upload directory in the container
            if not dir_created:
                write_attempted += 1
                try:
                    await container_exec_run(
                        container, f"mkdir -p {upload_dir}", user="developer"
                    )
                    dir_created = True
                except Exception as e:
                    logger.error(
                        f"[UPLOAD] Failed to create {upload_dir} in {agent_name}: {e}"
                    )
                    descriptions.append(
                        f"[File upload failed]: {safe_name} — could not create workspace upload directory"
                    )
                    continue
            else:
                write_attempted += 1

            try:
                tar_buf = io.BytesIO()
                with tarfile.open(fileobj=tar_buf, mode="w") as tar:
                    info = tarfile.TarInfo(name=safe_name)
                    info.size = actual_size
                    info.uid = 1000  # developer user
                    info.gid = 1000
                    info.mode = 0o644
                    tar.addfile(info, io.BytesIO(data))
                tar_buf.seek(0)

                success = await container_put_archive(container, upload_dir, tar_buf.read())
                if not success:
                    logger.error(f"[UPLOAD] Failed to copy {safe_name} into {agent_name}")
                    descriptions.append(
                        f"[File upload failed]: {safe_name} — could not save to agent workspace"
                    )
                    continue

                dest_path = f"{upload_dir}/{safe_name}"
                descriptions.append(
                    f"[File uploaded by {uploader}]: {safe_name} ({size_str}) saved to {dest_path}"
                )
                write_succeeded += 1
                logger.info(f"[UPLOAD] Copied {safe_name} ({size_str}) to {agent_name}:{dest_path}")

                await platform_audit_service.log(
                    event_type=AuditEventType.EXECUTION,
                    event_action="file_upload",
                    source=source,
                    target_type="agent",
                    target_id=agent_name,
                    details={
                        "filename": safe_name,
                        "size_bytes": actual_size,
                        "mime_type": actual_mime,
                        "storage": "container_file",
                        "dest_path": dest_path,
                        "sender_id": sender_id,
                        "channel_id": channel_id,
                        "uploader": uploader,
                    },
                )

            except Exception as e:
                logger.error(f"[UPLOAD] Error copying {safe_name} to {agent_name}: {e}")
                descriptions.append(
                    f"[File upload failed]: {safe_name} — workspace write error"
                )

    if len(raw_files) > max_files:
        descriptions.append(
            f"({len(raw_files) - max_files} more file(s) skipped — max {max_files} per message)"
        )

    all_writes_failed = write_attempted > 0 and write_succeeded == 0
    return descriptions, upload_dir if dir_created else None, all_writes_failed, image_data


def decode_web_file(f: dict) -> Optional[bytes]:
    """
    Decode a WebFileUpload's base64 data to bytes.

    Handles both raw base64 and data: URI format (data:mime;base64,PAYLOAD)
    emitted by browser FileReader.readAsDataURL().

    Returns None on decode failure.
    """
    raw = f.get("data_base64", "")
    if not raw:
        return None
    try:
        # Strip data: URI prefix if present
        if raw.startswith("data:"):
            comma = raw.index(",")
            raw = raw[comma + 1:]
        return base64.b64decode(raw)
    except Exception as e:
        logger.warning(f"[UPLOAD] base64 decode failed for {f.get('name', '?')}: {e}")
        return None
