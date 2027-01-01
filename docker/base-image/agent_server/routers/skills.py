"""
Skills listing endpoint for agent playbooks.

Scans .claude/skills/ directory for SKILL.md files, parses YAML frontmatter,
and returns skill metadata for the Playbooks tab in the Trinity UI.
"""
import os
import re
import stat
import logging
from pathlib import Path
from typing import Optional, Dict, Any, List

from fastapi import APIRouter
from pydantic import BaseModel

from ..safe_yaml import AliasPolicy, load_hardened_yaml

logger = logging.getLogger(__name__)
router = APIRouter()

# trinity-enterprise#754: the platform marks every library skill it delivers
# with this file (backend `skill_packaging.META_FILENAME`); a skill directory
# without it is the agent's own (#2914). Duplicated because this image cannot
# import the backend — `tests/unit/test_ent754_agent_server_skillinfo.py`
# keeps the two copies equal.
PLATFORM_MARKER_FILENAME = ".trinity-skill.json"

# trinity-enterprise#753: the values `approval:` may take (backend
# `skill_packaging.APPROVAL_VALUES`; the same test keeps them equal).
APPROVAL_VALUES = frozenset({"recommended"})

# trinity-enterprise#1655: a playbook may declare the values it takes
# (`parameters:`) and the values it gives back (`results:`). Advisory metadata
# ONLY — read for display and for prefilling a form; nothing checks a run
# against it. Each block is a short list of `{name, description?, type?}`;
# a block that breaks any rule below is dropped WHOLE (the playbook still lists).
MAX_DECLARED_FIELDS = 16          # entries per block
MAX_DECLARED_NAME = 63            # a field name, as typed step output names it
MAX_DECLARED_DESCRIPTION = 200    # one line
DECLARED_FIELD_TYPES = frozenset({"string", "number", "integer", "boolean", "object", "array"})
_DECLARED_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_DECLARED_ENTRY_KEYS = frozenset({"name", "description", "type"})


class PlaybookField(BaseModel):
    """One declared parameter or result (trinity-enterprise#1655)."""
    name: str
    description: Optional[str] = None
    type: Optional[str] = None


class SkillInfo(BaseModel):
    """Information about a single skill/playbook."""
    name: str
    description: Optional[str] = None
    path: str
    user_invocable: bool = True
    automation: Optional[str] = None  # autonomous, gated, manual, null
    # Display metadata ONLY (#2850). Nothing enforces this list — the
    # `allowed_tools` that actually restricts a run comes from schedule / loop /
    # task config, never from skill frontmatter. Do not wire it into
    # enforcement without a validation step of its own.
    allowed_tools: Optional[List[str]] = None
    argument_hint: Optional[str] = None
    has_schedule: bool = False  # Placeholder for future schedule integration
    # trinity-enterprise#754 — where the skill came from, and what its author
    # recommends. Informational ONLY: the agent can write both the marker and
    # its own frontmatter, so neither may decide access; the platform's gate
    # map stays the authority.
    source: Optional[str] = None    # "platform" (marker present) | "agent"
    dir: Optional[str] = None       # the directory name; the gate fingerprint resolves it first
    approval: Optional[str] = None  # "recommended" | None
    # #1512 — the frontmatter `script:` file: the playbook runs as a script,
    # with no model. Display ONLY: the backend resolver reads SKILL.md itself
    # and decides (containment, controls); this mark decides nothing.
    script: Optional[str] = None
    # trinity-enterprise#1655 — the frontmatter `parameters:` / `results:`.
    # Advisory ONLY: nothing validates a run against them.
    parameters: Optional[List[PlaybookField]] = None
    results: Optional[List[PlaybookField]] = None
    # trinity-enterprise#1382 — why this agent's runtime refuses a run of this
    # skill, said before anyone runs it: "shell_line" on OpenCode (a shell
    # line runs there with no guardrail check, so the run is refused). Set on
    # OpenCode only; the run-time refusal stays the authority.
    run_refusal: Optional[str] = None


class SkillsResponse(BaseModel):
    """Response for GET /api/skills endpoint."""
    skills: List[SkillInfo]
    count: int
    skill_paths: List[str]


