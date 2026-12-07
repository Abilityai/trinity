"""Tests for tests/lint_sys_modules.py (Issue #762).

Covers the lint's positive (must-flag) and negative (must-not-flag) cases,
plus the baseline-diff ratchet semantics. Synthetic source fixtures are
written to a tempdir and passed through the lint's AST machinery directly —
no subprocess, no real file walks.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from lint_sys_modules import (
    BASELINE_FILE,
    _check_file,
    _has_stubbed_module_names_helper,
    collect_findings,
    diff_against_baseline,
    findings_per_file,
    load_baseline,
    write_baseline,
)
import ast


# Override the backend-requiring autouse fixtures from package conftest;
# these are pure-unit tests of the lint script itself.
@pytest.fixture(scope="session")
def api_client():
    yield None


@pytest.fixture(autouse=True)
def cleanup_after_test():
    yield


def _check_source(src: str, tmp_path: Path, name: str = "test_sample.py") -> list:
    """Helper: write `src` to tmp_path/name and run the lint checker on it."""
    p = tmp_path / name
    p.write_text(textwrap.dedent(src))
    return _check_file(p)


# ---------------------------------------------------------------------------
# Positive (must-flag) cases
# ---------------------------------------------------------------------------


def test_bare_assign_is_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        sys.modules["foo"] = object()
        """,
        tmp_path,
    )
    assert len(findings) == 1
    assert "bare assignment to sys.modules" in findings[0].message


def test_bare_del_is_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        if "foo" in sys.modules:
            del sys.modules["foo"]
        """,
        tmp_path,
    )
    assert len(findings) == 1
    assert "bare `del sys.modules" in findings[0].message


def test_setdefault_is_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        sys.modules.setdefault("foo", object())
        """,
        tmp_path,
    )
    assert len(findings) == 1
    assert "setdefault" in findings[0].message


def test_pop_is_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        sys.modules.pop("foo", None)
        """,
        tmp_path,
    )
    assert len(findings) == 1
    assert "pop" in findings[0].message


def test_update_is_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        sys.modules.update({"foo": object()})
        """,
        tmp_path,
    )
    assert len(findings) == 1
    assert "update" in findings[0].message


def test_assign_inside_function_is_flagged(tmp_path):
    """Pollution from inside a test function/fixture also leaks across the
    session and must be flagged — the lint walks the whole AST, not just the
    module level."""
    findings = _check_source(
        """
        import sys

        def test_bad():
            sys.modules["foo"] = object()
        """,
        tmp_path,
    )
    assert len(findings) == 1


def test_multiple_violations_are_each_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        sys.modules["a"] = 1
        sys.modules["b"] = 2
        del sys.modules["c"]
        sys.modules.pop("d")
        """,
        tmp_path,
    )
    assert len(findings) == 4


# ---------------------------------------------------------------------------
# Negative (must-not-flag) cases
# ---------------------------------------------------------------------------


def test_monkeypatch_setitem_is_not_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        def test_good(monkeypatch):
            monkeypatch.setitem(sys.modules, "foo", object())
        """,
        tmp_path,
    )
    assert findings == []


