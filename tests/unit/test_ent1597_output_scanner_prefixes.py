"""The tool-output scanner redacts the extra key prefixes the platform names
(ent#1597, F2).

The response sanitizer already redacts a value starting with any prefix in
`TRINITY_EXTRA_SECRET_PREFIXES`; the tool-output scanner did not, so a
`printenv` in a turn put such a key in the model's context. The scanner runs
under `env -i` (its own env is empty by design), so the list reaches it the way
the rest of its config does: `write-runtime-config.py` runs as root at boot,
reads the container env (which the agent cannot change) and writes the
validated list into the root-owned 0444 runtime config the hook loads.

* the boot script carries the list into the runtime config, validated with the
  sanitizer's rule; an empty or missing list writes nothing;
* the scanner, run exactly as registered, redacts the `printenv`-style and bare
  forms of a made-up prefix; with an empty or missing list the output is
  unchanged.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import _ent787_hook_harness as H  # noqa: E402

pytestmark = pytest.mark.unit

_SCANNER = "output-scanner.py"
_PREFIX = "zqx_madeup_"
_KEY = _PREFIX + "Ab3" * 12
_BASELINE = H.REPO / "docker/base-image/hooks/guardrails-baseline.json"
# Built, not written out: the placeholder the scanner puts where a key was.
_HIDDEN = "[" + "REDACTED" + ":extra_prefix]"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the boot script ----------------------------------------------------------


@pytest.fixture
def boot(tmp_path, monkeypatch):
    script = _load("_write_runtime_config_1597", H.HOOKS / "write-runtime-config.py")
    monkeypatch.setattr(script, "BASELINE_PATH", str(_BASELINE))
    monkeypatch.setattr(script, "RUNTIME_PATH", str(tmp_path / "runtime.json"))
    monkeypatch.setattr(script, "ALLOW_LIST_PATH", str(tmp_path / "command-allow-list.json"))
    monkeypatch.delenv("AGENT_GUARDRAILS", raising=False)

    def run(prefixes):
        if prefixes is None:
            monkeypatch.delenv("TRINITY_EXTRA_SECRET_PREFIXES", raising=False)
        else:
            monkeypatch.setenv("TRINITY_EXTRA_SECRET_PREFIXES", prefixes)
        assert script.main() == 0
        return json.loads((tmp_path / "runtime.json").read_text())
    return run


def test_boot_writes_the_containers_prefixes_into_the_runtime_config(boot):
    assert boot(f" {_PREFIX} , other_pfx-")["extra_secret_prefixes"] == [_PREFIX, "other_pfx-"]


@pytest.mark.parametrize("raw", [None, "", " , ", "a", "1abc", "x" * 40, "bad prefix"])
def test_boot_writes_no_prefix_for_an_empty_missing_or_invalid_list(boot, raw):
    assert boot(raw).get("extra_secret_prefixes", []) == []


def test_the_agent_guardrails_override_cannot_set_the_prefixes(boot, monkeypatch):
    monkeypatch.setenv("AGENT_GUARDRAILS", json.dumps({"extra_secret_prefixes": ["sneaky_pfx_"]}))
    assert boot(None).get("extra_secret_prefixes", []) == []


def test_the_rule_matches_the_response_sanitizers():
    """One list, one rule: what the boot script keeps is what the agent
    server's sanitizer turns into a pattern."""
    script = _load("_write_runtime_config_1597b", H.HOOKS / "write-runtime-config.py")
    cs = _load("_agent_cs_1597", H.REPO / "docker/base-image/agent_server/utils/credential_sanitizer.py")
    raw = f"{_PREFIX},a,1abc,{'x' * 40},ok-pfx,bad prefix"
    kept = script._extra_secret_prefixes(raw)
    assert kept == [_PREFIX, "ok-pfx"]
    assert len(cs._extra_prefix_patterns(raw)) == len(kept)


# --- the scanner, run as registered -------------------------------------------


def _bash(stdout):
    return {"session_id": "s-1597", "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "tool_input": {"command": "printenv"}, "tool_use_id": "toolu_1597",
            "tool_response": {"stdout": stdout, "stderr": "", "interrupted": False,
                              "isImage": False, "noOutputExpected": False}}


def _scan(tmp_path, stdout, prefixes):
    config = json.loads(_BASELINE.read_text())
    if prefixes is not None:
        config["extra_secret_prefixes"] = prefixes
    cfg = tmp_path / "runtime.json"
    cfg.write_text(json.dumps(config))
    wrapper = H._WRAPPER.format(
        hooks=str(H.HOOKS), runtime=str(cfg), baseline=str(tmp_path / "no-baseline.json"),
        log=str(tmp_path / "guardrails.jsonl"), script=str(H.HOOKS / _SCANNER), over="{}")
    return subprocess.run([H.PYTHON, *H.registered_flags(_SCANNER), "-c", wrapper],
                          input=json.dumps(_bash(stdout)), env=H.registered_env(_SCANNER),
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("stdout", [
    f"HOME=/home/developer\nANTHROPIC_AUTH_TOKEN={_KEY}\nPATH=/usr/bin\n",
    f"{_KEY}\n",
    f'{{"token": "{_KEY}"}}',
])
def test_a_named_prefix_is_redacted_in_tool_output(tmp_path, stdout):
    result = _scan(tmp_path, stdout, [_PREFIX])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip(), "the scanner returned no rewrite"
    out = json.loads(result.stdout)["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    assert out == stdout.replace(_KEY, _HIDDEN)


@pytest.mark.parametrize("prefixes", [None, [], ["", "a"]])
def test_no_list_changes_nothing(tmp_path, prefixes):
    result = _scan(tmp_path, f"ANTHROPIC_AUTH_TOKEN={_KEY}\n", prefixes)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_a_prefix_inside_a_word_is_not_a_key(tmp_path):
    result = _scan(tmp_path, f"xx{_KEY}\n", [_PREFIX])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
