"""Journey J27: I run a declared pipeline across my agents (trinity-enterprise#1550).

**Promise:** I declare the steps of a piece of work once (which agent runs
which playbook, after which step), each step's agent owner approves their
step, and every run I start moves step by step on the version it started on.
Each step is one playbook call; a step that cannot start waits and says why;
a step that fails stops the run with its reason; and the run's record names
who did what.

**A skeleton, deliberately.** The edition module's own tests prove the
declaration refusals, the station grants, the start and admit
compare-and-set on file SQLite and PostgreSQL, and the runner over a stubbed
dispatch; the public seam tests (`tests/unit/test_ent1550_*.py`) prove each
slot is inert without a provider; the MCP tool tests
(`src/mcp-server/src/tools/declared_pipelines.test.ts`) prove the door by key
scope. None of that is a real run whose steps are real playbook calls on real
agents. `strict=True` is the load-bearing half: if this ever passes by
accident the suite goes red.
"""
import pytest

pytestmark = pytest.mark.journey


@pytest.mark.xfail(
    strict=True,
    reason="J27 harness not built — abilityai/trinity-enterprise#1550. The "
           "walk needs a live stack with the edition module mounted, two "
           "agents with one playbook each and a second person who owns one "
           "of them.",
)
def test_j27_declared_pipeline_runs_station_by_station():
    """What this has to assert when it is built, in the person's own terms:

    1. I declare two steps on two agents; the step on my own agent is
       approved at save, the step on my colleague's agent waits and my
       colleague is asked; nothing can start until both are approved;
    2. a declaration that names a playbook the agent lacks, a cycle, or an
       agent I cannot open is refused by name and nothing is saved;
    3. I start a run (twice with the same key: one run); the first step runs
       as one playbook call on its agent, the second only after the first is
       accepted, and the run completes;
    4. with the second agent stopped, its step shows as held with a reason
       and runs once the agent is back, never twice;
    5. a call from inside a step to an agent the version does not name is
       refused by name and appears on the run's record;
    6. my colleague withdraws their approval: the open run stops at its next
       step with the reason, and the running call is not killed;
    7. an agent key cannot start, pause or cancel a run, and can record
       output only for its own live step;
    8. every act above is on the run's record and the audit log with the
       person or agent who did it.
    """
    raise AssertionError("not built")
