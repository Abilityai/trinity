"""Template-declared read-only paths (#4983).

A template lists paths under the agent home that the agent must not change::

    read_only_paths:
      - policy.yaml
      - bin/
      - .claude/settings.json

On create and on every recreate the platform mounts each declared path that
exists in the agent's workspace volume READ-ONLY at the same place, as a
volume-subpath mount of that same volume (`VolumeOptions.Subpath`, Docker
Engine API 1.45+). Inside the container the path is then read-only for every
process: the Edit/Write deny rules and the read-only-mode guard cover the file
tools only, while a mount also covers `Bash` and root (agents run with
cap_drop ALL, so nothing inside can remount it). The content stays where the
agent expects it; updating it is a platform action (a template redeploy writes
the volume from outside the agent container).

- The declaration is validated at creation (`parse`, a 400 before any side
  effect) and recorded on the container (`LABEL`), so every recreate
  re-applies it.
- A declared path that does not exist in the volume is skipped and logged: a
  subpath mount of a missing path fails the container start. A path reached
  through a symlink is skipped too (logged as refused). The existence probe
  runs in a throwaway container with the volume mounted read-only, no network
  and no capabilities.
- A failed probe raises `ReadOnlyPathsError`: the agent is not started without
  the protection it declared.
"""
from __future__ import annotations

import json
import logging
import posixpath
from typing import Iterable, List, Mapping, Optional

from docker.types import Mount

from services.docker_utils import containers_run

logger = logging.getLogger(__name__)

LABEL = "trinity.read-only-paths"
MIN_API_VERSION = "1.45"   # VolumeOptions.Subpath (Docker Engine 26); docker_utils.SUBPATH_API_VERSION
MAX_ENTRIES = 32
MAX_LEN = 255
HOME = "/home/developer"
PROBE_IMAGE = "alpine:3.20"   # the helper image deploy-local already pins (#950)
PROBE_MOUNT = "/w"

# Paths the platform itself writes into the workspace. Mounting them read-only
# would break credential injection, git sync or the platform's own state.
RESERVED_TOP_LEVEL = frozenset({
    ".trinity", ".env", ".mcp.json", ".git", ".credentials.enc", ".claude.json",
})
_GLOB_CHARS = set("*?[]")

# Constant script; the paths ride as positional arguments ("$@"), never in the
# shell text. "ok" only when the path exists and resolves to itself (no symlink
# in any component).
_PROBE_SCRIPT = (
    'for p in "$@"; do '
    'f="' + PROBE_MOUNT + '/$p"; '
    'if [ ! -e "$f" ] && [ ! -L "$f" ]; then echo "missing $p"; continue; fi; '
    'r=$(readlink -f "$f"); '
    'if [ "$r" = "$f" ]; then echo "ok $p"; else echo "symlink $p"; fi; '
    'done'
)


class ReadOnlyPathsError(RuntimeError):
    """The declared read-only paths could not be applied; the container must
    not start without them."""


def _check_entry(raw) -> str:
    if not isinstance(raw, str):
        raise ValueError("read_only_paths entries must be strings, got %r" % (raw,))
    entry = raw.strip()
    if entry.endswith("/"):
        entry = entry.rstrip("/")
    if not entry or len(entry) > MAX_LEN:
        raise ValueError("read_only_paths entry %r is empty or longer than %d characters" % (raw, MAX_LEN))
    if entry.startswith("/") or "\\" in entry or "\x00" in entry:
        raise ValueError("read_only_paths entry %r must be a relative POSIX path under the agent home" % raw)
    if _GLOB_CHARS & set(entry):
        raise ValueError("read_only_paths entry %r must not contain glob characters" % raw)
    parts = entry.split("/")
    if any(p in ("", ".", "..") for p in parts) or posixpath.normpath(entry) != entry:
        raise ValueError("read_only_paths entry %r must be a normalised path (no '.', '..' or '//')" % raw)
    if parts[0] in RESERVED_TOP_LEVEL:
        raise ValueError("read_only_paths entry %r is a platform-managed path" % raw)
    return entry