def test_monkeypatch_delitem_is_not_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        def test_good(monkeypatch):
            monkeypatch.delitem(sys.modules, "foo", raising=False)
        """,
        tmp_path,
    )
    assert findings == []


def test_read_access_is_not_flagged(tmp_path):
    """Reading sys.modules (for guards or assertions) is fine."""
    findings = _check_source(
        """
        import sys
        def test_good():
            if "foo" in sys.modules:
                pass
            x = sys.modules.get("bar")
            assert "baz" in sys.modules
        """,
        tmp_path,
    )
    assert findings == []


def test_unrelated_subscript_is_not_flagged(tmp_path):
    findings = _check_source(
        """
        import os
        os.environ["FOO"] = "bar"
        del os.environ["FOO"]
        """,
        tmp_path,
    )
    assert findings == []


def test_conftest_file_is_allowlisted():
    """conftest.py files under tests/ are allowed — they are the canonical
    place for snapshot/restore primitives."""
    from lint_sys_modules import _is_allowlisted_file

    real_conftest = Path(__file__).resolve().parent / "conftest.py"
    assert _is_allowlisted_file(real_conftest) is True
    not_conftest = Path(__file__).resolve()
    assert _is_allowlisted_file(not_conftest) is False


def test_stubbed_module_names_helper_exempts_whole_file(tmp_path):
    """Files with both `_STUBBED_MODULE_NAMES` and `_restore_sys_modules`
    are quarantined snapshot/restore patterns — full-file exemption.
    Precedent: tests/unit/test_telegram_webhook_backfill.py."""
    findings = _check_source(
        """
        import sys
        import pytest

        _STUBBED_MODULE_NAMES = ["foo", "bar"]

        @pytest.fixture(autouse=True)
        def _restore_sys_modules():
            saved = {k: sys.modules.get(k) for k in _STUBBED_MODULE_NAMES}
            try:
                yield
            finally:
                for k, v in saved.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v

        # Still flagged ABSENT the helper, but exempt here:
        sys.modules["foo"] = object()
        """,
        tmp_path,
    )
    assert findings == []


def test_only_one_helper_marker_is_not_exempt(tmp_path):
    """Having only `_STUBBED_MODULE_NAMES` (no `_restore_sys_modules` fixture)
    is NOT enough — the lint requires both. Prevents bypass via a misleading
    constant name without an actual restore."""
    findings = _check_source(
        """
        import sys
        _STUBBED_MODULE_NAMES = ["foo"]
        sys.modules["foo"] = object()
        """,
        tmp_path,
    )
    assert len(findings) == 1


# ---------------------------------------------------------------------------
# Helper detection unit tests
# ---------------------------------------------------------------------------


def test_helper_detector_returns_true_for_both_markers():
    src = textwrap.dedent(
        """
        _STUBBED_MODULE_NAMES = []
        def _restore_sys_modules(): pass
        """
    )
    assert _has_stubbed_module_names_helper(ast.parse(src)) is True


def test_helper_detector_returns_false_for_only_constant():
    src = textwrap.dedent(
        """
        _STUBBED_MODULE_NAMES = []
        """
    )
    assert _has_stubbed_module_names_helper(ast.parse(src)) is False


def test_helper_detector_returns_false_for_only_function():
    src = textwrap.dedent(
        """
        def _restore_sys_modules(): pass
        """
    )
    assert _has_stubbed_module_names_helper(ast.parse(src)) is False


# ---------------------------------------------------------------------------
# Baseline / ratchet semantics
# ---------------------------------------------------------------------------


def test_baseline_blocks_new_violation_in_clean_file(tmp_path):
    """Even if the baseline lists 0 for a (synthetic) file, a new violation
    introduced there is flagged."""
    from collections import Counter

    current = Counter({"tests/test_new.py": 1})
    baseline = Counter()  # no prior violations
    new, retired = diff_against_baseline(current, baseline)
    assert len(new) == 1
    assert "+1" in new[0]
    assert retired == []


def test_baseline_allows_existing_count(tmp_path):
    from collections import Counter

    current = Counter({"tests/test_known.py": 3})
    baseline = Counter({"tests/test_known.py": 3})
    new, retired = diff_against_baseline(current, baseline)
    assert new == []
    assert retired == []


def test_baseline_reports_retired(tmp_path):
    from collections import Counter

    current = Counter({"tests/test_known.py": 1})
    baseline = Counter({"tests/test_known.py": 3})
    new, retired = diff_against_baseline(current, baseline)
    assert new == []
    assert len(retired) == 1
    assert "-2" in retired[0]


def test_baseline_blocks_growth_in_known_file(tmp_path):
    from collections import Counter

    current = Counter({"tests/test_known.py": 5})
    baseline = Counter({"tests/test_known.py": 3})
    new, retired = diff_against_baseline(current, baseline)
    assert len(new) == 1
    assert "+2" in new[0]
    assert retired == []


def test_baseline_roundtrip(tmp_path):
    """write_baseline + load_baseline should preserve the per-file counts."""
    from collections import Counter

    baseline_path = tmp_path / "baseline.txt"
    original = Counter({"tests/test_a.py": 2, "tests/test_b.py": 7})
    write_baseline(original, baseline_path)
    loaded = load_baseline(baseline_path)
    assert loaded == original


def test_baseline_skips_comments_and_blanks(tmp_path):
    baseline_path = tmp_path / "baseline.txt"
    baseline_path.write_text(
        textwrap.dedent(
            """
            # this is a comment
            3 tests/test_a.py

            # another comment
            5 tests/test_b.py
            """
        ).strip()
        + "\n"
    )
    loaded = load_baseline(baseline_path)
    assert loaded == {"tests/test_a.py": 3, "tests/test_b.py": 5}


# ---------------------------------------------------------------------------
# Repo-state invariant: the committed baseline matches what the lint sees
# ---------------------------------------------------------------------------


def test_committed_baseline_matches_current_repo_state():
    """If this test fails, someone changed test code without updating the
    baseline. Run `python tests/lint_sys_modules.py --regenerate-baseline`
    after intentional changes, or fix the new violation. Counts the legacy
    kinds only: patch.dict(sys.modules, ...) has its own baseline (#4971)."""
    import lint_sys_modules as lint

    current = findings_per_file(lint.legacy_findings(collect_findings()))
    baseline = load_baseline()
    diff_new, diff_retired = diff_against_baseline(current, baseline)
    assert diff_new == [], (
        "New or grown sys.modules violations found:\n"
        + "\n".join(diff_new)
        + "\nFix the offending lines or regenerate the baseline."
    )
    # We don't fail on retired-only — that means cleanup happened and
    # the baseline can be safely regenerated.


def test_lint_baseline_file_exists():
    assert BASELINE_FILE.exists(), (
        "tests/lint_sys_modules_baseline.txt must be committed. "
        "Generate with `python tests/lint_sys_modules.py --regenerate-baseline`."
    )


# ---------------------------------------------------------------------------
# Unguarded package eviction — the runner-killer class (trinity-enterprise#620)
# ---------------------------------------------------------------------------

_EVICT_UNGUARDED = '''
import sys, types
_STUBBED_MODULE_NAMES = ("agent_server",)
def _restore_sys_modules():
    pass
for _mod in list(sys.modules):
    if _mod == "agent_server" or _mod.startswith("agent_server."):
        sys.modules.pop(_mod, None)
'''

_EVICT_GUARDED = '''
import sys, types
_existing = sys.modules.get("agent_server")
if _existing is None or not any("x" in p for p in (getattr(_existing, "__path__", None) or [])):
    for _mod in list(sys.modules):
        if _mod == "agent_server" or _mod.startswith("agent_server."):
            sys.modules.pop(_mod, None)
'''


def test_unguarded_registry_scan_eviction_is_a_hard_finding(tmp_path):
    """Even with the snapshot/restore helper pair present — that pair proves the
    file cleans up after itself; the damage here is to a file collected
    EARLIER, at collection time, before any fixture runs."""
    findings = _check_source(_EVICT_UNGUARDED, tmp_path)
    hard = [f for f in findings if f.hard]
    assert len(hard) == 1
    assert "unguarded module-level sys.modules eviction loop" in hard[0].message


def test_guarded_registry_scan_eviction_is_not_flagged(tmp_path):
    findings = _check_source(_EVICT_GUARDED, tmp_path)
    assert [f for f in findings if f.hard] == []


def test_named_list_pops_are_not_the_eviction_class(tmp_path):
    """A loop over a fixed name list is the ordinary import-time stub shape —
    it never re-registers a package under a fresh object."""
    src = '''
import sys
_STUBBED_MODULE_NAMES = ("a", "b")
def _restore_sys_modules():
    pass
for _n in _STUBBED_MODULE_NAMES:
    sys.modules.pop(_n, None)
'''
    assert [f for f in _check_source(src, tmp_path) if f.hard] == []


def test_hard_findings_fail_main_before_the_baseline_is_consulted(monkeypatch, capsys):
    import lint_sys_modules as lint
    # main() prints paths relative to the repo root, so the fixture file lives
    # under tests/ (removed on exit; never collected — pytest is already running).
    p = Path(lint.TESTS_ROOT) / "unit" / "_tmp_evictor_fixture_2845.py"
    p.write_text(_EVICT_UNGUARDED)
    try:
        monkeypatch.setattr(lint, "collect_findings", lambda root=None: lint._check_file(p))
        assert lint.main([]) == 1
    finally:
        p.unlink(missing_ok=True)
    assert "never baselined" in capsys.readouterr().out


def test_the_live_tree_has_no_unguarded_registry_scan_eviction():
    """The rule, applied to the real tests/ tree. If this fails, nest the loop
    under the `_existing`/`__path__` guard (test_git_status_dual_ahead_behind.py)."""
    hard = [f for f in collect_findings() if f.hard]
    assert hard == [], "\n".join(f"{f.path}:{f.lineno}" for f in hard)


# ---------------------------------------------------------------------------
# #3390: `monkeypatch.delitem(sys.modules, <submodule>)` outside tests/unit/
# ---------------------------------------------------------------------------

_DELITEM_RULE = "monkeypatch.delitem of a submodule"


@pytest.mark.parametrize("call", [
    'monkeypatch.delitem(sys.modules, "services.docker_service", raising=False)',
    'mp.delitem(sys.modules, "db.schedules")',
    'monkeypatch.delitem(sys.modules, name=f"services.{x}")',
    'monkeypatch.delitem(sys.modules, mod, raising=False)',
], ids=["dotted literal", "any receiver", "keyword f-string", "loop variable"])
def test_delitem_of_a_submodule_is_flagged_outside_the_unit_island(tmp_path, call):
    findings = _check_source(
        f"""
        import sys
        def test_x(monkeypatch, mp, x, mod):
            {call}
        """,
        tmp_path,
    )
    assert [f.message.split(":")[0] for f in findings] == [_DELITEM_RULE]
    assert "module_split_guard.evict" in findings[0].message


def test_delitem_of_a_top_level_name_stays_allowed(tmp_path):
    """No parent package, so no attribute to leave behind."""
    findings = _check_source(
        """
        import sys
        def test_x(monkeypatch):
            monkeypatch.delitem(sys.modules, "database", raising=False)
        """,
        tmp_path,
    )
    assert findings == []


def test_the_unit_island_is_exempt(tmp_path, monkeypatch):
    """Its conftest repairs the package attribute after every test."""
    import lint_sys_modules as lint

    monkeypatch.setattr(lint, "SPLIT_HEALED_DIR", tmp_path)
    findings = _check_source(
        """
        import sys
        def test_x(monkeypatch):
            monkeypatch.delitem(sys.modules, "services.docker_service")
        """,
        tmp_path,
    )
    assert findings == []


def test_evict_is_not_flagged(tmp_path):
    findings = _check_source(
        """
        import module_split_guard
        def test_x(monkeypatch):
            module_split_guard.evict(monkeypatch, "services.docker_service")
        """,
        tmp_path,
    )
    assert findings == []


def test_the_snapshot_helper_pair_does_not_exempt_it(tmp_path):
    """The pair restores sys.modules entries, not the package attribute."""
    findings = _check_source(
        """
        import sys
        _STUBBED_MODULE_NAMES = ["services.docker_service"]
        def _restore_sys_modules():
            pass
        def test_x(monkeypatch):
            monkeypatch.delitem(sys.modules, "services.docker_service")
        """,
        tmp_path,
    )
    assert [f.message.split(":")[0] for f in findings] == [_DELITEM_RULE]


# ---------------------------------------------------------------------------
# #4971 (was #4972): `patch.dict(sys.modules, ...)` — its own strict baseline
# ---------------------------------------------------------------------------

_PATCH_DICT_RULE = "patch.dict of sys.modules"


def _kind(f):
    return getattr(f, "kind", "legacy")


def _patch_dict_findings(findings):
    return [f for f in findings if _kind(f) == "patch.dict"]


@pytest.mark.parametrize("src", [
    'with patch.dict(sys.modules, {"x": object()}):\n        pass',
    'with patch.dict("sys.modules", {"x": object()}):\n        pass',
    'with mock.patch.dict(sys.modules, {"x": object()}):\n        pass',
    'with unittest.mock.patch.dict(in_dict=sys.modules, values={}):\n        pass',
    'stack.enter_context(patch.dict(sys.modules, {"x": object()}))',
    'patcher = patch.dict(sys.modules, m)\n    patcher.start()',
], ids=["with", "string target", "mock.patch", "in_dict keyword", "ExitStack", "start()"])
def test_patch_dict_of_sys_modules_is_flagged(tmp_path, src):
    findings = _check_source(
        "import sys, unittest.mock\nfrom unittest import mock\nfrom unittest.mock import patch\n\n"
        f"def test_x(stack, m):\n    {src}\n",
        tmp_path,
    )
    assert [f.message.split(":")[0] for f in _patch_dict_findings(findings)] == [_PATCH_DICT_RULE]


def test_patch_dict_as_a_decorator_is_flagged(tmp_path):
    findings = _check_source(
        """
        import sys
        from unittest.mock import patch

        @patch.dict(sys.modules, {"x": object()})
        def test_x():
            pass
        """,
        tmp_path,
    )
    assert len(_patch_dict_findings(findings)) == 1


@pytest.mark.parametrize("src", [
    "from unittest.mock import patch as _patch\nimport sys\n\ndef test_x():\n    with _patch.dict(sys.modules, {}):\n        pass\n",
    "from unittest.mock import patch as p\nimport sys\n\ndef test_x():\n    with p.dict(sys.modules, {}):\n        pass\n",
    "import sys as _sys\nfrom unittest.mock import patch\n\ndef test_x():\n    with patch.dict(_sys.modules, {}):\n        pass\n",
    "from sys import modules\nfrom unittest.mock import patch\n\ndef test_x():\n    with patch.dict(modules, {}):\n        pass\n",
    "import sys\nfrom unittest.mock import patch\n\ndef test_x():\n    m = sys.modules\n    with patch.dict(m, {}):\n        pass\n",
    "import unittest.mock as um\nimport sys\n\ndef test_x():\n    with um.patch.dict(sys.modules, {}):\n        pass\n",
    "import sys\n\ndef test_x():\n    from unittest.mock import patch as local_patch\n    with local_patch.dict(sys.modules, {}):\n        pass\n",
], ids=["patch as _patch", "patch as p", "import sys as _sys", "from sys import modules", "m = sys.modules",
        "import unittest.mock as um", "function-local import"])
def test_aliased_spellings_are_flagged(tmp_path, src):
    assert len(_patch_dict_findings(_check_source(src, tmp_path))) == 1


def test_patch_dict_of_other_dicts_is_not_flagged(tmp_path):
    findings = _check_source(
        """
        import os, sys
        from unittest.mock import patch
        settings = {}

        def test_x():
            with patch.dict(os.environ, {"A": "1"}), patch.dict(settings, {"b": 2}):
                pass
            with patch.dict("os.environ", {"A": "1"}):
                pass
            patch.object(sys, "argv", [])
        """,
        tmp_path,
    )
    assert findings == []


def test_patch_dict_is_flagged_even_with_the_helper_pair_and_in_unit(tmp_path, monkeypatch):
    """The helper pair restores named entries; the damage is the clear-and-rebuild on exit, which it does not
    undo, and the unit island's split guard cannot repair a module first imported inside the block."""
    import lint_sys_modules as lint

    monkeypatch.setattr(lint, "SPLIT_HEALED_DIR", tmp_path)
    findings = _check_source(
        """
        import sys
        from unittest.mock import patch
        _STUBBED_MODULE_NAMES = ["x"]
        def _restore_sys_modules():
            pass
        def test_x():
            with patch.dict(sys.modules, {"x": object()}):
                pass
        """,
        tmp_path,
    )
    assert len(_patch_dict_findings(findings)) == 1


def test_patch_dict_in_a_conftest_is_flagged(tmp_path, monkeypatch):
    """The conftest allowlist covers the legacy mutations, not this rule."""
    import lint_sys_modules as lint

    monkeypatch.setattr(lint, "TESTS_ROOT", tmp_path)
    findings = _check_source(
        """
        import sys
        from unittest.mock import patch
        sys.modules["legacy"] = object()
        def fixture():
            with patch.dict(sys.modules, {"x": object()}):
                yield
        """,
        tmp_path,
        name="conftest.py",
    )
    assert [_kind(f) for f in findings] == ["patch.dict"]


def test_both_kinds_in_one_file_are_each_counted_once(tmp_path):
    """A hit on the new rule is added to the file's findings, never substituted for the legacy one."""
    findings = _check_source(
        """
        import sys
        from unittest.mock import patch
        sys.modules["foo"] = object()
        def test_x():
            with patch.dict(sys.modules, {"x": object()}):
                pass
        """,
        tmp_path,
    )
    assert sorted(_kind(f) for f in findings) == ["legacy", "patch.dict"]


def test_legacy_baseline_ignores_the_new_kind(tmp_path):
    findings = _check_source(
        """
        import sys
        from unittest.mock import patch
        sys.modules["foo"] = object()
        with patch.dict(sys.modules, {}):
            pass
        """,
        tmp_path,
    )
    legacy = [f for f in findings if not f.hard and _kind(f) == "legacy"]
    assert len(legacy) == 1
    assert len(_patch_dict_findings(findings)) == 1


class _World:
    """main() pointed at a throwaway tests/ tree: both baselines and every finding live under tmp_path."""

    def __init__(self, tmp_path, monkeypatch):
        import lint_sys_modules as lint

        self.lint = lint
        self.repo = tmp_path / "repo"
        self.tests = self.repo / "tests"
        (self.tests / "unit").mkdir(parents=True)
        self.legacy_baseline = self.tests / "lint_sys_modules_baseline.txt"
        self.patch_baseline = self.tests / "lint_sys_modules_patch_dict_baseline.txt"
        self.legacy_baseline.write_text("")
        monkeypatch.setattr(lint, "TESTS_ROOT", self.tests)
        monkeypatch.setattr(lint, "BASELINE_FILE", self.legacy_baseline)
        monkeypatch.setattr(lint, "PATCH_DICT_BASELINE_FILE", self.patch_baseline, raising=False)
        real_write = lint.write_baseline

        def write_baseline(counter, baseline_path=None):
            # main() must write the baselines it was pointed at, never the repo's own files.
            assert baseline_path is not None and Path(baseline_path).is_relative_to(tmp_path), baseline_path
            real_write(counter, baseline_path)

        monkeypatch.setattr(lint, "write_baseline", write_baseline)
        self.files = []
        monkeypatch.setattr(lint, "collect_findings",
                            lambda root=None: [f for p in self.files for f in lint._check_file(p)])

    def add(self, rel, n_patch_dict):
        body = "import sys\nfrom unittest.mock import patch\n\ndef test_x():\n" + "".join(
            "    with patch.dict(sys.modules, {}):\n        pass\n" for _ in range(n_patch_dict)) + "    pass\n"
        p = self.tests / rel
        p.write_text(body)
        self.files.append(p)

    def baseline(self, entries):
        self.patch_baseline.write_text("".join(f"{n} tests/{rel}\n" for rel, n in entries.items()))


def test_new_patch_dict_file_fails_main_naming_the_replacements(tmp_path, monkeypatch, capsys):
    w = _World(tmp_path, monkeypatch)
    w.baseline({})
    w.add("unit/test_new.py", 1)
    assert w.lint.main([]) == 1
    out = capsys.readouterr().out
    assert "tests/unit/test_new.py" in out
    for name in ("monkeypatch.setitem", "module_split_guard.evict", "MonkeyPatch.context"):
        assert name in out, out


def test_growth_in_a_baselined_file_fails_main(tmp_path, monkeypatch, capsys):
    w = _World(tmp_path, monkeypatch)
    w.baseline({"unit/test_known.py": 1})
    w.add("unit/test_known.py", 2)
    assert w.lint.main([]) == 1
    assert "1 → 2" in capsys.readouterr().out


def test_the_baselined_count_passes_main(tmp_path, monkeypatch, capsys):
    w = _World(tmp_path, monkeypatch)
    w.baseline({"unit/test_known.py": 2})
    w.add("unit/test_known.py", 2)
    assert w.lint.main([]) == 0, capsys.readouterr().out


@pytest.mark.parametrize("current", [1, 0], ids=["fewer", "none left"])
def test_patch_dict_baseline_refuses_a_stale_entry(tmp_path, monkeypatch, capsys, current):
    w = _World(tmp_path, monkeypatch)
    w.baseline({"unit/test_known.py": 2})
    w.add("unit/test_known.py", current)
    assert w.lint.main([]) == 1
    assert "only shrinks" in capsys.readouterr().out


def test_regenerate_lowers_but_never_raises_or_adds_a_patch_dict_entry(tmp_path, monkeypatch):
    w = _World(tmp_path, monkeypatch)
    w.baseline({"unit/test_lower.py": 2, "unit/test_raise.py": 2})
    w.add("unit/test_lower.py", 1)
    w.add("unit/test_raise.py", 3)
    w.add("unit/test_absent.py", 1)
    assert w.lint.main(["--regenerate-baseline"]) == 0
    assert load_baseline(w.patch_baseline) == {"tests/unit/test_lower.py": 1, "tests/unit/test_raise.py": 2}


def test_regenerate_leaves_the_legacy_baseline_free_of_the_new_kind(tmp_path, monkeypatch):
    w = _World(tmp_path, monkeypatch)
    w.baseline({"unit/test_x.py": 1})
    w.add("unit/test_x.py", 1)
    assert w.lint.main(["--regenerate-baseline"]) == 0
    assert load_baseline(w.legacy_baseline) == {}


def _git(repo, *args):
    import subprocess

    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
                               "PATH": __import__("os").environ["PATH"], "HOME": str(repo)}).stdout.strip()


