"""Re-install declared Claude Code plugins at container startup (#1704).

Trinity persists an agent's plugin selection as a committed, secret-free
`~/.trinity/plugins.yaml` manifest (written at creation by the backend from a
`template.yaml plugins:` block). A plain container recreate is already
volume-safe, but a **git-based reconstitution** onto a fresh/empty volume or a
new host drops the gitignored `~/.claude.json` + `~/.claude/plugins/` cache —
so the installed plugins are gone. This module is the self-healing half: on
start it reads the manifest and re-installs anything declared-but-missing, so
the declaration is the durability mechanism (the agent-local half of the
incubating global plugin-management model, trinity-enterprise#192).

Runs as `python3 -m agent_server.plugins_reinstall` from `startup.sh`, AFTER
credential injection (a private marketplace needs a git credential at install
time; it is resolved from the agent's `GITHUB_PAT` env here, NEVER from the
manifest). Mirrors `mcp_template.py`.

## Platform defaults (ent#411)

Beyond the declared manifest, this module ensures the **platform's own plugin**
(`trinity@abilityai`) on every boot, because the agent that most needs it — a
bare GitHub repo with no `template.yaml` — declares nothing by definition. The
base image pre-installs it, so the common case still runs zero subprocesses; this
is the self-healing path for an existing volume that predates the image, an
air-gapped build, or a failed install. It is **additive, never subtractive**: a
`plugins:` block that omits it does not uninstall it. Operators opt out with
`TRINITY_PLATFORM_PLUGINS=0`.

## Contracts

* **Zero subprocesses when satisfied.** Current state is read via
  `claude plugin marketplace list --json` and `claude plugin list --json`; a
  marketplace/plugin already present is skipped, so a volume-persisting restart
  runs no installs at all.
* **Untrusted manifest.** `~/.trinity/plugins.yaml` is on the agent-writable
  volume, so it is parsed with the ent#314 hardened loader (size cap +
  `AliasPolicy.REJECT`) and every marketplace/plugin name AND the marketplace
  `source` are re-charset-validated here (a second defense layer). Names/sources
  are passed as subprocess **arg lists** — never a shell string — and a
  `source`/ref beginning with `-` (argument injection) is refused.
* **Never hangs, never fatal.** A no-TTY prompt hangs, so every subprocess has a
  hard `timeout` and `stdin=DEVNULL`; `install` passes `--yes` only when the
  CLI advertises it (feature-detected via `--help` — the flag does not exist in
  every CLI version, #2305). Any failure
  is logged as `withheld:<reason>` (the #1929 "withhold with a reason, don't
  blank" contract) and startup continues.

## Trust model (supply chain)

`plugin@marketplace` pins identity, not a commit — a re-install re-fetches the
marketplace's *current* content (contrast ent#237 tag-pinning for skills). This
matches the incubating #192 `auto_update: on` behaviour; a pinned mode is a
documented follow-up (see the #1704 deferred-work note).

## OpenCode (abilityai/trinity-enterprise#1389)

The reconcile also runs on an OpenCode agent: the universal image ships the
`claude` CLI for every runtime, so the same installer is used. OpenCode does
not read `~/.claude/plugins/`, so after the reconcile each installed plugin's
skills are copied to `~/.agents/skills/.trinity-plugins/<plugin>/<skill>/`,
a folder OpenCode's own `skill` tool scans, named `<plugin>:<skill>`, with the
front matter rewritten as plain YAML and `${CLAUDE_PLUGIN_ROOT}` /
`${CLAUDE_SKILL_DIR}` filled in (`${CLAUDE_PLUGIN_DATA}` and `$ARGUMENTS` are
left as written). The copy is built outside the scanned folder and swapped in
whole under an exclusive lock on `~/.agents` (waited for at most
`_LOCK_WAIT_SECONDS` in all per run; past that the previous copies are kept
and the render is recorded as withheld), carries a `.gitignore` so auto-sync
never commits it, and is rebuilt at every start that runs this hook, so a
plugin that goes away takes its skills with it (`startup.sh` skips the hook
when platform plugins are off and nothing is declared; the copies then stay
as they were). The platform plugin is copied first, so the shared bounds
below always leave it room. What OpenCode cannot use (commands, subagents,
hooks, MCP and LSP servers, output styles, a skill only a person may run by
name, and running a plugin skill by typing its name) is recorded as withheld
under `opencode` in the state file. Plugin content is author-controlled: files
are read only through paths inside `~/.claude/plugins/` and never through a
symbolic link (a hard link is an ordinary file here, so its content is
copied), each folder the copy creates is checked to sit inside the copy, and
every read, the number of entries created and the length of the listed
descriptions are bounded. On every other runtime the hook only removes copies
an earlier OpenCode start left, without waiting for the lock and without
touching anything when there are none. Codex and Gemini agents still skip.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess  # noqa: S404 — arg-list only, never shell=True
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

try:  # package import (normal) …
    from .safe_yaml import AliasPolicy, HardenedYamlError, load_hardened_yaml
except ImportError:  # pragma: no cover — … or standalone, for a script run
    from safe_yaml import AliasPolicy, HardenedYamlError, load_hardened_yaml  # type: ignore

try:  # same dual-import idiom for the runtime predicate
    from .runtime_names import OPENCODE_RUNTIMES, is_claude_runtime, normalize_runtime
except ImportError:  # pragma: no cover — … or standalone, for a script run
    from runtime_names import (  # type: ignore
        OPENCODE_RUNTIMES,
        is_claude_runtime,
        normalize_runtime,
    )

AGENT_HOME = Path("/home/developer")
MANIFEST_FILE = AGENT_HOME / ".trinity" / "plugins.yaml"
# Fallback for a source-mode / tokenless agent (Cornelius) whose committed
# `.trinity/plugins.yaml` never materialized: a git-reconstituted clone still
# carries `template.yaml`, whose `plugins:` block is the SAME nested shape.
TEMPLATE_FILE = AGENT_HOME / "template.yaml"

# The manifest is agent-writable; cap the read.
_MAX_BYTES = 256 * 1024

# --- Platform-provided defaults (ent#411) ---------------------------------
#
# The Trinity plugin is what lets a deployed agent make ITSELF Trinity-compatible
# (`/trinity:onboard` in place). Reading the plugin set only from the manifest is
# chicken-and-egg for the agent that needs it most: a bare GitHub repo has no
# `template.yaml`, so it declares nothing, so nothing is installed, so the plugin
# that would write `template.yaml` is absent. The escape used to be a prose
# instruction to the agent — the exact prose-dispatch the playbook-call rule
# exists to remove.
#
# So this set is ensured on every boot regardless of what is declared. The base
# image pre-installs it (see `docker/base-image/Dockerfile`), which makes the
# common case zero subprocesses: `_read_installed()` already sees it.
#
# ADDITIVE, NEVER SUBTRACTIVE: a `template.yaml plugins:` block that omits
# `trinity@abilityai` does NOT uninstall it. Nothing here ever removes a plugin —
# reconcile means "install what is missing", not "make the set match".
PLATFORM_MARKETPLACES: Dict[str, str] = {"abilityai": "abilityai/abilities"}
PLATFORM_PLUGINS: Tuple[str, ...] = ("trinity@abilityai",)

# Operator opt-out, for an air-gapped instance or an operator who does not want
# the platform reaching a marketplace at all. Any of these values disables the
# defaults; the declared manifest is still honoured.
_OPT_OUT_VALUES = {"0", "off", "false", "no"}
PLATFORM_PLUGINS_ENV = "TRINITY_PLATFORM_PLUGINS"

# Where the last reconcile is recorded, so an operator can tell a bootstrap
# FAILURE from a plugin that was never wanted (ent#411). Read by the #668
# compatibility collector; agent-writable, so every consumer treats it as
# agent-supplied.
STATE_FILE = AGENT_HOME / ".trinity" / "plugins-state.json"

# Hard per-subprocess timeout. A no-TTY prompt hangs, so this is a correctness
# bound, not a nicety. `list` reads are quick; `add`/`install` fetch over the
# network, so they get a longer budget.
_READ_TIMEOUT = 30
_INSTALL_TIMEOUT = 180

# Re-validation (defense in depth) — the SAME shell-safe, traversal-free charset
# the backend normalizer (`services.template_plugins`) enforces. Also refuses a
# leading '-' so a value can never be parsed by the CLI as a flag.
_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
_SOURCE_RE = re.compile(r"(?:https://)?[A-Za-z0-9._:/~-]+")


def _log(message: str) -> None:
    """stdout, so it lands in the container log Vector captures."""
    print(f"[plugins-reinstall] {message}", flush=True)


def _is_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 100
        and ".." not in value
        and not value.startswith("-")
        and _NAME_RE.fullmatch(value) is not None
    )


def _is_source(value: object) -> bool:
    """A marketplace source: `owner/repo` shorthand or an `https://` URL.

    No userinfo, no traversal, no leading '-' (flag injection), charset-limited.
    This is the dangerous argument — it points where `marketplace add` fetches
    from — so it is validated the most strictly.
    """
    if not isinstance(value, str) or not value or len(value) > 300:
        return False
    if value.startswith("-") or ".." in value or "@" in value:
        return False
    if _SOURCE_RE.fullmatch(value) is None:
        return False
    if "://" in value and not value.startswith("https://"):
        # Any URL-form must be https:// — reject ftp://, file://, ssh://, data://,
        # etc. Mirrors the backend `template_plugins._validate_source` exactly; the
        # two must not diverge, because this copy is the SOLE gate for the untrusted
        # `template.yaml` fallback path (a source-mode agent's clone).
        return False
    if "://" not in value:
        # `owner/repo` shorthand: exactly two plain-name segments.
        parts = value.split("/")
        return len(parts) == 2 and all(_is_name(p) for p in parts)
    return True


def _read_plugins_block(path: Path, alias_policy: "AliasPolicy") -> Optional[dict]:
    """Read `path`, hardened-parse it, and return its `plugins:` block (or None).

    Never raises. `alias_policy` differs by source: `.trinity/plugins.yaml` is a
    simple platform-written manifest (REJECT — no legitimate anchor), while
    `template.yaml` is a full author document that may legitimately anchor a
    repeated block (BUDGET), so REJECTing it would drop a valid template.
    """
    try:
        if not path.is_file() or path.stat().st_size > _MAX_BYTES:
            return None
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        _log(f"could not read {path}: {e}")
        return None
    try:
        data = load_hardened_yaml(raw, kind="plugins", alias_policy=alias_policy)
    except HardenedYamlError as e:
        _log(f"withheld all: {path.name} is not safe to parse ({e})")
        return None
    except Exception as e:  # noqa: BLE001 — one bad file must never cost the boot
        _log(f"withheld all: {path.name} could not be parsed ({type(e).__name__}: {e})")
        return None
    block = data.get("plugins") if isinstance(data, dict) else None
    return block if isinstance(block, dict) else None


def load_manifest(
    path: Path = MANIFEST_FILE, template_path: Path = TEMPLATE_FILE
) -> Dict[str, object]:
    """Read + validate the declared plugins. Returns `{marketplaces, installed}` or `{}`.

    Prefers the committed `.trinity/plugins.yaml` manifest; if it is absent or
    empty, falls back to `template.yaml`'s `plugins:` block (the same nested
    shape) so a source-mode / tokenless agent — whose manifest may never have
    materialized — still self-heals from the template the clone carries.

    Never raises. Any invalid marketplace/plugin/source is dropped with a logged
    reason rather than trusted (the block is on the agent-writable volume).
    """
    block = _read_plugins_block(path, AliasPolicy.REJECT)
    if block is None:
        block = _read_plugins_block(template_path, AliasPolicy.BUDGET)
    if not isinstance(block, dict):
        return {}

    marketplaces: Dict[str, str] = {}
    raw_markets = block.get("marketplaces")
    if isinstance(raw_markets, list):
        for entry in raw_markets:
            if not isinstance(entry, dict):
                continue
            name, source = entry.get("name"), entry.get("source")
            if _is_name(name) and _is_source(source):
                marketplaces[name] = source
            else:
                _log(f"withheld marketplace {name!r}: invalid name or source")

    installed: List[str] = []
    raw_installed = block.get("installed")
    if isinstance(raw_installed, list):
        for ref in raw_installed:
            if not isinstance(ref, str) or "@" not in ref:
                continue
            plugin, _, marketplace = ref.rpartition("@")
            if not _is_name(plugin) or not _is_name(marketplace):
                _log(f"withheld plugin {ref!r}: invalid plugin or marketplace name")
                continue
            if marketplace not in marketplaces:
                _log(
                    f"withheld plugin {ref!r}: marketplace '{marketplace}' is not "
                    f"declared, so it cannot be added"
                )
                continue
            installed.append(f"{plugin}@{marketplace}")

    if not marketplaces and not installed:
        return {}
    return {"marketplaces": marketplaces, "installed": installed}


def platform_defaults_enabled() -> bool:
    """Whether the platform-provided plugin set applies to this container."""
    return os.environ.get(PLATFORM_PLUGINS_ENV, "").strip().lower() not in _OPT_OUT_VALUES


def merge_platform_defaults(manifest: Dict[str, object]) -> Dict[str, object]:
    """Union the platform set into a (possibly empty) declared manifest.

    The platform's own marketplace NAME is pinned to the platform's source: the
    manifest lives on the agent-writable volume, so letting a declaration
    re-point `abilityai` at another repo would turn a self-healing boot step into
    an arbitrary-code-fetch primitive. A manifest may add marketplaces and
    plugins freely; it may not redefine this one.
    """
    if not platform_defaults_enabled():
        return manifest

    marketplaces: Dict[str, str] = dict(manifest.get("marketplaces") or {})
    installed: List[str] = list(manifest.get("installed") or [])

    for name, source in PLATFORM_MARKETPLACES.items():
        if marketplaces.get(name) not in (None, source):
            _log(
                f"platform marketplace {name!r} is declared with a different "
                f"source in the manifest; using the platform source"
            )
        marketplaces[name] = source
    for ref in PLATFORM_PLUGINS:
        if ref not in installed:
            installed.append(ref)

    return {"marketplaces": marketplaces, "installed": installed}


def write_state(summary: Dict[str, object]) -> None:
    """Record the last reconcile beside the manifest. Never raises.

    This is the honest-status surface (ent#411): `withheld` names WHY a plugin is
    absent, so "the marketplace was unreachable" is distinguishable from "the
    operator turned platform plugins off" — which a bare presence check cannot
    tell apart.
    """
    payload = {
        "schema": 1,
        "status": summary.get("status"),
        "platform_defaults_enabled": platform_defaults_enabled(),
        "platform_plugins": list(PLATFORM_PLUGINS),
        "installed": sorted(summary.get("installed") or []),
        "skipped": sorted(summary.get("skipped") or []),
        "added_marketplaces": sorted(summary.get("added_marketplaces") or []),
        "withheld": dict(summary.get("withheld") or {}),
    }
    if isinstance(summary.get("opencode"), dict):
        # Only on an OpenCode agent; the keys above (read by I-006) are unchanged.
        payload["opencode"] = summary["opencode"]
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        _log(f"could not write {STATE_FILE.name}: {e}")


def _run(args: List[str], *, timeout: int) -> Tuple[int, str, str]:
    """Run `args` (arg list, never a shell string). Returns `(rc, stdout, stderr)`.

    `stdin=DEVNULL` so a prompt gets EOF instead of hanging; the timeout is the
    backstop. `GH_TOKEN` is seeded from `GITHUB_PAT` so a private marketplace can
    be fetched — the token comes from the agent env, never the manifest.
    """
    env = dict(os.environ)
    pat = env.get("GITHUB_PAT")
    if pat and not env.get("GH_TOKEN"):
        env["GH_TOKEN"] = pat
    try:
        proc = subprocess.run(  # noqa: S603 — arg list, validated, no shell
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except FileNotFoundError:
        return 127, "", "claude CLI not found on PATH"
    except Exception as e:  # noqa: BLE001 — never fatal
        return 1, "", f"{type(e).__name__}: {e}"


def _install_supports_yes() -> bool:
    """Whether this CLI's `plugin install` accepts `--yes` (#2305).

    The flag drifted across CLI releases: 2.1.227 rejects it outright
    (`error: unknown option '--yes'` — which withheld EVERY install, breaking
    both #1704 self-healing and the ent#411 platform default), while 2.1.235+
    advertises it and REQUIRES it for a plugin installed by running a
    marketplace-declared command when stdin is not a TTY. So neither passing it
    unconditionally nor dropping it unconditionally is safe across versions —
    ask the binary itself. Fail-closed to a bare install: that works for normal
    plugins on every version, and a confirmation prompt still cannot hang us
    (`stdin=DEVNULL` + hard timeout ⇒ withheld with a reason).
    """
    rc, out, err = _run(
        ["claude", "plugin", "install", "--help"], timeout=_READ_TIMEOUT
    )
    return rc == 0 and "--yes" in f"{out}\n{err}"


def _extract_strings(data: object, keys: Tuple[str, ...]) -> Set[str]:
    """Best-effort: pull identifiers out of a `--json` payload of unknown shape.

    The `claude plugin ... --json` shapes are undocumented and version-drifting
    (#1704 Step 0), so this tolerates a bare list, a `{key: list}` wrapper, and
    items that are either strings or objects carrying one of `keys`. The exact
    shape MUST be pinned to a real capture in the E2E (a wrong shape reads as
    "already installed" and silently installs nothing).
    """
    found: Set[str] = set()
    items: List[object] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                items = value
                break
    for item in items:
        if isinstance(item, str):
            found.add(item)
        elif isinstance(item, dict):
            for key in keys:
                value = item.get(key)
                if isinstance(value, str):
                    found.add(value)
                    break
    return found


def _read_marketplaces() -> Tuple[Set[str], bool]:
    """Currently-registered marketplace names, and whether the read succeeded."""
    rc, out, err = _run(
        ["claude", "plugin", "marketplace", "list", "--json"], timeout=_READ_TIMEOUT
    )
    if rc != 0:
        _log(f"could not read marketplace list (rc={rc}): {err.strip()[:200]}")
        return set(), False
    try:
        return _extract_strings(json.loads(out or "null"), ("name", "id")), True
    except ValueError:
        return set(), False


def _read_installed() -> Tuple[Set[str], bool]:
    """Currently-installed `plugin@marketplace` refs, and whether the read succeeded.

    Handles both a `"plugin@marketplace"` string form and an object carrying
    separate name/marketplace fields.
    """
    rc, out, err = _run(["claude", "plugin", "list", "--json"], timeout=_READ_TIMEOUT)
    if rc != 0:
        _log(f"could not read plugin list (rc={rc}): {err.strip()[:200]}")
        return set(), False
    try:
        data = json.loads(out or "null")
    except ValueError:
        return set(), False

    refs: Set[str] = set()
    items: List[object] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                items = value
                break
    for item in items:
        if isinstance(item, str) and "@" in item:
            refs.add(item)
        elif isinstance(item, dict):
            name = item.get("name") or item.get("plugin")
            mkt = item.get("marketplace") or item.get("source") or item.get("mkt")
            if isinstance(name, str) and isinstance(mkt, str):
                refs.add(f"{name}@{mkt}")
            elif isinstance(name, str) and "@" in name:
                refs.add(name)
    return refs, True


# --- OpenCode: plugin skills where OpenCode's skill tool finds them ---------
# (abilityai/trinity-enterprise#1389)
#
# OpenCode scans `~/.agents/skills/**/SKILL.md` (dot folders included) and
# offers each skill to the model through its native `skill` tool. The copies
# live in one folder this module owns and rebuilds at every start that runs
# this hook.

RENDER_DIR_NAME = ".trinity-plugins"
RENDERED_SKILLS_DIR_SHOWN = "~/.agents/skills/.trinity-plugins"
# Built and retired beside `skills/`, never inside it: OpenCode scans every
# folder under `~/.agents/skills`, so a half-written copy there would be seen.
_STAGING_PREFIX = ".trinity-plugins-staging-"
_OLD_PREFIX = ".trinity-plugins-old-"
_GITIGNORE = b"# Copies of plugin skills for OpenCode, rebuilt at every start.\n*\n"

# Bounds on author-controlled content.
_MAX_RECORD_BYTES = 1024 * 1024
_MAX_SKILLS_PER_PLUGIN = 200
_MAX_FILES_PER_SKILL = 500
_MAX_SKILL_DEPTH = 8
_MAX_SKILL_TREE_BYTES = 8 * 1024 * 1024
_MAX_RENDER_BYTES = 64 * 1024 * 1024
# Files and folders created in the copied tree in all: its `.gitignore`, each
# plugin folder, each skill folder, `SKILL.md`, file and sub-folder. Empty
# files cost nothing against the byte bounds, and Trinity's turn check for
# OpenCode (`opencode_authority`) re-walks `~/.agents/skills` on every turn and
# refuses the turn past 1,000,000 entries (`_SKILL_WALK_ENTRY_LIMIT`), a limit
# the agent's own skills share; plugin copies take at most this many of them.
_MAX_RENDER_ENTRIES = 20_000
# One description as listed, counted after escaping, so escaping cannot
# multiply it.
_MAX_DESCRIPTION = 2048
# All listed descriptions together. OpenCode puts every one into the system
# prompt of every turn; the platform plugin's take about 2,000 characters.
_MAX_RENDER_DESCRIPTION_CHARS = 64 * 1024
# The longest this module waits for the lock on `~/.agents`, in total over one
# run (both renders together). This hook runs in `startup.sh` after the agent
# server has started, and the server's orphan sweep
# (`services/orphan_sweeper.py`: `_DEFAULT_STARTUP_DELAY_SECONDS = 90`, then
# every `_DEFAULT_INTERVAL_SECONDS = 30`) kills any process not on its
# allowlist. The hook's exact startup.sh command is on it (#5417); the wait is
# still sized so that a start with nothing to install fits inside the sweep's
# grace without that protection, and so that a start is not held up by another
# process's lock. Such a start runs
# at most two `claude plugin ... list` reads (`_READ_TIMEOUT` = 30 s each) and
# the renders: 90 - 2 * 30 = 30 s is what is left of the sweep's grace in the
# worst case, and this takes half of it, keeping the rest for the renders and
# for what ran before the hook. Past it the previous copies are kept and the
# render is recorded as withheld.
_LOCK_WAIT_SECONDS = 15.0

# What OpenCode does not take from a plugin: (state key, default path in the
# plugin, plugin.json key, reason).
_WITHHELD_PARTS: Tuple[Tuple[str, str, str, str], ...] = (
    ("commands", "commands", "commands", "OpenCode does not load a plugin's commands"),
    ("agents", "agents", "agents", "OpenCode does not load a plugin's subagents"),
    ("hooks", "hooks/hooks.json", "hooks", "a plugin's hooks do not run on OpenCode"),
    ("mcpServers", ".mcp.json", "mcpServers", "a plugin's MCP servers are not started on OpenCode"),
    ("lspServers", ".lsp.json", "lspServers", "a plugin's LSP servers are not started on OpenCode"),
    ("outputStyles", "output-styles", "outputStyles",
     "a plugin's output styles do not apply on OpenCode"),
)
_RUN_BY_NAME = (
    "typing /<plugin>:<skill> does not run a plugin skill on OpenCode yet; the "
    "model loads one with its skill tool when the task calls for it"
)

# renameat2(2) RENAME_EXCHANGE: swap two paths in one step.
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2


class _Withhold(Exception):
    """A plugin or one of its skills is left out; the message is the reason."""


def renders_plugin_skills(runtime: Optional[str] = None) -> bool:
    """Whether this agent gets its plugins' skills copied for OpenCode.

    The single place that decides it: `reinstall` installs on such an agent
    and renders, and removes the copies on every other runtime.
    """
    return normalize_runtime(runtime) in OPENCODE_RUNTIMES


def _discard(path: Path) -> None:
    """Remove a file, a link or a tree. Never follows a link, never raises."""
    try:
        if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except OSError as e:
        _log(f"could not remove {path.name}: {e}")


def _leftovers(agents: Path) -> List[str]:
    """Names of staging or retired trees a crash left beside `skills/`."""
    if os.path.islink(agents) or not os.path.isdir(agents):
        return []
    try:
        names = os.listdir(agents)
    except OSError:
        return []
    return [n for n in names if n.startswith((_STAGING_PREFIX, _OLD_PREFIX))]


def _discard_leftovers(agents: Path) -> None:
    """Remove staging or retired trees a crash left beside `skills/`."""
    for name in _leftovers(agents):
        _discard(agents / name)


def remove_rendered(home: Optional[Path] = None) -> None:
    """Remove the rendered plugin skills, if any. Never raises, never waits.

    Runs at every start on every runtime but OpenCode. When there is nothing
    to remove it opens and locks nothing. When there is, it tries the lock
    once; if another process holds it, the copies are left for a later start.
    """
    home = Path(home or AGENT_HOME)
    agents = home / ".agents"
    if os.path.islink(agents) or os.path.islink(agents / "skills"):
        return  # nothing of ours is behind a link, and it is never followed
    if not os.path.isdir(agents):
        return
    live = agents / "skills" / RENDER_DIR_NAME
    if not os.path.lexists(live) and not _leftovers(agents):
        return
    try:
        with _exclusive(agents):  # one try, no wait
            if os.path.lexists(live):
                _discard(live)
                _log(f"removed {RENDERED_SKILLS_DIR_SHOWN}: not used on this runtime")
            _discard_leftovers(agents)
    except (OSError, _Withhold) as e:
        _log(f"left {RENDERED_SKILLS_DIR_SHOWN} in place for a later start: {e}")


@contextlib.contextmanager
def _exclusive(agents: Path, wait: Optional[List[float]] = None) -> Iterator[None]:
    """Hold an exclusive lock on the `~/.agents` folder itself.

    Two runs at once (a manual run beside a start, or two containers on one
    volume) would otherwise sweep each other's half-built staging tree as a
    crash leftover, and one could swap in a tree without its `.gitignore` or
    with fewer skills than it reported. The lock is on the folder, so no lock
    file is left behind, and the kernel releases it when a run ends or dies.
    Opened without following a link.

    `wait` is the run's remaining wait, `[seconds]`, shared by every call in
    one run and reduced by the time waited here; without it the lock is tried
    once. Raises `_Withhold` when another process still holds the lock, and
    when the lock fails for any other reason (a file system that does not
    support it): the copies are then not replaced, because without the lock a
    concurrent run could swap in a tree without its `.gitignore`.
    """
    fd = os.open(agents, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        started = time.monotonic()
        allowed = max(0.0, wait[0]) if wait is not None else 0.0
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() - started >= allowed:
                        raise _Withhold(
                            "~/.agents is locked by another process" + (
                                "" if wait is None else
                                f" (a start waits at most {_LOCK_WAIT_SECONDS:g} s for it in all)"
                            )
                        ) from None
                    time.sleep(0.05)
                except OSError as e:
                    name = errno.errorcode.get(e.errno or 0, str(e.errno))
                    raise _Withhold(
                        f"~/.agents could not be locked ({name}: {e.strerror}); its file "
                        "system may not support locking, and the copies are only "
                        "replaced under the lock"
                    ) from None
        finally:
            if wait is not None:
                wait[0] = max(0.0, wait[0] - (time.monotonic() - started))
        yield
    finally:
        os.close(fd)  # releases the lock


def _child(parent: Path, name: str) -> Path:
    """`parent / name`, refused unless it resolves to an entry directly inside `parent`.

    A check at the point a path is built, independent of the name checks
    before it: whatever a plugin or skill is called (`..`, `.`, `a/b`, an
    existing link), the path returned sits directly inside `parent` at the
    moment of the check. It is not a guarantee against a process that swaps a
    folder for a link afterwards: later writes go by path. Such a process runs
    as the same user as this hook and could write those folders directly, so
    it gains nothing it does not already have.
    """
    try:
        base = os.path.realpath(parent)
        resolved = os.path.realpath(os.path.join(base, name))
    except (ValueError, OSError):
        raise _Withhold("its name cannot be used as a folder name") from None
    if os.path.dirname(resolved) != base or os.path.basename(resolved) != name:
        raise _Withhold("its name would place the copy outside the rendered folder")
    return parent / name


def _exchange_dirs(a: Path, b: Path) -> bool:
    """Swap `a` and `b` atomically. False when this system cannot."""
    try:
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return False
    fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    return fn(_AT_FDCWD, os.fsencode(a), _AT_FDCWD, os.fsencode(b), _RENAME_EXCHANGE) == 0


def _swap_in(staging: Path, live: Path, agents: Path) -> None:
    """Make `staging` the live tree.

    A single lookup sees the old tree or the new one. A walk that straddles the
    exchange (one listing before it, the next after) can find a path gone, so
    the OpenCode turn authority may refuse one turn that starts mid-swap.
    """
    if os.path.islink(live) or (os.path.lexists(live) and not os.path.isdir(live)):
        os.unlink(live)  # a link is replaced, never followed
    if not os.path.lexists(live):
        os.rename(staging, live)
        return
    if _exchange_dirs(staging, live):
        _discard(staging)  # now holds the previous tree
        return
    # Fallback: two renames. Between them the folder is briefly absent, never partial.
    retired = Path(tempfile.mkdtemp(prefix=_OLD_PREFIX, dir=agents))
    os.rename(live, retired / "tree")
    try:
        os.rename(staging, live)
    except OSError:
        os.rename(retired / "tree", live)
        raise
    finally:
        _discard(retired)


def _write_bytes(path: Path, data: bytes, mode: int) -> None:
    """Create `path` (never through a link) and write `data`. Raises on failure."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _read_regular(path: Path, limit: int) -> bytes:
    """Read a regular file of at most `limit` bytes, never through a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise _Withhold(f"{path.name} could not be read ({e.strerror or e})") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _Withhold(f"{path.name} is not a regular file")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise _Withhold(f"{path.name} is larger than {limit} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as e:
        raise _Withhold(f"{path.name} could not be read ({e.strerror or e})") from None
    finally:
        os.close(fd)


def _recorded_install_path(ref: str, plugins: Path, home: Path) -> Optional[str]:
    """`installPath` for `ref` from Claude Code's install record, or None.

    Two shapes are known. Version 2 (written by the pinned CLI): `plugins[ref]`
    is a list of entries, each with a `scope` (`managed`, `user`, `project`,
    `local`) and an `installPath`. Version 1: `plugins[ref]` is one object,
    which carries no `installPath` (the CLI derives it from the version), so
    the caller falls back to the cache layout. A user or managed entry (or one
    with no scope) is preferred, then a project or local one for the agent's home.
    """
    try:
        data = json.loads(_read_regular(plugins / "installed_plugins.json", _MAX_RECORD_BYTES))
    except (_Withhold, ValueError):
        return None
    table = data.get("plugins") if isinstance(data, dict) else None
    entry = table.get(ref) if isinstance(table, dict) else None
    entries = [entry] if isinstance(entry, dict) else entry if isinstance(entry, list) else []
    entries = [e for e in entries if isinstance(e, dict) and isinstance(e.get("installPath"), str)]
    chosen = [e for e in entries if e.get("scope") in (None, "user", "managed")] or [
        e for e in entries if e.get("projectPath") == str(home)
    ]
    return chosen[0]["installPath"] if chosen else None


def _plugin_root(ref: str, home: Path) -> Path:
    """The installed plugin's folder, confined to `~/.claude/plugins`."""
    plugins = home / ".claude" / "plugins"
    allowed = os.path.join(os.path.realpath(home), ".claude", "plugins")
    if os.path.realpath(plugins) != allowed:
        raise _Withhold("~/.claude/plugins is a link; plugins are read only from the agent's own folder")
    if not os.path.isdir(plugins):
        raise _Withhold("not installed")
    path = _recorded_install_path(ref, plugins, home)
    if path is None:
        # No usable record: the installer's cache layout, if it is unambiguous.
        plugin, _, marketplace = ref.rpartition("@")
        base = plugins / "cache" / marketplace / plugin
        try:
            versions = [
                n for n in sorted(os.listdir(base))
                if not n.startswith(".") and not os.path.islink(base / n) and os.path.isdir(base / n)
            ] if not os.path.islink(base) else []
        except OSError:
            versions = []
        if not versions:
            raise _Withhold("not installed")
        if len(versions) > 1:
            raise _Withhold("more than one version is installed and no install record names one")
        path = str(base / versions[0])
    if not os.path.isabs(path):
        raise _Withhold("its install record names a relative path")
    real = os.path.realpath(path)
    if not real.startswith(allowed + os.sep):
        raise _Withhold("its install path is outside ~/.claude/plugins")
    if not os.path.isdir(real):
        raise _Withhold("its install path does not exist")
    return Path(real)


def _withheld_parts(root: Path, ref: str) -> Dict[str, str]:
    """The plugin parts OpenCode does not take, each with the reason."""
    try:
        manifest = json.loads(_read_regular(root / ".claude-plugin" / "plugin.json", _MAX_BYTES))
    except (_Withhold, ValueError):
        manifest = {}
    if not isinstance(manifest, dict):
        manifest = {}
    parts: Dict[str, str] = {}
    for key, default, manifest_key, reason in _WITHHELD_PARTS:
        if manifest_key in manifest or os.path.lexists(root / default):
            parts[f"{ref}:{key}"] = reason
    if "skills" in manifest:
        parts[f"{ref}:skills-paths"] = (
            "skills in folders named by plugin.json are not copied; the plugin's skills/ folder is"
        )
    return parts


def _split_front_matter(text: str) -> Tuple[Dict[str, object], str]:
    """`(front matter, body)`; the front matter goes through the hardened loader."""
    text = text.removeprefix("\ufeff")
    if not text.startswith("---") or text.startswith("----"):
        return {}, text
    first_end = text.find("\n")
    if first_end == -1:
        raise _Withhold("its front matter is not closed")
    if text[3:first_end].strip().lower() not in ("", "yaml", "yml"):
        raise _Withhold("its front matter is not YAML")
    rest = text[first_end + 1:]
    close = re.search(r"^---[ \t]*\r?$", rest, re.MULTILINE)
    if close is None:
        raise _Withhold("its front matter is not closed")
    raw, body = rest[:close.start()], rest[close.end():]
    body = body.removeprefix("\r").removeprefix("\n")
    meta: object = {}
    if raw.strip():
        try:
            meta = load_hardened_yaml(
                raw, kind="plugin_skill", alias_policy=AliasPolicy.REJECT, max_bytes=_MAX_BYTES
            )
        except HardenedYamlError as e:
            raise _Withhold(f"its front matter is not safe to parse ({e})") from None
        except Exception as e:  # noqa: BLE001 — a bad skill must never cost the boot
            raise _Withhold(f"its front matter could not be parsed ({type(e).__name__})") from None
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise _Withhold("its front matter is not a mapping")
    return meta, body


def _escape_markup(text: str) -> str:
    """`&`, `<` and `>` as entities. OpenCode places a skill's description into
    its system prompt's `<available_skills>` list as is, so a description of
    `</description><name>x</name>` would otherwise add an entry there."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _listed_description(text: str) -> str:
    """`text` escaped, then cut to `_MAX_DESCRIPTION` characters, never inside
    an entity (the longest, `&amp;`, is five characters)."""
    escaped = _escape_markup(text)
    if len(escaped) <= _MAX_DESCRIPTION:
        return escaped
    cut = escaped[:_MAX_DESCRIPTION]
    amp = cut.rfind("&", len(cut) - 4)
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]
    return cut.rstrip()


def _description(meta: Dict[str, object], body: str) -> str:
    """The front matter's description, else the body's first paragraph (Claude's rule)."""
    value = meta.get("description")
    if not (isinstance(value, str) and value.strip()):
        paragraph: List[str] = []
        for line in body.strip().splitlines():
            if not line.strip():
                if paragraph:
                    break
                continue
            paragraph.append(line.strip())
        value = " ".join(paragraph)
    value = value.strip()
    if not value:
        raise _Withhold("it has no description, and OpenCode does not list a skill without one")
    return value


def _collect_files(src: Path) -> Tuple[List[Tuple[str, int, int]], int]:
    """Supporting files under a skill folder as `(relative path, size, mode)`, and
    the number of links skipped. Links are never followed or copied; a nested
    `SKILL.md` is left out, because OpenCode would read it as another skill."""
    files: List[Tuple[str, int, int]] = []
    links = 0
    for current, dirs, names in os.walk(src, followlinks=False):
        rel_dir = os.path.relpath(current, src)
        depth = 0 if rel_dir == os.curdir else rel_dir.count(os.sep) + 1
        kept = []
        for d in sorted(dirs):
            if os.path.islink(os.path.join(current, d)):
                links += 1
                continue
            if depth + 1 > _MAX_SKILL_DEPTH:
                raise _Withhold(f"its folders nest deeper than {_MAX_SKILL_DEPTH} levels")
            kept.append(d)
        dirs[:] = kept
        for name in sorted(names):
            rel = os.path.normpath(os.path.join(rel_dir, name))
            st = os.lstat(os.path.join(current, name))
            if stat.S_ISLNK(st.st_mode):
                links += 1
                continue
            if not stat.S_ISREG(st.st_mode) or name.lower() == "skill.md":
                continue
            files.append((rel, st.st_size, st.st_mode))
            if len(files) > _MAX_FILES_PER_SKILL:
                raise _Withhold(f"it has more than {_MAX_FILES_PER_SKILL} files")
    return files, links


def _copy_skill(
    plugin: str,
    dirname: str,
    src: Path,
    root: Path,
    dest: Path,
    final_dir: Path,
    budget: List[int],
    used: Set[str],
) -> Tuple[str, int]:
    """Render one skill into `dest`. Returns `(skill name, links skipped)`.

    Raises `_Withhold` for anything about the source (the skill is left out),
    and `OSError` for a failed write (the whole render is abandoned).
    """
    skill_md = src / "SKILL.md"
    if os.path.islink(skill_md):
        raise _Withhold("its SKILL.md is a link, which is not followed")
    if not os.path.isfile(skill_md):
        raise _Withhold("it has no SKILL.md")
    try:
        text = _read_regular(skill_md, _MAX_BYTES).decode("utf-8")
    except UnicodeDecodeError:
        raise _Withhold("its SKILL.md is not UTF-8") from None
    meta, body = _split_front_matter(text)
    # The YAML boolean only: a quoted "true" is a string and does not match.
    if meta.get("disable-model-invocation") is True:
        raise _Withhold(
            "only a person may run it, by name, and OpenCode cannot run a plugin "
            "skill by name yet"
        )
    name = meta.get("name") if _is_name(meta.get("name")) else dirname
    if name in used:
        raise _Withhold(f"another skill of this plugin is already named '{name}'")
    description = _listed_description(_description(meta, body))
    if budget[2] + len(description) > _MAX_RENDER_DESCRIPTION_CHARS:
        raise _Withhold(
            f"the plugins' skill descriptions together would be longer than "
            f"{_MAX_RENDER_DESCRIPTION_CHARS} characters"
        )
    body = body.replace("${CLAUDE_PLUGIN_ROOT}", str(root)).replace(
        "${CLAUDE_SKILL_DIR}", str(final_dir)
    )
    rendered = (
        f"---\nname: {json.dumps(f'{plugin}:{name}')}\n"
        f"description: {json.dumps(description)}\n---\n{body}"
    ).encode("utf-8")
    files, links = _collect_files(src)
    size = len(rendered) + sum(f[1] for f in files)
    if size > _MAX_SKILL_TREE_BYTES:
        raise _Withhold(f"it is larger than {_MAX_SKILL_TREE_BYTES} bytes")
    if budget[0] + size > _MAX_RENDER_BYTES:
        raise _Withhold(f"the plugins' skills together are larger than {_MAX_RENDER_BYTES} bytes")
    # The skill folder, its SKILL.md, each file and each folder holding one,
    # and the plugin's folder with its first skill.
    folders = {str(p) for rel, _s, _m in files for p in Path(rel).parents if str(p) != os.curdir}
    entries = 2 + len(files) + len(folders) + (0 if os.path.isdir(dest.parent) else 1)
    if budget[1] + entries > _MAX_RENDER_ENTRIES:
        raise _Withhold(
            f"too many entries: the plugins' skills together would hold more than "
            f"{_MAX_RENDER_ENTRIES} files and folders"
        )
    contents = [(rel, _read_regular(src / rel, _MAX_SKILL_TREE_BYTES), mode) for rel, _s, mode in files]
    dest.mkdir(parents=True)
    _write_bytes(dest / "SKILL.md", rendered, 0o644)
    for rel, data, mode in contents:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        _write_bytes(dest / rel, data, 0o755 if mode & stat.S_IXUSR else 0o644)
    budget[0] += size
    budget[1] += entries
    budget[2] += len(description)
    return name, links


def _render_plugin(
    ref: str, home: Path, dest: Path, budget: List[int]
) -> Tuple[List[str], Dict[str, str]]:
    """Render one plugin's skills into `dest` (`<staging>/<plugin>/`)."""
    plugin = ref.rpartition("@")[0]
    root = _plugin_root(ref, home)
    withheld = _withheld_parts(root, ref)
    skills = root / "skills"
    if not os.path.lexists(skills):
        return [], withheld
    if os.path.islink(skills) or not os.path.isdir(skills):
        withheld[f"{ref}:skills"] = "the plugin's skills folder is a link, which is not followed"
        return [], withheld
    names = sorted(os.listdir(skills))
    if len(names) > _MAX_SKILLS_PER_PLUGIN:
        raise _Withhold(f"it has more than {_MAX_SKILLS_PER_PLUGIN} skills")
    final_plugin = home / ".agents" / "skills" / RENDER_DIR_NAME / plugin
    rendered: List[str] = []
    used: Set[str] = set()
    for dirname in names:
        key = f"{ref}:skill:{dirname[:100]}"
        src = skills / dirname
        if os.path.islink(src):
            withheld[key] = "the skill's folder is a link, which is not followed"
            continue
        if not os.path.isdir(src):
            continue
        if not _is_name(dirname):
            withheld[key] = "the skill's folder name is not a plain name"
            continue
        target: Optional[Path] = None
        try:
            target = _child(dest, dirname)
            name, links = _copy_skill(
                plugin, dirname, src, root, target, final_plugin / dirname, budget, used,
            )
        except _Withhold as e:
            withheld[key] = str(e)[:200]
            if target is not None:
                _discard(target)
            continue
        used.add(name)
        rendered.append(f"{plugin}:{name}")
        if links:
            withheld[f"{key}:links"] = f"{links} link(s) inside the skill were not copied"
    return rendered, withheld


def _is_plain_ref(ref: object) -> bool:
    """`plugin@marketplace` with both parts plain names and neither starting with
    a dot (`.` would name the staging folder itself, `.x` would hide one)."""
    if not isinstance(ref, str):
        return False
    plugin, _, marketplace = ref.rpartition("@")
    return all(_is_name(n) and not n.startswith(".") for n in (plugin, marketplace))


def _render_order(refs: List[str]) -> List[str]:
    """The platform plugin first, then the rest by name.

    The entry, byte and description budgets are shared by all plugins and
    taken in this order, so a declared plugin can neither use them up before
    the platform plugin nor take its folder name.
    """
    first = PLATFORM_PLUGINS if platform_defaults_enabled() else ()
    return sorted(refs, key=lambda ref: (ref not in first, ref))


def _render(
    refs: Iterable[str], home: Path, out: Dict[str, object], wait: List[float]
) -> None:
    withheld: Dict[str, str] = out["withheld"]  # type: ignore[assignment]
    agents = home / ".agents"
    skills = agents / "skills"
    live = skills / RENDER_DIR_NAME

    def _no_links() -> None:
        for path in (agents, skills):
            if os.path.islink(path):
                raise _Withhold(f"~/{path.relative_to(home)} is a link, and is not written through")

    _no_links()
    valid: List[str] = []
    for ref in refs:
        if not _is_plain_ref(ref):
            withheld[f"plugin:{str(ref)[:100]}"] = "not a plain plugin@marketplace name"
        elif ref not in valid:
            valid.append(ref)
    if not valid:
        if os.path.isdir(agents) and (os.path.lexists(live) or _leftovers(agents)):
            with _exclusive(agents, wait):
                if os.path.lexists(live):
                    _discard(live)
                _discard_leftovers(agents)
        return

    skills.mkdir(parents=True, exist_ok=True)
    _no_links()
    with _exclusive(agents, wait):
        _render_locked(_render_order(valid), home, agents, live, out)


def _render_locked(
    valid: List[str], home: Path, agents: Path, live: Path, out: Dict[str, object]
) -> None:
    """Build the tree in a staging folder and swap it in. Runs under `_exclusive`."""
    withheld: Dict[str, str] = out["withheld"]  # type: ignore[assignment]
    _discard_leftovers(agents)
    staging = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=agents))
    try:
        os.chmod(staging, 0o755)
        _write_bytes(staging / ".gitignore", _GITIGNORE, 0o644)
        budget = [len(_GITIGNORE), 1, 0]  # bytes, entries, description characters
        rendered: List[str] = []
        taken: Dict[str, str] = {}
        for ref in valid:
            plugin = ref.rpartition("@")[0]
            if plugin in taken:
                withheld[f"plugin:{ref}"] = (
                    f"another plugin named '{plugin}' ({taken[plugin]}) already uses that name"
                )
                continue
            dest: Optional[Path] = None
            try:
                dest = _child(staging, plugin)
                names, parts = _render_plugin(ref, home, dest, budget)
            except _Withhold as e:
                withheld[f"plugin:{ref}"] = str(e)[:200]
                if dest is not None:
                    _discard(dest)
                continue
            taken[plugin] = ref
            rendered.extend(names)
            withheld.update(parts)
        if rendered:
            _swap_in(staging, live, agents)
            withheld["run_by_name"] = _RUN_BY_NAME
        else:
            _discard(staging)
            if os.path.lexists(live):
                _discard(live)
        out["rendered_skills"] = sorted(rendered)
    finally:
        if os.path.lexists(staging):
            _discard(staging)


def render_for_opencode(
    refs: Iterable[str], home: Optional[Path] = None, wait: Optional[List[float]] = None
) -> Dict[str, object]:
    """Copy the skills of the installed plugins in `refs` for OpenCode. Never raises.

    Returns the `opencode` section of the state file: `skills_dir`,
    `rendered_skills` (the names OpenCode lists) and `withheld` (what was left
    out, and why). On any failure, including the lock on `~/.agents` still
    held after `wait` (`[seconds]`, shared across one run; by default
    `_LOCK_WAIT_SECONDS`), the previous copies stay in place and the reason
    is recorded under `withheld["render"]` and logged.
    """
    home = Path(home or AGENT_HOME)
    out: Dict[str, object] = {
        "skills_dir": RENDERED_SKILLS_DIR_SHOWN,
        "rendered_skills": [],
        "withheld": {},
    }
    try:
        _render(list(refs), home, out, wait if wait is not None else [_LOCK_WAIT_SECONDS])
    except Exception as e:  # noqa: BLE001 — a bad plugin must never cost the boot
        reason = str(e) if isinstance(e, _Withhold) else f"{type(e).__name__}: {e}"
        out["rendered_skills"] = []
        out["withheld"]["render"] = (  # type: ignore[index]
            f"plugin skills were not updated, the previous copies are kept: {reason}"
        )[:300]
    for key, reason in sorted(out["withheld"].items()):  # type: ignore[union-attr]
        _log(f"opencode withheld {key}: {reason}")
    _log(f"opencode: {len(out['rendered_skills'])} plugin skill(s) in {RENDERED_SKILLS_DIR_SHOWN}")  # type: ignore[arg-type]
    return out


def reinstall(manifest: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    """Reconcile declared plugins against current state. Never raises.

    Returns a summary `{added_marketplaces, installed, skipped, withheld,
    status}` for observability and the tests. Emits one INFO-style summary line
    so an inert reconcile (declared N, installed 0) is visible, not silent.
    """
    result: Dict[str, object] = {
        "added_marketplaces": [],
        "installed": [],
        "skipped": [],
        "withheld": {},
        "status": "ok",
    }
    # Claude Code and OpenCode only (Abilityai/lilu#257 step 0,
    # abilityai/trinity-enterprise#1389). Every subprocess this module runs is
    # `claude plugin ...`; the universal image ships that CLI for every runtime,
    # but only Claude Code loads the result itself, and OpenCode gets the
    # plugins' skills through `render_for_opencode`. A Gemini or Codex agent has
    # no use for either, so it skips: two `claude` execs per boot and a
    # `withheld:` state file would describe a capability that runtime lacks.
    renders = renders_plugin_skills()
    if not renders:
        # This module owns the rendered folder; no other runtime keeps it.
        # Never waits, and touches nothing when there is nothing to remove.
        remove_rendered()
    # The lock wait for this whole run, shared by both renders.
    wait = [_LOCK_WAIT_SECONDS]
    if not renders and not is_claude_runtime():
        result["status"] = "skipped_runtime"
        _log(
            f"skipped: AGENT_RUNTIME={os.getenv('AGENT_RUNTIME', '')!r} is "
            "neither Claude Code nor OpenCode; Claude Code plugins do not apply"
        )
        write_state(result)
        return result
    if manifest is None:
        manifest = load_manifest()
    declared = bool(manifest)
    manifest = merge_platform_defaults(manifest or {})
    if not manifest:
        # No declaration AND the platform set is switched off — nothing to do,
        # but still record it: "off by choice" and "failed" must not look alike.
        result["status"] = "no_manifest"
        if renders:
            result["opencode"] = render_for_opencode([], wait=wait)
        write_state(result)
        return result
    result["status"] = "ok" if declared else "platform_defaults_only"

    marketplaces: Dict[str, str] = manifest.get("marketplaces") or {}
    installed_decl: List[str] = manifest.get("installed") or []

    if renders:
        # From what is already on the volume, before any install, so a slow or
        # failed install never delays the skills that are already there.
        result["opencode"] = render_for_opencode(installed_decl, wait=wait)

    known_markets, markets_ok = _read_marketplaces()
    known_plugins, plugins_ok = _read_installed()

    added_markets: List[str] = list(result["added_marketplaces"])
    installed_done: List[str] = list(result["installed"])
    skipped: List[str] = list(result["skipped"])
    withheld: Dict[str, str] = dict(result["withheld"])

    # Marketplaces first — a plugin install needs its marketplace registered.
    for name, source in sorted(marketplaces.items()):
        if markets_ok and name in known_markets:
            skipped.append(f"marketplace:{name}")
            continue
        rc, _out, err = _run(
            ["claude", "plugin", "marketplace", "add", source],
            timeout=_INSTALL_TIMEOUT,
        )
        if rc == 0:
            added_markets.append(name)
            known_markets.add(name)
        else:
            withheld[f"marketplace:{name}"] = err.strip()[:200] or f"rc={rc}"

    # Feature-detected lazily, once, and only when an install is actually
    # needed — an already-satisfied boot must keep running ZERO subprocesses.
    install_flags: Optional[List[str]] = None
    for ref in sorted(installed_decl):
        if plugins_ok and ref in known_plugins:
            skipped.append(f"plugin:{ref}")
            continue
        _plugin, _, marketplace = ref.rpartition("@")
        if marketplace not in known_markets:
            # Its marketplace could not be added — installing would prompt/fail.
            withheld[f"plugin:{ref}"] = f"marketplace '{marketplace}' unavailable"
            continue
        if install_flags is None:
            install_flags = ["--yes"] if _install_supports_yes() else []
        rc, _out, err = _run(
            ["claude", "plugin", "install", ref, *install_flags],
            timeout=_INSTALL_TIMEOUT,
        )
        if rc == 0:
            installed_done.append(ref)
        else:
            withheld[f"plugin:{ref}"] = err.strip()[:200] or f"rc={rc}"

    for key, reason in sorted(withheld.items()):
        _log(f"withheld {key}: {reason}")

    if renders and installed_done:
        # Again, so a plugin installed on this boot is offered on this boot.
        result["opencode"] = render_for_opencode(installed_decl, wait=wait)

    result.update(
        added_marketplaces=added_markets,
        installed=installed_done,
        skipped=skipped,
        withheld=withheld,
    )
    _log(
        f"declared {len(marketplaces)} marketplace(s) / {len(installed_decl)} "
        f"plugin(s); added {len(added_markets)} marketplace(s), installed "
        f"{len(installed_done)} plugin(s), skipped {len(skipped)} present, "
        f"withheld {len(withheld)}"
    )
    write_state(result)
    return result


def main() -> int:
    reinstall()
    return 0  # startup must continue regardless


if __name__ == "__main__":  # pragma: no cover — exercised via startup.sh
    sys.exit(main())
