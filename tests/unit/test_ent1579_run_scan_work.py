"""The run-folder scan's reading is bounded in size (trinity-enterprise#1579).

`command_allow_list.run_hold` reads the agent's own text on every file-tool
write a turn makes. The file-tool guard runs it under a timeout of its own, so
the scan's reading is bounded in size and memory on any container, and the
guard holds the call once its own deadline passes:

  * no single piece the scan takes in at once is larger than one line
    (`RUN_LINE_MAX`), and a longer line, or a line that goes on past it,
    holds every file;
  * the characters the line reader takes in during one scan, every re-reading
    counted, stop at `RUN_READ_MAX`, and the whole scan holds every file past
    it;
  * a text of too many lines, a frontmatter too long or naming too many
    commands, and a program-configuration file too large hold every file
    before they are taken apart;
  * a folder is listed entry by entry and the listing stops at its bound;
  * a shell line too long for the quick look for a command is read whole,
    and the clock is looked at again before that look's work adds up;
  * a name held anywhere is matched against an entry in time bounded by the
    two lengths, however many `*` it has, with the answers it had before;
  * the folders above the paths a scan holds are counted before any is
    listed (each path's length times the folders in it, summed), and past
    `RUN_ABOVE_MAX` every file is held;
  * the guard's own work on the agent's files stops at `GUARD_LOCAL_SECONDS`
    and holds the call, and an owner's turn still goes on.

The work is counted, not timed: characters handed to the reader and to the
quick look, entries taken from a listing, characters of the folders listed
above the scripts, and peak allocation. Only the held-name
match is timed, against a limit thousands of times what it takes.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from services import command_allow_list as acl
from services import file_path_policy as policy

pytestmark = pytest.mark.unit

# The cases that run the scan under an address-space limit: only Linux enforces
# `RLIMIT_AS`.
under_a_memory_limit = pytest.mark.skipif(
    sys.platform != "linux", reason="RLIMIT_AS is enforced on Linux only")

_REPO = Path(__file__).resolve().parents[2]
_MODULE = _REPO / "src/backend/services/command_allow_list.py"
_HOOKS = _REPO / "docker/base-image/hooks"
P = "print('ok')\n"
KIB, MIB = 1024, 1024 * 1024
LINE = 64 * KIB          # the largest piece one reading step may take in
READ = 4 * MIB           # what one scan's line reader may take in, all told
SIZE = 8 * MIB - 64 * KIB   # one skill file, just under the scan's 8 MB


@pytest.fixture
def home(tmp_path):
    base = Path(os.path.realpath(tmp_path)) / "home"
    (base / ".claude/skills/report").mkdir(parents=True)
    return base


def put(home, rel, text=P):
    (home / rel).parent.mkdir(parents=True, exist_ok=True)
    (home / rel).write_text(text)


def skill(home, text):
    put(home, ".claude/skills/report/SKILL.md", text)


def cause(home):
    return acl.run_hold(str(home))[1]


def share_may(home, rel):
    folders = acl.run_hold(str(home))[0]
    path = f"{home}/{rel}"
    return policy.decide(policy.SHARE, policy.WRITE, path, str(home), run_dirs=acl.run_dirs_at(path, folders)).allowed


def shell(body):
    return "```bash\n" + body + "\n```\n"


# ---- the shapes: owner text with one enormous unit ------------------------------------------------------

def _lines(text, width):
    out, at = [], 0
    while at < len(text):
        cut = text.rfind(" ", at, at + width) if at + width < len(text) else len(text)
        cut = cut if cut > at else min(at + width, len(text))
        out.append(text[at:cut])
        at = cut + 1
    return "\n".join(out)


SHAPES = {
    "one_line_open_double_quote": lambda: ('python3 "' + "x y " * (SIZE // 4))[:SIZE],
    "one_line_of_escapes": lambda: ("python3 " + "\\ " * (SIZE // 2))[:SIZE],
    "one_word": lambda: "python3 " + "a" * (SIZE - 10),
    "one_line_quoted_tails": lambda: " ".join(f'"$W/t{i}/x.py"' for i in range(600_000))[:SIZE],
    "one_line_nested_four_deep": lambda: " ".join(
        f'"$(a "$(b "$(c "$(python3 d{i}/x.py)")")")"' for i in range(200_000))[:SIZE],
    "one_line_of_placeholders": lambda: ("python3 " + "<a [a " * (SIZE // 6))[:SIZE],
    "one_line_open_single_quote_in_code": lambda: shell("python3 -c '" + "x " * (SIZE // 2 - 20)),
    "lines_that_go_on": lambda: shell(("python3 x.py \\\n" * (SIZE // 15))[:SIZE - 20]),
    "assignments": lambda: shell("\n".join(f"V{i}=v{i}" for i in range(900_000))[:SIZE - 30] + '\npython3 "$V1"'),
    "frontmatter_of_command_keys": lambda: "---\n" + "".join(
        f"  command: python3 d{i}/x.py\n" for i in range(100_000)) + "---\nbody\n",
    "short_lines": lambda: "ab\n" * (SIZE // 3),
    "long_lines_same_script": lambda: _lines(("python3 tools/x.py " * 400_000)[:SIZE], 60_000),
    "lines_of_open_variables": lambda: _lines(("python3 " + "${a " * (SIZE // 4))[:SIZE], 200),
    "long_values_used_as_commands": lambda: shell(
        "\n".join(f'V="{"x " * 30_000}"' for _ in range(100)) + "\n" + "\n".join('"$V"' for _ in range(30_000))),
}

# Run in a child: the reader's tokenizers are wrapped to count what each call
# is handed, and the child reports the largest piece, the total, and the
# answer. A tree whose reading never ends is stopped by the timeout.
_CHILD = r"""
import json, resource, sys, tracemalloc, importlib.util
spec = importlib.util.spec_from_file_location("command_allow_list", sys.argv[1])
acl = importlib.util.module_from_spec(spec); sys.modules["command_allow_list"] = acl; spec.loader.exec_module(acl)
seen = {"largest": 0, "total": 0, "searched": 0}
class Counted:
    def __init__(self, rx, key): self.rx, self.key = rx, key
    def _take(self, text):
        if self.key == "searched":
            seen["searched"] = max(seen["searched"], len(text))
        else:
            seen["largest"] = max(seen["largest"], len(text)); seen["total"] += len(text)
    def finditer(self, text, *rest): self._take(text); return self.rx.finditer(text, *rest)
    def split(self, text, *rest): self._take(text); return self.rx.split(text, *rest)
    def search(self, text, *rest): self._take(text); return self.rx.search(text, *rest)
    def __getattr__(self, name): return getattr(self.rx, name)