def _committed_world(tmp_path, monkeypatch, entries):
    w = _World(tmp_path, monkeypatch)
    w.baseline(entries)
    _git(w.repo, "init", "-q")
    _git(w.repo, "add", "-A")
    _git(w.repo, "commit", "-qm", "base")
    return w, _git(w.repo, "rev-parse", "HEAD")


def test_base_ref_refuses_a_baseline_raised_with_its_source(tmp_path, monkeypatch, capsys):
    """Within one checkout a raised source plus a raised entry agree; against the base revision they do not."""
    w, sha = _committed_world(tmp_path, monkeypatch, {"unit/test_x.py": 1})
    w.baseline({"unit/test_x.py": 2})
    w.add("unit/test_x.py", 2)
    assert w.lint.main([]) == 0                      # the checkout alone cannot see it
    assert w.lint.main(["--base-ref", sha]) == 1
    assert "tests/unit/test_x.py" in capsys.readouterr().out


def test_base_ref_refuses_a_new_file_added_to_the_baseline(tmp_path, monkeypatch, capsys):
    w, sha = _committed_world(tmp_path, monkeypatch, {"unit/test_x.py": 1})
    w.baseline({"unit/test_x.py": 1, "unit/test_new.py": 1})
    w.add("unit/test_x.py", 1)
    w.add("unit/test_new.py", 1)
    assert w.lint.main(["--base-ref", sha]) == 1
    assert "tests/unit/test_new.py" in capsys.readouterr().out