def parse_yaml_frontmatter(content: str) -> Dict[str, Any]:
    """
    Parse YAML frontmatter from a SKILL.md file.

    Frontmatter is delimited by --- at the start and end:
    ---
    name: my-skill
    description: Does something
    ---
    """
    # Strip BOM (byte order mark) if present - common cause of parse failures
    if content.startswith('\ufeff'):
        content = content[1:]

    # Normalize line endings (CRLF -> LF)
    content = content.replace('\r\n', '\n').replace('\r', '\n')

    # Match YAML frontmatter at the start of the file
    # Allow optional whitespace around --- delimiters
    pattern = r'^---[ \t]*\n(.*?)\n[ \t]*---'
    match = re.match(pattern, content, re.DOTALL)

    if not match:
        logger.debug(f"No frontmatter found. Content starts with: {repr(content[:50])}")
        return {}

    try:
        # #1965: REJECT, matching `skill_packaging`'s policy for the same
        # frontmatter on the backend side. Skill files are agent-authored and
        # every consumer walks the parsed mapping.
        frontmatter = load_hardened_yaml(
            match.group(1),
            kind="frontmatter",
            alias_policy=AliasPolicy.REJECT,
        )
        if not isinstance(frontmatter, dict):
            logger.warning(f"Frontmatter is not a dict: {type(frontmatter)}")
            return {}
        return frontmatter
    except Exception as e:
        logger.warning(f"Failed to parse YAML frontmatter: {e}")
        return {}


class FieldSkipped(ValueError):
    """A frontmatter field holds a value the record cannot represent.

    Raised by the per-field normalizers below; the scanner catches it, drops
    THAT field to ``None`` and warns once — every other parsed field survives.
    Before #2850 the same situation raised out of the ``SkillInfo`` constructor
    and the whole record fell back to a bare directory name.
    """


# Warn-once ledger for skipped fields, keyed (skill path, field, shown value).
# `GET /api/skills` is polled by the Playbooks tab, the `/` typeahead and the
# chat empty state, so a per-scan warning repeated on every request (#2850).
# Keyed on the value too, so a field that is fixed and later re-broken is
# reported again. Bounded by the number of malformed fields in the workspace.
_SKIPPED_FIELD_WARNED: set = set()

# Only the container HOME is stripped for display; a path outside it (a mount,
# or a test tmp dir) falls back to the absolute path instead of raising.
_HOME = Path('/home/developer')

_GROUP_CLOSER = {'(': ')', '[': ']', '{': '}'}
_GROUP_CLOSERS = frozenset(_GROUP_CLOSER.values())


def _display_path(skill_md: Path) -> str:
    try:
        return str(skill_md.relative_to(_HOME))
    except ValueError:
        return str(skill_md)


def _report_skipped_field(skill_md: Path, field: str, value: Any, reason: str) -> None:
    shown = repr(value)[:120]
    key = (str(skill_md), field, shown)
    if key in _SKIPPED_FIELD_WARNED:
        logger.debug("Skipping frontmatter field %r in %s again (%s)", field, skill_md, reason)
        return
    _SKIPPED_FIELD_WARNED.add(key)
    logger.warning(
        "Skipping frontmatter field %r in %s (%s): %s — the other fields are kept",
        field, skill_md, reason, shown,
    )


def _split_tool_list(text: str) -> List[str]:
    """Split a comma-separated tool spec on the commas at nesting depth 0.

    Linear single-pass scan (no regex). `Bash(git *)` keeps its spaces and
    `Bash(npm run lint, npm test)` stays one entry. Only groups are tracked,
    not quotes: every comma that is part of a tool spec sits inside a group,
    and tracking quotes made an apostrophe in shell text (`Bash(echo it's)`)
    drop the whole field. An unbalanced group raises ``FieldSkipped`` rather
    than silently merging the tail into one entry.
    """
    entries: List[str] = []
    buf: List[str] = []
    open_groups: List[str] = []  # expected closers, innermost last

    for ch in text:
        if ch in _GROUP_CLOSER:
            open_groups.append(_GROUP_CLOSER[ch])
            buf.append(ch)
            continue
        if ch in _GROUP_CLOSERS:
            if not open_groups or open_groups[-1] != ch:
                raise FieldSkipped(f"unbalanced {ch!r}")
            open_groups.pop()
            buf.append(ch)
            continue
        if ch == ',' and not open_groups:
            entries.append(''.join(buf))
            buf = []
            continue
        buf.append(ch)

    if open_groups:
        raise FieldSkipped(f"unbalanced group, expected {open_groups[-1]!r}")
    entries.append(''.join(buf))
    return [entry.strip() for entry in entries if entry.strip()]