for name in ("_RUN_TOKENS", "_RUN_CODE_TOKENS", "_RUN_SPLIT"):
    setattr(acl, name, Counted(getattr(acl, name), "read"))
for name in ("_RUN_HINT", "_RUN_COMMAND_PATH"):
    setattr(acl, name, Counted(getattr(acl, name), "searched"))
limit = int(sys.argv[3])
if limit:
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    tracemalloc.start()
folders, cause = acl.run_hold(sys.argv[2], resolve=True)
seen["peak"] = tracemalloc.get_traced_memory()[1] if limit else 0
seen["cause"] = cause
print(json.dumps(seen))
"""


def _scan_in_child(home, memory_limit=0):
    result = subprocess.run([sys.executable, "-I", "-S", "-c", _CHILD, str(_MODULE), str(home), str(memory_limit)],
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr[-400:]
    return json.loads(result.stdout)


@pytest.mark.parametrize("shape", list(SHAPES))
def test_the_reading_takes_in_one_line_at_a_time_and_stops_at_its_total(home, shape):
    skill(home, SHAPES[shape]())
    seen = _scan_in_child(home)
    assert seen["largest"] <= LINE
    assert seen["searched"] <= LINE
    assert seen["total"] <= READ + LINE
    assert seen["cause"] in (None,) + acl.RUN_NOT_KNOWN


@under_a_memory_limit
@pytest.mark.parametrize("shape", ["one_line_open_double_quote", "one_line_of_escapes", "one_line_of_placeholders",
                                   "short_lines", "assignments"])
def test_the_scan_of_eight_megabytes_of_text_stays_small_in_memory(home, shape):
    """Peak allocation, counted by `tracemalloc`, inside a 1 GiB address
    space: the size of the smallest memory limit an agent can be given."""
    skill(home, SHAPES[shape]())
    seen = _scan_in_child(home, memory_limit=1024 * MIB)
    assert seen["peak"] <= 64 * MIB


# ---- the folders above the scripts a text names ---------------------------------------------------------

DEEP = {
    "one_line_of_folders": lambda: shell(_fill("a/", LINE - 1)),
    "one_line_of_folders_after_a_colon": lambda: shell(_fill(":/", LINE - 1)),
    "one_line_of_folders_after_a_dash": lambda: shell(_fill("-/", LINE - 1)),
    "many_lines_of_folders": lambda: shell("\n".join(f"python3 b{i}/" + _fill("a/", 4000) + "x.py" for i in range(500))),
    "many_scripts_a_hundred_deep": lambda: shell("\n".join(
        f"python3 c{i}/" + "/".join(f"d{j}" for j in range(100)) + "/x.py" for i in range(1500))),
    "a_long_folder_then_a_thousand": lambda: shell("python3 " + "a" * 12_000 + "/" + "b/" * 1000 + "x.py"),
}

_ABOVE_CHILD = r"""
import json, resource, sys, tracemalloc, importlib.util
spec = importlib.util.spec_from_file_location("command_allow_list", sys.argv[1])
acl = importlib.util.module_from_spec(spec); sys.modules["command_allow_list"] = acl; spec.loader.exec_module(acl)
scan = acl.run_scan(sys.argv[2])
listed = {"chars": 0}
lock_dirs = acl.lock_dirs
def counted(*args, **kwargs):
    folders = lock_dirs(*args, **kwargs)
    listed["chars"] += sum(len(folder) for folder in folders)
    return folders
