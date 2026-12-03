"""The one reader of a template's `runtime:` block (#4723).

A leaf with no imports, on purpose: agent creation (`crud.py`) and container
recovery (`lifecycle.py`) both call it, and many test harnesses load those two
modules with `services.agent_service.helpers` replaced by a stand-in. A reader
kept there would be a mock in every one of them.
"""
from __future__ import annotations


def template_runtime(template_data) -> tuple:
    """`(type, model)` as a parsed `template.yaml` declares them, each None when
    it is not declared (#4723).

    The ONE reader of a template's `runtime:` block. Agent creation from a
    `local:` template, creation from a `github:` template and container
    recovery all decide the container's `AGENT_RUNTIME` / `AGENT_RUNTIME_MODEL`
    from it, so the same template cannot give two runtimes depending on the
    path. The `github:` path used to read neither, and its agents started as
    Claude Code with no model whatever the template declared.

    `runtime:` is a mapping (`{type, model}`) or a bare string (the type). The
    type and the model come from one read, so a non-Claude model id is never
    paired with a Claude Code container because half the block was read: a
    template that could not be read declares neither. Blank and non-string
    values count as not declared. Nothing is lowercased or validated here;
    callers run `validate_runtime` / `validate_runtime_model` on the result.
    """
    if not isinstance(template_data, dict):
        return None, None
    block = template_data.get("runtime")

    def _text(value):
        return value.strip() if isinstance(value, str) and value.strip() else None

    if isinstance(block, dict):
        return _text(block.get("type")), _text(block.get("model"))
    return _text(block), None