def test_base_ref_accepts_a_paydown(tmp_path, monkeypatch, capsys):
    w, sha = _committed_world(tmp_path, monkeypatch, {"unit/test_x.py": 1})
    w.baseline({})
    w.add("unit/test_x.py", 0)
    assert w.lint.main(["--base-ref", sha]) == 0, capsys.readouterr().out


@pytest.mark.parametrize("ref", ["missing-file", "unknown-sha"])
def test_base_ref_that_cannot_be_read_skips_that_comparison_with_a_notice(tmp_path, monkeypatch, capsys, ref):
    w = _World(tmp_path, monkeypatch)
    _git(w.repo, "init", "-q")
    _git(w.repo, "add", "-A")
    _git(w.repo, "commit", "-qm", "before the baseline existed")
    sha = _git(w.repo, "rev-parse", "HEAD") if ref == "missing-file" else "0" * 40
    w.baseline({"unit/test_x.py": 1})
    w.add("unit/test_x.py", 1)
    assert w.lint.main(["--base-ref", sha]) == 0
    assert "skipped" in capsys.readouterr().out


def _write_padded(w, rel, n_patch_dict, edited_lines=0, rewritten=False):
    """A test file with `n_patch_dict` uses and 40 filler lines, so a small edit keeps git's rename pairing.
    `edited_lines` changes that many filler lines; `rewritten` changes all of them."""
    filler = "".join(
        f"# {'rewritten' if rewritten or i < edited_lines else 'filler'} line {i}\n" for i in range(40))
    body = filler + "import sys\nfrom unittest.mock import patch\n\ndef test_x():\n" + "".join(
        "    with patch.dict(sys.modules, {}):\n        pass\n" for _ in range(n_patch_dict)) + "    pass\n"
    p = w.tests / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    if p not in w.files:
        w.files.append(p)