def normalize_allowed_tools(value: Any) -> Optional[List[str]]:
    """Normalize the two accepted `allowed-tools` spellings to one list.

    Claude Code's canonical form is the comma-separated string
    (`allowed-tools: Read, Bash, Bash(git:*)`); a YAML list
    (`allowed-tools: [Read, Bash]`) is accepted too. Both yield the same list.
    Absent / empty → ``None`` (unrestricted). Anything else — a bool from YAML
    1.1's `yes`, a mapping, a number — raises ``FieldSkipped``.
    """
    if value is None:
        return None
    if isinstance(value, str):
        entries = _split_tool_list(value)
    elif isinstance(value, list):
        entries = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, (list, dict, bool)):
                # `[yes]` is a YAML 1.1 bool, not a tool named "True"
                raise FieldSkipped(f"list entry is a {type(item).__name__}, not a tool name")
            text = str(item).strip()
            if text:
                entries.append(text)
    else:
        raise FieldSkipped(
            f"expected a comma-separated string or a list, got {type(value).__name__}"
        )
    return entries or None


def _coerce_optional_str(value: Any) -> Optional[str]:
    """Text field: a string passes; a YAML 1.1 scalar (bool, int, float, date)
    becomes its string form; a collection cannot be text and is skipped."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, dict, set, tuple)):
        raise FieldSkipped(f"expected text, got {type(value).__name__}")
    return str(value)


def _coerce_argument_hint(value: Any) -> Optional[str]:
    """`argument-hint: [file]` is Claude Code's documented idiom, and unquoted
    it parses as a YAML flow sequence. Restore the bracketed string rather
    than dropping the hint."""
    if isinstance(value, list):
        if any(isinstance(item, (list, dict)) for item in value):
            raise FieldSkipped("nested collection in argument hint")
        items = [str(item) for item in value if item is not None]
        if not items:
            return None
        return '[' + ', '.join(items) + ']'
    return _coerce_optional_str(value)


def normalize_declared_fields(value: Any) -> Optional[List[PlaybookField]]:
    """`parameters:` / `results:` → a list of :class:`PlaybookField`.

    Absent or an empty list → ``None``. Any rule broken by any entry raises
    ``FieldSkipped``, so the whole block drops — never a partial list that
    reads as complete.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise FieldSkipped(f"expected a list, got {type(value).__name__}")
    if not value:
        return None
    if len(value) > MAX_DECLARED_FIELDS:
        raise FieldSkipped(f"more than {MAX_DECLARED_FIELDS} entries")
    fields: List[PlaybookField] = []
    seen: set = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise FieldSkipped(f"entry is a {type(entry).__name__}, not a mapping")
        unknown = set(entry) - _DECLARED_ENTRY_KEYS
        if unknown:
            raise FieldSkipped(f"unknown key {sorted(map(str, unknown))[0]!r}")
        name = entry.get("name")
        if (not isinstance(name, str) or len(name) > MAX_DECLARED_NAME
                or not _DECLARED_NAME_RE.match(name)):
            raise FieldSkipped("name must be lower_snake_case, at most "
                               f"{MAX_DECLARED_NAME} characters")
        if name in seen:
            raise FieldSkipped(f"duplicate name {name!r}")
        seen.add(name)
        description = entry.get("description")
        if description is not None:
            if not isinstance(description, str):
                raise FieldSkipped("description must be text")
            description = description.strip()
            if "\n" in description or "\r" in description:
                raise FieldSkipped("description must be one line")
            if len(description) > MAX_DECLARED_DESCRIPTION:
                raise FieldSkipped(f"description over {MAX_DECLARED_DESCRIPTION} characters")
            description = description or None
        typ = entry.get("type")
        if typ is not None and (not isinstance(typ, str) or typ not in DECLARED_FIELD_TYPES):
            raise FieldSkipped("type must be one of: " + ", ".join(sorted(DECLARED_FIELD_TYPES)))
        fields.append(PlaybookField(name=name, description=description, type=typ))
    return fields