def parse(raw) -> List[str]:
    """Validate a template's `read_only_paths` and return the normalised,
    de-duplicated list. None or [] is [] (no behaviour change). Raises
    ValueError naming the first bad entry."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("read_only_paths must be a list of paths")
    if len(raw) > MAX_ENTRIES:
        raise ValueError("read_only_paths has %d entries; at most %d" % (len(raw), MAX_ENTRIES))
    out: List[str] = []
    for item in raw:
        entry = _check_entry(item)
        if entry not in out:
            out.append(entry)
    return out


def label_value(paths: Iterable[str]) -> str:
    return json.dumps(list(paths), separators=(",", ":"))


def from_labels(labels: Optional[Mapping[str, str]]) -> List[str]:
    """The declaration recorded on a container. A corrupt label is logged and
    read as none rather than blocking the recreate (labels are platform-written,
    the agent cannot change them)."""
    value = (labels or {}).get(LABEL)
    if not value:
        return []
    try:
        return parse(json.loads(value))
    except (ValueError, TypeError) as e:
        logger.error("[#4983] ignoring unreadable %s label %r: %s", LABEL, value[:200], e)
        return []


def workspace_volume(volumes: Mapping[str, Mapping[str, str]]) -> Optional[str]:
    """The volume mounted read-write at the agent home, or None (an ephemeral,
    volume-less agent)."""
    for source, spec in (volumes or {}).items():
        if spec.get("bind") == HOME and spec.get("mode", "rw") == "rw":
            return source
    return None


def build_mounts(volume: str, paths: Iterable[str]) -> List[Mount]:
    mounts = []
    for p in paths:
        m = Mount(target=posixpath.join(HOME, p), source=volume, type="volume",
                  read_only=True, no_copy=True)
        m["VolumeOptions"]["Subpath"] = p
        mounts.append(m)
    return mounts


async def existing_paths(volume: str, paths: List[str]) -> List[str]:
    """The declared paths that exist in `volume` and are not reached through a
    symlink. Raises ReadOnlyPathsError when the probe itself fails."""
    try:
        out = await containers_run(
            PROBE_IMAGE,
            command=["sh", "-c", _PROBE_SCRIPT, "sh", *paths],
            volumes={volume: {"bind": PROBE_MOUNT, "mode": "ro"}},
            network_mode="none",
            cap_drop=["ALL"],
            remove=True,
        )
    except Exception as e:  # noqa: BLE001
        raise ReadOnlyPathsError("could not check the read-only paths in %s: %s" % (volume, e)) from e
    text = out.decode("utf-8", "replace") if isinstance(out, (bytes, bytearray)) else str(out or "")
    status = {}
    for line in text.splitlines():
        verdict, _, path = line.partition(" ")
        status[path] = verdict
    keep = []
    for p in paths:
        verdict = status.get(p, "missing")
        if verdict == "ok":
            keep.append(p)
        elif verdict == "symlink":
            logger.warning("[#4983] read-only path %r in %s is reached through a symlink; refused, not mounted",
                           p, volume)
        else:
            logger.warning("[#4983] read-only path %r does not exist in %s; not mounted", p, volume)
    return keep


async def resolve_mounts(volumes: Mapping[str, Mapping[str, str]], paths: List[str]) -> List[Mount]:
    """Read-only subpath mounts for the declared `paths` that exist in the
    agent's workspace volume. [] without a declaration or a workspace volume
    (and then Docker is never touched)."""
    if not paths:
        return []
    volume = workspace_volume(volumes)
    if not volume:
        return []
    return build_mounts(volume, await existing_paths(volume, paths))


def subpath_targets(attrs: Optional[Mapping]) -> set:
    """The mount targets on an existing container that are read-only subpath
    mounts added here. A recreate carries mounts forward from the old
    container's `Mounts`, where a subpath mount looks like a second mount of
    the workspace volume; carrying it forward would re-key the volume map onto
    the protected path and drop the home mount. Read from `HostConfig.Mounts`
    (`VolumeOptions.Subpath`) and, for safety, from the declaration label."""
    attrs = attrs or {}
    out = set()
    for m in (attrs.get("HostConfig") or {}).get("Mounts") or []:
        if ((m or {}).get("VolumeOptions") or {}).get("Subpath") and m.get("Target"):
            out.add(m["Target"])
    labels = (attrs.get("Config") or {}).get("Labels")
    out.update(posixpath.join(HOME, p) for p in from_labels(labels))
    return out
