# /cso --diff: a person uses an agent from an app (abilityai/trinity-enterprise#1753)

**Date**: 2026-12-23 · **Scope**: the branch diff against `dev`, daily gate (8/10) · **Method**: static reading by an independent reviewer; the tests named in the pull request were run separately

**Result: no findings at the gate.**

## Traced and found sound

- The four connector routes for scope `oauth`: connector and access are read before branching; off, not shared and absent answer one 404 (`sign_in_no_access`).
- The agent list (`POST /api/mcp/validate?agents=1`) needs the MCP server's secret and a live sign-in token, and names that person's agents only. A read fault is a 503, never a shorter list.
- The codes for an agent that is not up are set after the access check, so they tell an outsider nothing.
- An agent name from an app is URL-encoded, and the exact-path fence refuses any other route.
- A signed-in person gets fixed sentences chosen by code; no raw backend error is passed on.
- With the connector off, a connector key's chat is refused before any claim, slot or row.

## Hardened on the way (below the gate)

- The app's name in the session log line can no longer hold an email address.
- An account made from a page open to the internet gets role `user` at the write itself, not after a check.

## Coverage gaps

- No dependency or lockfile change in the diff, so the supply-chain phase was not run.
- No live service was used.