def _field(skill_md: Path, field: str, value: Any, normalize) -> Any:
    try:
        return normalize(value)
    except FieldSkipped as e:
        _report_skipped_field(skill_md, field, value, str(e))
        return None


def _source(skill_dir: Path) -> str:
    """trinity-enterprise#754: `platform` when the platform's marker is in the
    directory (the same `isfile` test the backend's managed-skill listing and
    the gate fingerprint use), else `agent`."""
    return "platform" if (skill_dir / PLATFORM_MARKER_FILENAME).is_file() else "agent"


def _approval(skill_md: Path, frontmatter: Dict[str, Any]) -> Optional[str]:
    """trinity-enterprise#754: `approval:` read exactly as the backend's
    `skill_packaging.extract_contract` reads it — a `trinity:` mapping first,
    then the flat key, the first non-null value winning — and kept only when
    it is in the closed set. Anything else (YAML 1.1 hands `yes` as a bool and
    an unquoted date as a date) is skipped and warned once."""
    block = frontmatter.get('trinity')
    sources = ([block] if isinstance(block, dict) else []) + [frontmatter]
    raw = next((s['approval'] for s in sources if s.get('approval') is not None), None)
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip().lower() in APPROVAL_VALUES:
        return raw.strip().lower()
    _report_skipped_field(skill_md, 'approval', raw,
                          'expected one of: ' + ', '.join(sorted(APPROVAL_VALUES)))
    return None


def _open_without_waiting(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK)


def _read_skill_md(skill_md: Path) -> Optional[str]:
    """The file's text, or None when what was opened is not a regular file.

    The scan runs on the server's event loop and the agent can replace the file
    at any moment, so it is opened without waiting (a FIFO would hold the open
    until someone writes) and checked on the open descriptor, not on its path.
    """
    with open(skill_md, encoding='utf-8', opener=_open_without_waiting) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None
        return f.read()


def scan_skills_directory(skills_dir: Path) -> List[SkillInfo]:
    """
    Scan a skills directory for subdirectories containing SKILL.md files.

    Returns list of SkillInfo objects sorted by name.

    SCOPE, stated because a caller cannot tell an empty result from an unscanned
    one (#2213): this walks ONE level and requires `SKILL.md` in each immediate
    subdirectory. Two things the agent can run are therefore invisible here —
    skills nested deeper, and skills provided by an installed PLUGIN (which live
    under the plugin's own cache, not under `.claude/skills/`).

    Enumerating plugin skills is deliberately OUT OF SCOPE for #2213 and needs its
    own change: it means reading the plugin cache layout, and it ships in the agent
    base image, so an instance only gets it after a base-image rebuild — old images
    would silently keep the old surface, which is the release-note trap ent#123
    already paid for once. The Workspace consequence is bounded and now honest: the
    `/` popup offers what this endpoint reports and says how many further playbooks
    exist without listing them, rather than implying the list is complete.
    """
    skills = []

    if not skills_dir.exists():
        return skills

    # Scan for subdirectories with SKILL.md
    for entry in skills_dir.iterdir():
        if not entry.is_dir():
            continue

        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue

        try:
            content = _read_skill_md(skill_md)
            if content is None:
                continue
            frontmatter = parse_yaml_frontmatter(content)

            # Each field is normalized on its own (#2850): a value the record
            # cannot represent drops THAT field to None and is warned once,
            # so the constructor below cannot raise on frontmatter content.
            name = _field(skill_md, 'name', frontmatter.get('name'), _coerce_optional_str) or entry.name
            description = _field(skill_md, 'description', frontmatter.get('description'), _coerce_optional_str)

            # Log if description is missing for debugging
            if not description:
                logger.debug(f"Skill '{name}' has no description in frontmatter")

            # Parse boolean fields properly
            user_invocable_raw = frontmatter.get('user-invocable', True)
            if isinstance(user_invocable_raw, str):
                user_invocable = user_invocable_raw.lower() in ('true', 'yes', '1')
            else:
                user_invocable = bool(user_invocable_raw)

            skill = SkillInfo(
                name=name,
                description=description,
                path=_display_path(skill_md),
                user_invocable=user_invocable,
                automation=_field(skill_md, 'automation', frontmatter.get('automation'), _coerce_optional_str),
                allowed_tools=_field(skill_md, 'allowed-tools', frontmatter.get('allowed-tools'), normalize_allowed_tools),
                argument_hint=_field(skill_md, 'argument-hint', frontmatter.get('argument-hint'), _coerce_argument_hint),
                has_schedule=False,  # TODO: Check if schedule exists for this skill
                source=_source(entry),
                dir=entry.name,
                approval=_approval(skill_md, frontmatter),
                script=_field(skill_md, 'script', frontmatter.get('script'), _coerce_optional_str),
                parameters=_field(skill_md, 'parameters', frontmatter.get('parameters'), normalize_declared_fields),
                results=_field(skill_md, 'results', frontmatter.get('results'), normalize_declared_fields),
            )
            skills.append(skill)

        except Exception as e:
            # Last resort — an unreadable file, not a bad field (those are
            # handled per field above and never reach here).
            logger.warning(f"Failed to parse skill at {skill_md}: {e}")
            # Still include the skill with minimal info
            skills.append(SkillInfo(
                name=entry.name,
                description=None,
                path=_display_path(skill_md),
                # #754: both come from the filesystem, so a card can still be
                # placed in its section when the file itself is unreadable.
                source=_source(entry),
                dir=entry.name,
            ))

    return skills