def _commit(w, message):
    _git(w.repo, "add", "-A")
    _git(w.repo, "commit", "-qm", message)
    return _git(w.repo, "rev-parse", "HEAD")


def _renamed_world(tmp_path, monkeypatch, base_count):
    """A base revision with tests/unit/test_old.py holding `base_count` uses and its entry, committed."""
    w = _World(tmp_path, monkeypatch)
    _write_padded(w, "unit/test_old.py", base_count)
    w.baseline({"unit/test_old.py": base_count})
    _git(w.repo, "init", "-q")
    return w, _commit(w, "base")


def _move(w, old_rel, new_rel):
    (w.tests / new_rel).parent.mkdir(parents=True, exist_ok=True)
    _git(w.repo, "mv", f"tests/{old_rel}", f"tests/{new_rel}")
    w.files = [w.tests / new_rel if p == w.tests / old_rel else p for p in w.files]


def _paired(w, sha, old_rel, new_rel):
    """Whether git reports tests/<old_rel> renamed to tests/<new_rel> since `sha` (an R line)."""
    lines = _git(w.repo, "diff", "-M", "--name-status", sha, "HEAD").splitlines()
    return any(line.startswith("R") and line.split("\t")[1:] == [f"tests/{old_rel}", f"tests/{new_rel}"]
               for line in lines)


