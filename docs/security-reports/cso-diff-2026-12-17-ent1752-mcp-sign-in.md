# /cso --diff — feature/1210-oauth-tier1 (abilityai/trinity-enterprise#1752)

Date 2026-12-17 · cso 1.2.3 · daily gate · diff against `dev` at `1b94cffba` · not a full run.

Scope: the public half of signing in to the MCP server as a person (requirements `mcp.md` §7.9): a provider slot, the one place where a sign-in token becomes a principal, the MCP server's pointer to the sign-in, a guarded fetch of a small document, the proxy routes and headers of the sign-in pages. The optional module that fills the slot was read with it; its report is kept with the module. Nothing is offered by this change: with no provider registered, a sign-in token is an unknown bearer and every address answers as before.

## Findings

Nothing open. Both were found by an independent read of the diff and are fixed on the branch.

| # | Sev | Conf | Category | Finding | State |
|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | shared-resource-held-by-a-stranger | The guarded fetch waited for the name server in the process's shared thread pool. Its time limit freed the request, not the thread (`src/backend/services/public_document.py`, `fetch`) | fixed on branch |
| 2 | LOW | 9/10 | secret-shape-missing-from-redaction | The new token and code were in none of the redaction lists (backend, agent server, output guard), so one pasted into a chat or printed in a log stayed readable | fixed on branch |

Exploit path for 1, before the fix: a stranger asks, again and again, for documents at names whose name server never answers. Each request ends after its limit and leaves a waiting thread behind. The shared pool also serves password checks and other blocking work, so those wait too. Fix: the lookups have four threads of their own. The test fills them with a resolver that never answers, with a shared pool of two threads, and requires an unrelated `asyncio.to_thread` to return; it was red before the fix and is red again with the fix taken out, or with a large pool.

Finding 2 needs a token to leak first, and the token is worth nothing at the API without the MCP server's internal secret. The shape is exact (`trinity_sit_`/`trinity_sic_`, the connection's id, 43 characters), so ordinary names that start the same way stay readable.

## Checked and clean

- **Who a token becomes.** One resolver, entered only for the token's own form, only together with `X-Internal-Secret`. A damaged token is refused there and reaches neither the JWT nor the MCP-key branch. The account is loaded by the core, not by the provider; suspension, the terms gate and agent access run on every request. A provider fault answers 503, never a principal.
- **What it opens.** `mcp_scope="oauth"` is in no allowlist (`ADMIN_GATE_SCOPES`, `PERSON_SCOPES`, `OPERATOR_SCOPES`), and the route fence answers 403 outside four routes. A test walks every route of the assembled app with an administrator's token: all refuse it at the fence, except three that also serve a stranger and answer as to a stranger, and seven that read a bearer themselves and refuse it.
- **The fence reads `request.scope["path"]`**, never `request.url.path` (quicklist row BadHost).
- **The run row.** Its key column can now hold a sign-in's id. Every reader of the column is listed by a test that fails on a new one; none treats the value as an MCP key id or joins it to the keys table.
- **The MCP server.** It adds the internal secret for this bearer only, to the backend address only, and follows no redirect. The pointer's address comes from configuration; a request's `Host` chooses among the configured addresses and never builds one. A session is bound to the sign-in and the person.
- **SSRF (guarded fetch).** HTTPS on 443 only, every resolved address checked, the connection pinned to the checked one, no redirect, a byte and a time limit, no cookies or credentials sent, and the administrator's trusted-network list is never read.
- **Pages.** The proxied paths drop the server block's headers and the pages send their own; the middleware keeps `X-Frame-Options: DENY` fixed.
- **P2 Secrets**: the added lines of both halves scanned for key prefixes, private keys, addresses and non-placeholder emails: none. **P3 Supply chain**: no dependency or lockfile change. **P4 CI**: one workflow changed, the public-docs guard, which now also reads the new seam file. **P5**: no image base, compose or migration change in the public half; the nginx change is the sign-in paths.
- **P7**: no new text from outside enters an agent's prompt. An app is named to agents and in records by its host, never by the name it gives itself. **P8**: hidden-character scan of the added lines: 0.
- **P9 A10, failure direction**: no provider, an unreadable offer or an unknown answer closes the sign-in; "could not ask" is 503 and never 401, so a good sign-in is not thrown away.
- **P10 STRIDE (delta)**: Spoofing: the token alone is worth nothing at the API. Tampering: none new. Repudiation: a run and its audit rows carry the sign-in's id under the account. Information disclosure: one answer for an unknown agent and one the person cannot use. Elevation: the scope is below every role. **P11**: no new store in the public half.

## Verification

- Changed code proved by breaking it: 235 single-line breaks in the two halves, each red in the end; files restored from copies. Every one that survived a first pass got a test.
- Pinned guards and the suites of the touched code, 690 files with CI's flags: 28,254 passed, 69 failed. An untouched copy of `dev` shows the same failures and some of its own, most of them because the copy has no `main` branch to compare with. One failing id is on the branch only, `test_ent689_readiness_gate.py::test_alembic_seed_matches_the_sqlite_track` with `alembic.op` unset: it passes alone and after every test file of this diff, and the diff touches no migration. An earlier run showed 21 tests red after one test of this diff, which left two replaced methods on the shared database object; fixed, and the same order is green.
- The MCP server's suite: 1,960 passed (878 outside `src/tools/`, where the sign-in tests are, and 1,082 in it; the second half was first run on 2026-12-18). The official MCP client library signed in to the real MCP server and the real backend as processes, by three ways, and the token was refused at the API and on every other route tried.
- Verifier: an independent fresh-context read that was given the code and the invariants, not the producer's conclusions.

## Coverage gaps

- The deployed path was not exercised: no image was built, and nginx and the tunnel were tested by configuration tests only.
- No dependency scanner ran, because no dependency changed.
- The audit host's own failures (missing packages, hook tests that need Linux, pin-parity tests) are the same on an untouched copy of `dev`; the pull request's CI regression diff is the authority for them.

Totals: 0 critical, 0 high, 1 medium, 1 low; open 0. Diff run: no trend.