acl.lock_dirs = counted
resource.setrlimit(resource.RLIMIT_AS, (1024 << 20, 1024 << 20))
tracemalloc.start()
causes = [acl.run_hold(sys.argv[2], scan=scan)[1], acl.run_hold(sys.argv[2], resolve=True, scan=scan)[1]]
print(json.dumps({"causes": causes, "peak": tracemalloc.get_traced_memory()[1], "listed": listed["chars"]}))
"""


@under_a_memory_limit
@pytest.mark.parametrize("shape", list(DEEP))
def test_the_folders_above_the_scripts_are_counted_before_they_are_listed(home, shape):
    """Both answers the Files routes ask for (as named, and as the files
    really lie), inside a 1 GiB address space: the folders listed above the
    scripts a text names, and the peak allocation, stay small, and a text
    whose folders are past the bound holds every file. No folder above a
    path is longer than the path, so what is listed stays under twice the
    bound of 8 MiB."""
    skill(home, DEEP[shape]())
    result = subprocess.run([sys.executable, "-I", "-S", "-c", _ABOVE_CHILD, str(_MODULE), str(home)],
                            capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr[-400:]
    seen = json.loads(result.stdout)
    assert seen["listed"] <= 16 * MIB
    assert seen["peak"] <= 64 * MIB
    assert seen["causes"] == [acl.RUN_OVER_LIMIT, acl.RUN_OVER_LIMIT]


def _scan(**parts):
    return dict({"entries": [], "files": [], "tails": [], "names": [], "top": [], "declared": [], "in_home": False,
                 "error": None}, **parts)


def _work(home, *rels):
    return sum(path.count("/") * len(path) for path in (f"{home}/{rel}" for rel in rels))


@pytest.mark.parametrize("parts, rels", [
    ({"entries": [{"program": None, "script": "tools/x.py"}]}, ["tools/x.py"]),
    ({"entries": [{"program": ".venv/bin/python", "script": "tools/x.py"}]}, [".venv/bin/python", "tools/x.py"]),
    ({"entries": [{"program": None, "script": "jobs/../tools/x.py"}]}, ["tools/x.py"]),
    ({"files": ["notes/rules.md"]}, ["notes/rules.md"]),
    ({"declared": ["jobs"]}, ["jobs"]),
    ({"declared": ["jobs/run.sh"]}, ["jobs/run.sh"]),
    ({"entries": [{"program": None, "script": "a/x.py"}, {"program": None, "script": "b/c/y.py"}],
      "files": ["d/e.md"]}, ["a/x.py", "b/c/y.py", "d/e.md"]),
], ids=["script", "program_and_script", "script_as_its_folders_lie", "file", "declared_folder", "declared_script", "several"])
def test_the_bound_is_each_paths_length_times_its_folders_summed(home, monkeypatch, parts, rels):
    (home / "jobs").mkdir()
    scan = _scan(**parts)
    work = _work(home, *rels)
    monkeypatch.setattr(acl, "RUN_ABOVE_MAX", work)
    assert acl.run_hold(str(home), scan=scan)[1] is None
    assert acl.run_hold(str(home), resolve=True, scan=scan)[1] is None
    monkeypatch.setattr(acl, "RUN_ABOVE_MAX", work - 1)
    assert acl.run_hold(str(home), scan=scan)[1] == acl.RUN_OVER_LIMIT
    assert acl.run_hold(str(home), resolve=True, scan=scan) == (acl.run_every_file(str(home)), acl.RUN_OVER_LIMIT)


@pytest.mark.parametrize("line", [
    "python3 " + "a" * 60_000 + "/x.py",
    "python3 " + "/".join(f"part{j}" for j in range(40)) + "/x.py",
])
def test_a_script_in_a_long_or_deep_folder_within_the_bound_is_held_as_before(home, line):
    skill(home, shell(line))
    folder = line.split(" ", 1)[1].rsplit("/", 1)[0]
    held = acl.run_hold(str(home))
    assert held[1] is None
    assert f"{home}/{folder}" in held[0]


def test_a_text_naming_nineteen_hundred_scripts_is_within_the_bound(home):
    lines = [f"python3 tools/reports/quarterly/the_report_for_the_quarter_{i:04d}.py" for i in range(1900)]
    skill(home, shell("\n".join(lines)))
    scan = acl.run_scan(str(home))
    assert len(scan["entries"]) == 1900
    paths = [entry["script"] for entry in scan["entries"]]
    # In an agent's home, an eighth of the bound or less.
    assert _work("/home/developer", *paths) * 8 <= acl.RUN_ABOVE_MAX
    assert acl.run_hold(str(home), scan=scan)[1] is None


def test_the_hook_holds_a_shared_write_and_lets_the_owners_through_past_the_bound(hook, home, monkeypatch, capsys,
                                                                                  tmp_path):
    skill(home, DEEP["one_line_of_folders_after_a_colon"]())
    _guard, _lib, hacl = hook
    code, err, _took = _call(hook, home, monkeypatch, capsys, tmp_path, "notes/a.md", "share")
    assert code == 2
    assert hacl.run_cause_text(hacl.RUN_OVER_LIMIT) in err
    assert _call(hook, home, monkeypatch, capsys, tmp_path, "notes/a.md", "owner")[0] == 0


# ---- what is read below the bounds, and what holds every file above them -------------------------------

def test_a_line_just_under_the_limit_is_read(home):
    skill(home, shell("true " * ((LINE - 100) // 5) + "python3 tools/x.py"))
    put(home, "tools/x.py")
    assert cause(home) is None
    assert not share_may(home, "tools/x.py")
    assert share_may(home, "notes/a.md")


def test_a_line_past_the_limit_holds_every_file(home):
    skill(home, "The notes.\n" + "word " * (LINE // 5 + 10) + "\n")
    assert cause(home) == acl.RUN_OVER_LIMIT
    assert not share_may(home, "notes/a.md")


def test_lines_that_go_on_are_one_line(home):
    skill(home, shell("python3 \\\n  tools/x.py \\\n  --once"))
    put(home, "tools/x.py")
    assert cause(home) is None
    assert not share_may(home, "tools/x.py")
    assert share_may(home, "notes/a.md")


def test_lines_that_go_on_past_the_limit_hold_every_file(home):
    skill(home, shell(("true \\\n" * (LINE // 6 + 10)) + "true"))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_a_quoted_program_text_past_the_limit_holds_every_file(home):
    skill(home, shell("X='\n" + "\n".join("echo " + "x" * 400 for _ in range(190)) + "\n'"))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_a_quoted_program_text_across_lines_is_still_read(home):
    skill(home, shell("bash -c '\ncd tools\n./deploy\n'"))
    put(home, "tools/deploy", "echo\n")
    assert not share_may(home, "tools/deploy")
    assert share_may(home, "notes/a.md")


@pytest.mark.parametrize("ending", ["\n", "\r", "\x0b", "\x1c", "\u2028"])
def test_a_text_of_too_many_lines_holds_every_file(home, ending):
    skill(home, ("x" + ending) * 50_001)
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_a_long_text_of_ordinary_lines_is_read(home):
    skill(home, "The notes.\n" * 40_000 + shell("python3 tools/x.py"))
    assert cause(home) is None
    assert not share_may(home, "tools/x.py")


def test_a_windows_line_end_counts_as_one_line(home):
    skill(home, "The notes.\r\n" * 30_000 + shell("python3 tools/x.py").replace("\n", "\r\n"))
    assert cause(home) is None
    assert not share_may(home, "tools/x.py")


def test_a_text_of_too_many_windows_lines_holds_every_file(home):
    skill(home, "x\r\n" * 50_001)
    assert cause(home) == acl.RUN_OVER_LIMIT


# ---- the line filter: a shell line read when nothing hints at a run -------------------------------------

def _fill(unit, size):
    return (unit * (size // len(unit) + 1))[:size]


FILTERED = {
    "one_long_line": lambda: shell(_fill(" -&", 16 * KIB)),
    "one_line_of_six_thousand": lambda: shell(_fill(" -&", 6000)),
    "many_lines": lambda: shell("\n".join(_fill(" -&", 1500) for _ in range(200))),
    "many_short_lines": lambda: shell("\n".join(_fill(" -&", 200) for _ in range(3000))),
    "lines_of_a_thousand": lambda: shell("\n".join(_fill(" -&", 1000) for _ in range(400))),
    "lines_of_eighteen_hundred": lambda: shell("\n".join(_fill(" -&", 1800) for _ in range(200))),
    "lines_just_past_the_cap": lambda: shell("\n".join(_fill(" -&", 3000) for _ in range(50))),
}


@pytest.mark.parametrize("shape", list(FILTERED))
def test_the_line_filters_work_between_two_looks_at_the_clock_is_bounded(home, monkeypatch, shape):
    """One look for a command at the start of a shell line can cost up to the
    square of the line's length, so that is what is counted: a line too long
    for it is read instead, and the clock is looked at again before the
    filter's work adds up."""
    skill(home, FILTERED[shape]())
    since = {"work": 0, "most": 0, "longest": 0}
    filtered = acl._RUN_COMMAND_PATH

    class Counted:
        def search(self, text, *rest):
            since["work"] += len(text) ** 2
            since["most"] = max(since["most"], since["work"])
            since["longest"] = max(since["longest"], len(text))
            return filtered.search(text, *rest)

    monkeypatch.setattr(acl, "_RUN_COMMAND_PATH", Counted())
    over = acl._RunText.over

    def looked(self):
        since["work"] = 0
        return over(self)

    monkeypatch.setattr(acl._RunText, "over", looked)
    acl.run_scan(str(home))
    assert since["longest"] <= 2 * KIB
    # The look's work since the last look is under one look's worth of
    # weighted lines, plus the line that brought the look on.
    assert since["most"] <= 2 * 64 * acl.RUN_CHECK_EVERY