@pytest.mark.parametrize("edited_lines", [0, 8], ids=["pure move", "moved and edited"])
def test_base_ref_carries_a_renamed_files_entry_to_its_new_path(tmp_path, monkeypatch, capsys, edited_lines):
    """A file moved since the base keeps its allowance at the new path, as `git diff -M` pairs it."""
    w, sha = _renamed_world(tmp_path, monkeypatch, 2)
    _move(w, "unit/test_old.py", "integration/test_new.py")
    _write_padded(w, "integration/test_new.py", 2, edited_lines=edited_lines)
    w.baseline({"integration/test_new.py": 2})
    _commit(w, "move")
    assert _paired(w, sha, "unit/test_old.py", "integration/test_new.py")
    assert w.lint.main(["--base-ref", sha]) == 0, capsys.readouterr().out
    assert "tests/unit/test_old.py -> tests/integration/test_new.py" in capsys.readouterr().out


def test_base_ref_refuses_a_count_raised_at_a_renamed_path(tmp_path, monkeypatch, capsys):
    w, sha = _renamed_world(tmp_path, monkeypatch, 1)
    _move(w, "unit/test_old.py", "unit/test_new.py")
    _write_padded(w, "unit/test_new.py", 2)
    w.baseline({"unit/test_new.py": 2})
    _commit(w, "move and grow")
    assert _paired(w, sha, "unit/test_old.py", "unit/test_new.py")
    assert w.lint.main([]) == 0                      # the source and its entry grew together
    assert w.lint.main(["--base-ref", sha]) == 1
    assert "tests/unit/test_new.py: 1 → 2" in capsys.readouterr().out


