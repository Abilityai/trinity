"""Sample for test_ent1549_admitter_test_leak.py — never collected on its own
(no `test_` prefix). It does what `import main` does at collection time: the
edition's register() hands the dispatch seam a run-context admitter that
refuses any call it cannot match to a workflow run. A test inside the module
registers one more, the way a test that imports `main` lazily would."""
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import services.dispatch_admission_service as _DISPATCH  # noqa: E402


def _refuse(**_kw):
    return ("run_lookup_failed", "sample: no run to match this call to")


_DISPATCH.register_run_context_admitter(_refuse)  # collection time, like `import main`


def test_registers_one_inside_a_test():
    _DISPATCH.register_run_context_admitter(_refuse)