@pytest.mark.parametrize("line", [
    "true " + "-x " * 2000 + "; tools/deploy --prod",
    "x" * 5000 + " | tools/deploy",
])
def test_a_long_shell_line_naming_a_script_is_still_read(home, line):
    put(home, "tools/deploy", "echo\n")
    skill(home, shell(line))
    assert cause(home) is None
    assert not share_may(home, "tools/deploy")
    assert share_may(home, "notes/a.md")


# ---- a name held anywhere: one match against one entry ---------------------------------------------------

_GLOB_CHILD = r"""
import json, os, sys, importlib.util
spec = importlib.util.spec_from_file_location("command_allow_list", sys.argv[1])
acl = importlib.util.module_from_spec(spec); sys.modules["command_allow_list"] = acl; spec.loader.exec_module(acl)
home = sys.argv[2]
folders, cause = acl.run_hold(home, resolve=True)
names = [rx for _root, rx in acl.run_names(folders)]
print(json.dumps({
    "cause": cause,
    "held": acl.run_dirs_at(home + "/notes/a.md", folders),
    "listed": [name for name in sorted(os.listdir(home + "/notes")) if any(rx.match(name) for rx in names)],
}))
"""


def _match_in_child(home):
    try:
        result = subprocess.run([sys.executable, "-I", "-S", "-c", _GLOB_CHILD, str(_MODULE), str(home)],
                                capture_output=True, text=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        pytest.fail("matching the folder's entries against the held names did not finish in 30 s")
    assert result.returncode == 0, result.stderr[-400:]
    return json.loads(result.stdout)


@pytest.mark.parametrize("stars", [4, 8, 16])
def test_a_name_held_anywhere_is_matched_in_bounded_time_whatever_the_entry(home, stars):
    """However many `*` a held name has, one entry's long name is matched in
    about its length times the name's, and the answer is what it was."""
    held = "_".join(["*"] * stars) + ".py"
    skill(home, shell(f'python3 "$DIR"/{held}'))
    put(home, "notes/" + "_" * 250, "x")
    seen = _match_in_child(home)
    assert seen["cause"] is None
    assert f"{home}/notes" not in seen["held"] and seen["listed"] == []
    put(home, "notes/" + "_" * 200 + ".py", "x")
    seen = _match_in_child(home)
    assert f"{home}/notes" in seen["held"] and seen["listed"] == ["_" * 200 + ".py"]


def _glob_rx_as_before(glob):
    """The held-name pattern as it was first built, one `.*` per `*`: the
    reference the faster form has to agree with."""
    return re.compile("".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in glob) + r"\Z",
                      re.DOTALL)