def _mark_run_refusals(skills: List[SkillInfo]) -> None:
    """trinity-enterprise#1382: on OpenCode, mark each skill a run would refuse
    for a shell line, keyed by its folder (the name a run resolves). Other
    runtimes are left as they were. A check that fails leaves the list
    unmarked; the refusal at run time still holds."""
    from ..state import agent_state

    if str(agent_state.agent_runtime or "").lower() != "opencode":
        return
    try:
        from ..services import opencode_runtime

        refused = set(opencode_runtime.shell_line_commands())
    except Exception as e:
        logger.warning(f"event=skills_shell_line_check_failed error={type(e).__name__}")
        return
    for skill in skills:
        if skill.dir in refused:
            skill.run_refusal = "shell_line"


@router.get("/api/skills", response_model=SkillsResponse)
async def list_skills():
    """
    List all available skills (playbooks) from the agent's skills directories.

    Scans:
    - .claude/skills/ (project skills)
    - ~/.claude/skills/ (personal skills)

    Returns skill metadata parsed from SKILL.md YAML frontmatter.
    """
    home_dir = Path('/home/developer')

    # Skills directories to scan. The server runs as `developer`, so in the
    # agent container both are one folder: it is scanned and named once.
    skill_paths = list(dict.fromkeys([
        home_dir / '.claude' / 'skills',
        Path.home() / '.claude' / 'skills'  # Personal skills
    ]))

    all_skills: List[SkillInfo] = []
    scanned_paths: List[str] = []

    for skills_dir in skill_paths:
        # Convert to relative path for display
        if skills_dir.is_relative_to(home_dir):
            display_path = str(skills_dir.relative_to(home_dir))
        else:
            display_path = str(skills_dir).replace(str(Path.home()), '~')

        scanned_paths.append(display_path)

        skills = scan_skills_directory(skills_dir)
        all_skills.extend(skills)

    # Remove duplicates (by name), keeping project skills over personal
    seen_names = set()
    unique_skills = []
    for skill in all_skills:
        if skill.name not in seen_names:
            seen_names.add(skill.name)
            unique_skills.append(skill)

    # Sort by name
    unique_skills.sort(key=lambda s: s.name.lower())
    _mark_run_refusals(unique_skills)

    return SkillsResponse(
        skills=unique_skills,
        count=len(unique_skills),
        skill_paths=scanned_paths
    )
