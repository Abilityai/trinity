"""Journey J26: I make my self-serve instance private (trinity-enterprise#1420).

**Promise:** after my first result the assistant offers to make my instance
private. I install Tailscale, open the invitation it shows me once, check my
connection from this browser over Tailscale, and close the public door. A
minute later the address answers only with Tailscale on, the instance carries
a quiet "Private: Tailscale only" mark, and Settings reopens it.

**A skeleton, deliberately.** The routes are proven over a faked gateway in
the enterprise unit tests (`src/backend/enterprise/tests/test_1420_private_access.py`)
and the offer, the steps and the close gate by a mount
(`src/frontend/tests/unit/privateAccess1420.mount.spec.js`). None of that is a
real share accepted from an outside Tailscale account, a real proof over the
tailnet, or a door the pool closed. `strict=True` is the load-bearing half:
if this ever passes by accident the suite goes red.
"""
import pytest

pytestmark = pytest.mark.journey


@pytest.mark.xfail(
    strict=True,
    reason="J26 harness not built — abilityai/trinity-enterprise#1420. The "
           "walk needs a dev self-serve spare, the pool's share/close/reopen "
           "verbs (#1418 Step 0) and an outside Tailscale account.",
)
def test_j26_private_access_closes_and_reopens():
    """What this has to assert when it is built, in the person's own terms:

    1. on a self-serve instance with the gateway switch on, one card after the
       first result; "Not now" never brings it back, and a self-hosted
       instance shows nothing and makes no private-access call;
    2. "Make it private" → the record goes asked → invited within a minute;
       the invitation is shown once and appears in no log, mail or chat;
    3. Close is disabled until "Check my connection" passes from the browser
       over Tailscale; from the public address the check is refused by name;
    4. after Close the address answers nothing from the internet, the
       instance still opens over the share, and the nav bar shows the mark;
    5. "Reopen to the internet" in Settings brings the public address back
       and the mark goes.
    """
    raise AssertionError("not built")