GLOB_EDGES = ["", "*", "**", "***", "?", "*?", "?*", "*?*", "a*", "*a", "a*b", "a**b", "*a*", "*.py", "run_*.sh",
              "*_*_*.py", "a?c*", "*.*", ".*", "*\n*", "[a]*", "*\\*", "(a)*b", "a.b", "*a*a*a*a*", "?" * 4]
NAME_EDGES = ["", "a", "b", "ab", "aab", "a.b", "run_x.sh", "run_.sh", "x_y_z.py", "__.py", "_.py", "a\nb",
              "[a]x", "a\\b", "(a)xb", "aaaa", "abc", ".hidden", "a" * 40, "._.", "\n", "*", "?"]


def test_a_held_name_matches_exactly_the_entries_it_matched_before():
    import random

    pairs = [(glob, name) for glob in GLOB_EDGES for name in NAME_EDGES]
    rnd = random.Random(1579)
    for _ in range(20_000):
        glob = "".join(rnd.choice("ab_.**?\n\\[") for _ in range(rnd.randint(0, 9)))
        name = "".join(rnd.choice("ab_.\n*?") for _ in range(rnd.randint(0, 12)))
        pairs.append((glob, name))
    for glob, name in pairs:
        assert bool(acl._run_glob_rx(glob).match(name)) == bool(_glob_rx_as_before(glob).match(name)), (glob, name)
    # As `run_dirs_at` puts several together: one pattern, the same answers.
    for _ in range(2_000):
        globs = [g for g, _ in rnd.sample(pairs, 4)]
        name = rnd.choice(pairs)[1]
        joined = re.compile("|".join("(?:" + acl._run_glob_rx(g).pattern + ")" for g in globs), re.DOTALL)
        assert bool(joined.match(name)) == any(_glob_rx_as_before(g).match(name) for g in globs), (globs, name)