@pytest.mark.parametrize("entry, rc", [(1, 0), (2, 1)], ids=["entry lowered", "entry left above reality"])
def test_a_renamed_file_with_fewer_uses_follows_the_stale_entry_rule(tmp_path, monkeypatch, capsys, entry, rc):
    w, sha = _renamed_world(tmp_path, monkeypatch, 2)
    _move(w, "unit/test_old.py", "unit/test_new.py")
    _write_padded(w, "unit/test_new.py", 1)
    w.baseline({"unit/test_new.py": entry})
    _commit(w, "move and pay down")
    assert _paired(w, sha, "unit/test_old.py", "unit/test_new.py")
    assert w.lint.main(["--base-ref", sha]) == rc, capsys.readouterr().out


def test_a_rename_below_the_similarity_threshold_counts_as_a_new_path(tmp_path, monkeypatch, capsys):
    """git pairs a rename at 50% similarity by default; below that it is a delete plus an add, as before."""
    w, sha = _renamed_world(tmp_path, monkeypatch, 1)
    _move(w, "unit/test_old.py", "unit/test_new.py")
    _write_padded(w, "unit/test_new.py", 1, rewritten=True)
    w.baseline({"unit/test_new.py": 1})
    _commit(w, "rewrite under a new name")
    assert not _paired(w, sha, "unit/test_old.py", "unit/test_new.py")
    assert w.lint.main(["--base-ref", sha]) == 1
    assert "tests/unit/test_new.py: 0 → 1" in capsys.readouterr().out