def test_the_reader_stops_at_its_total(home):
    skill(home, shell("\n".join("echo $" + "x" * (LINE - 100) for _ in range(70))))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_the_reader_answers_below_its_total(home):
    skill(home, shell("\n".join("echo $" + "x" * (LINE - 100) for _ in range(55)) + "\npython3 tools/x.py"))
    assert cause(home) is None
    assert not share_may(home, "tools/x.py")


@pytest.mark.parametrize("use", ['"$V"', 'python3 "$V"'])
def test_each_value_a_variable_is_given_counts_toward_the_total(home, use):
    value = "x" + "y" * (LINE - 100) if use.startswith("python3") else "x " + "y" * (LINE - 100)
    skill(home, shell("\n".join(f'V="{value}"' for _ in range(40)) + "\n" + (use + "\n") * 5))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_the_assignments_a_text_makes_count_toward_the_total(home):
    skill(home, shell("\n".join(f"V{i}=" + "y" * (LINE - 100) for i in range(70)) + '\nW=tools/x.py\npython3 "$W"'))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_code_another_command_runs_counts_toward_the_total(home):
    inner = "y" * (LINE // 2 - 100)
    skill(home, shell("\n".join(f'echo "$(echo "$(echo "$(echo {inner})")")"' for _ in range(30))))
    assert cause(home) == acl.RUN_OVER_LIMIT


LOOKED_OVER = "The notes say what was done today.\n" + ("The notes say what was done. " * 5 + "\n") * 20_000 + shell(
    "\n".join("true " * 30 for _ in range(20_000)))
ASSIGNED = shell("\n".join(f"V{i}=" + "y" * (LINE - 100) for i in range(70)) + '\nW=tools/x.py\npython3 "$W"')


@pytest.mark.parametrize("text", [LOOKED_OVER, ASSIGNED], ids=["looked_over", "assignments"])
def test_the_scan_looks_at_its_limits_as_it_goes(home, monkeypatch, text):
    """Between two looks at the clock and its other limits the scan handles
    at most about two lines, each gone over by at most two patterns,
    whether it reads a line or only looks it over."""
    skill(home, text)
    since = {"chars": 0, "most": 0}

    class Counted:
        def __init__(self, rx):
            self.rx = rx

        def _take(self, text):
            since["chars"] += len(text)
            since["most"] = max(since["most"], since["chars"])

        def search(self, text, *rest):
            self._take(text)
            return self.rx.search(text, *rest)

        def finditer(self, text, *rest):
            self._take(text)
            return self.rx.finditer(text, *rest)

        def split(self, text, *rest):
            self._take(text)
            return self.rx.split(text, *rest)

        def __getattr__(self, name):
            return getattr(self.rx, name)

    for name in ("_RUN_HINT", "_RUN_COMMAND_PATH", "_RUN_QUOTE_PARTS", "_RUN_TOKENS", "_RUN_CODE_TOKENS", "_RUN_SPLIT"):
        monkeypatch.setattr(acl, name, Counted(getattr(acl, name)))
    over = acl._RunText.over

    def looked(self):
        since["chars"] = 0
        return over(self)

    monkeypatch.setattr(acl._RunText, "over", looked)
    acl.run_scan(str(home))
    assert since["most"] <= 4 * LINE


def _frontmatter(body):
    return "---\nname: report\n" + body + "---\nReport.\n"


def test_a_frontmatter_command_is_read(home):
    skill(home, _frontmatter("hooks:\n  PreToolUse:\n    - command: python3 tools/x.py\n"))
    assert not share_may(home, "tools/x.py")
    assert share_may(home, "notes/a.md")


@pytest.mark.parametrize("body", [
    "description: >\n" + "  word word word word word word\n" * 2_000,         # more lines than are read
    "description: >\n" + ("  " + "word " * 40 + "\n") * 1_400,                  # more characters than are read
], ids=["lines", "characters"])
def test_a_frontmatter_longer_than_is_read_holds_every_file(home, body):
    skill(home, _frontmatter(body))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_a_long_frontmatter_within_the_bounds_is_read(home):
    skill(home, _frontmatter("description: >\n" + ("  " + "word " * 40 + "\n") * 900
                             + "hooks:\n  PreToolUse:\n    - command: python3 tools/x.py\n"))
    assert cause(home) is None
    assert not share_may(home, "tools/x.py")


def test_a_frontmatter_naming_more_commands_than_are_read_holds_every_file(home):
    skill(home, _frontmatter("".join(f"  - command: echo {i}\n" for i in range(17))))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_a_frontmatter_naming_a_few_commands_is_read(home):
    skill(home, _frontmatter("".join(f"  - command: echo {i}\n" for i in range(16))))
    assert cause(home) is None


def test_a_program_configuration_too_large_holds_every_file(home):
    put(home, ".mcp.json", json.dumps({"mcpServers": {}, "notes": ["x" * (LINE - 100)] * 20}))
    assert cause(home) == acl.RUN_OVER_LIMIT


@under_a_memory_limit
def test_a_large_program_configuration_stays_small_in_memory(home):
    put(home, ".mcp.json", "[" + "{}, " * (SIZE // 4) + "{}]")
    seen = _scan_in_child(home, memory_limit=1024 * MIB)
    assert seen["peak"] <= 64 * MIB


def test_a_program_configuration_is_read(home):
    put(home, ".mcp.json", json.dumps({"mcpServers": {"s": {"command": "python3", "args": ["tools/x.py"]}},
                                       "description": "x" * 1000}))
    assert not share_may(home, "tools/x.py")
    assert share_may(home, "notes/a.md")


# ---- listings ---------------------------------------------------------------------------------------------

class _Taken:
    """Counts the entries `os.scandir` hands out and the names `os.listdir`
    returns, for the duration of a test."""

    def __init__(self, monkeypatch):
        self.count = 0
        scandir, listdir = os.scandir, os.listdir
        taken = self

        class Listing:
            def __init__(self, path):
                self.inner = scandir(path)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                for entry in self.inner:
                    taken.count += 1
                    yield entry

            def close(self):
                self.inner.close()

        def counted_listdir(path="."):
            names = listdir(path)
            taken.count += len(names)
            return names

        monkeypatch.setattr(os, "scandir", Listing)
        monkeypatch.setattr(os, "listdir", counted_listdir)


def test_a_skills_folder_is_listed_only_up_to_its_bound(home, monkeypatch):
    for i in range(300):
        put(home, f".claude/skills/report/n{i}.txt", "x")
    taken = _Taken(monkeypatch)
    assert acl.run_scan(str(home), max_files=5)["error"] == acl.RUN_OVER_LIMIT
    assert taken.count <= 5 * 20 + 1 + len(acl.RUN_TEXT_DIRS)


def test_a_files_other_names_are_looked_for_entry_by_entry(home, monkeypatch):
    put(home, "tools/x.py")
    for i in range(300):
        put(home, f"crowd/n{i}.txt", "x")
    os.link(home / "tools/x.py", home / "crowd/y.py")
    monkeypatch.setattr(acl, "RUN_LINK_LOOK_MAX", 50)
    taken = _Taken(monkeypatch)
    assert acl.run_second_names(str(home / "tools/x.py"), str(home)) is None
    assert taken.count <= 51


def test_the_other_names_are_still_found(home):
    put(home, "tools/x.py")
    os.link(home / "tools/x.py", home / "notes-y.py")
    assert acl.run_second_names(str(home / "tools/x.py"), str(home)) == [str(home / "notes-y.py")]


def test_a_folder_too_large_to_list_holds_a_name_held_anywhere(home, monkeypatch):
    skill(home, 'cd "$WORK" && python3 run.py\n')
    for i in range(300):
        put(home, f"crowd/n{i}.txt", "x")
    monkeypatch.setattr(acl, "RUN_LIST_MAX", 50, raising=False)
    folders = acl.run_hold(str(home))[0]
    taken = _Taken(monkeypatch)
    held = acl.run_dirs_at(f"{home}/crowd/n1.txt", folders)
    assert taken.count <= 51
    assert f"{home}/crowd" in held


def test_a_folder_holding_the_name_is_found(home):
    skill(home, 'cd "$WORK" && python3 run.py\n')
    put(home, "work/run.py")
    put(home, "work/notes.md", "x")
    assert not share_may(home, "work/notes.md")
    assert share_may(home, "other/notes.md")


# ---- the guard's own deadline ---------------------------------------------------------------------------

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def hook():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        mp.setitem(sys.modules, "lib", lib)
        mp.setitem(sys.modules, "file_path_policy", _load("file_path_policy", _HOOKS / "file_path_policy.py"))
        mp.setitem(sys.modules, "command_allow_list", _load("command_allow_list", _HOOKS / "command_allow_list.py"))
        yield _load("_turn_tier_guard_1579w", _HOOKS / "turn-tier-guard.py"), lib, sys.modules["command_allow_list"]


def _call(hook, home, monkeypatch, capsys, tmp_path, rel, tier, tool="Write"):
    guard, lib, _acl = hook
    monkeypatch.setattr(guard, "HOME", str(home))
    monkeypatch.setattr(guard, "ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    monkeypatch.setattr(lib, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(guard, "log_event", lambda *a, **k: None)
    tool_input = {"file_path": f"{home}/{rel}", "content": "x"} if tool == "Write" else {"file_path": f"{home}/{rel}"}
    data = {"tool_name": tool, "tool_input": tool_input, "cwd": str(home)}
    monkeypatch.setattr(guard, "read_stdin_json", lambda: data)
    monkeypatch.setattr(guard, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": "exec-1"} if pid != 1 else {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"}))
    monkeypatch.setattr(guard, "ask_turn", lambda container, agent, run_: guard.Turn((tier, False, "person", None)))
    capsys.readouterr()
    started = time.perf_counter()
    with pytest.raises(SystemExit) as exc:
        guard.run_hook(guard.main)
    return exc.value.code, capsys.readouterr().err, time.perf_counter() - started


def _slow_scan(seconds):
    def run_hold(*args, **kwargs):
        stop = time.perf_counter() + seconds
        while time.perf_counter() < stop:
            pass
        return (), None
    return run_hold


def _stalled_scan(*args, **kwargs):
    """One call into the regular-expression engine that runs for seconds."""
    re.search(r"a*b", "a" * 200_000)
    return (), None


@pytest.mark.parametrize("scan", [_slow_scan(4.0), _stalled_scan], ids=["python", "one_engine_call"])
def test_a_shared_write_the_guard_cannot_clear_in_time_is_refused(hook, home, monkeypatch, capsys, tmp_path, scan):
    guard, _lib, hacl = hook
    monkeypatch.setattr(guard, "GUARD_LOCAL_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(hacl, "run_hold", scan)
    code, err, took = _call(hook, home, monkeypatch, capsys, tmp_path, "notes/a.md", "share")
    assert code == 2
    assert hacl.run_cause_text(hacl.RUN_OVER_LIMIT) in err
    assert took < 2.0


def test_an_owners_write_the_guard_cannot_clear_in_time_goes_on(hook, home, monkeypatch, capsys, tmp_path):
    guard, _lib, hacl = hook
    monkeypatch.setattr(guard, "GUARD_LOCAL_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(hacl, "run_hold", _slow_scan(4.0))
    code, _err, took = _call(hook, home, monkeypatch, capsys, tmp_path, "notes/a.md", "owner")
    assert code == 0
    assert took < 2.0


def test_an_ordinary_write_in_time_is_decided_as_before(hook, home, monkeypatch, capsys, tmp_path):
    before = signal.getsignal(signal.SIGALRM)
    skill(home, shell("python3 tools/x.py"))
    put(home, "tools/x.py")
    assert _call(hook, home, monkeypatch, capsys, tmp_path, "notes/a.md", "share")[0] == 0
    assert _call(hook, home, monkeypatch, capsys, tmp_path, "tools/x.py", "share")[0] == 2
    assert _call(hook, home, monkeypatch, capsys, tmp_path, "tools/x.py", "owner")[0] == 0
    assert _call(hook, home, monkeypatch, capsys, tmp_path, "tools/x.py", "share", tool="Read")[0] == 0
    # Nothing is left behind to fire later in the process.
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    # The handler that was there before the guard ran is there again.
    assert signal.getsignal(signal.SIGALRM) == (signal.SIG_DFL if before is None else before)


def test_the_deadline_does_nothing_once_the_work_is_done(hook):
    guard, _lib, _acl = hook
    assert guard.within_deadline(lambda: ["decided"], lambda: ["held"]) == ["decided"]
    guard._out_of_time(signal.SIGALRM, None)   # a late signal: no answer changes, nothing is raised


def test_the_guards_deadlines_add_up_to_less_than_its_registered_timeout(hook):
    """The local deadline, two platform requests at their socket timeout and
    a start-up allowance add up to less than the registered timeout. This is
    arithmetic on the configured values, not a measured time. The scan's own
    stop is at most half the guard's."""
    guard, _lib, hacl = hook
    registration = json.loads((_HOOKS / "managed-settings.d/60-turn-tier-guard.json").read_text())
    timeout = registration["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"]
    assert guard.GUARD_LOCAL_SECONDS + 2 * guard.HTTP_TIMEOUT_SECONDS + 5 <= timeout
    assert guard.GUARD_LOCAL_SECONDS >= 2 * hacl.RUN_SECONDS_MAX