def test_a_shallow_checkout_reads_renames_against_the_base_tree(tmp_path, monkeypatch, capsys):
    """CI checks out one commit and fetches the base at depth 1, so the two share no merge base to diff from."""
    w, sha = _renamed_world(tmp_path, monkeypatch, 1)
    _move(w, "unit/test_old.py", "unit/test_new.py")
    w.baseline({"unit/test_new.py": 1})
    _commit(w, "move")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth=1", f"file://{w.repo}", str(clone))
    _git(clone, "fetch", "-q", "--no-tags", "--depth=1", "origin", sha)
    tests = clone / "tests"
    monkeypatch.setattr(w.lint, "TESTS_ROOT", tests)
    monkeypatch.setattr(w.lint, "BASELINE_FILE", tests / "lint_sys_modules_baseline.txt")
    monkeypatch.setattr(w.lint, "PATCH_DICT_BASELINE_FILE", tests / "lint_sys_modules_patch_dict_baseline.txt")
    w.files = [tests / "unit/test_new.py"]
    assert w.lint.main(["--base-ref", sha]) == 0, capsys.readouterr().out


class _NoGit:
    """A stand-in for the lint's `subprocess` that refuses every call, or only `git diff`."""

    SubprocessError = __import__("subprocess").SubprocessError

    def __init__(self, only_diff):
        self.only_diff = only_diff
        self.calls = []

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        if self.only_diff and "diff" not in cmd:
            return __import__("subprocess").run(cmd, **kwargs)
        raise OSError("git is not installed")


def test_without_base_ref_a_rename_is_checked_against_the_checkout_only(tmp_path, monkeypatch, capsys):
    w, sha = _renamed_world(tmp_path, monkeypatch, 1)
    _move(w, "unit/test_old.py", "unit/test_new.py")
    _commit(w, "move without moving the entry")
    fake = _NoGit(only_diff=False)
    monkeypatch.setattr(w.lint, "subprocess", fake)
    assert w.lint.main([]) == 1                      # the old entry is above reality, the new path has none
    out = capsys.readouterr().out
    assert "tests/unit/test_old.py: 1 → 0" in out and "tests/unit/test_new.py: 0 → 1" in out
    w.baseline({"unit/test_new.py": 1})
    assert w.lint.main([]) == 0, capsys.readouterr().out
    assert fake.calls == []


def test_a_rename_lookup_git_cannot_run_keeps_the_path_comparison(tmp_path, monkeypatch, capsys):
    w, sha = _renamed_world(tmp_path, monkeypatch, 1)
    _move(w, "unit/test_old.py", "unit/test_new.py")
    w.baseline({"unit/test_new.py": 1})
    _commit(w, "move")
    monkeypatch.setattr(w.lint, "subprocess", _NoGit(only_diff=True))
    assert w.lint.main(["--base-ref", sha]) == 1
    out = capsys.readouterr().out
    assert "tests/unit/test_new.py: 0 → 1" in out
    assert "renames since" in out and "skipped" in out, out


def test_committed_patch_dict_baseline_matches_the_tree():
    """Equality both ways: growth is a new use, and a lower count is a paydown to record in the same change."""
    import lint_sys_modules as lint

    path = Path(lint.TESTS_ROOT) / "lint_sys_modules_patch_dict_baseline.txt"
    assert path.exists(), "tests/lint_sys_modules_patch_dict_baseline.txt must be committed"
    current = findings_per_file(_patch_dict_findings(collect_findings()))
    assert current == load_baseline(path)
    assert current, "the tree has patch.dict(sys.modules, ...) uses today; an empty count means the matcher broke"
