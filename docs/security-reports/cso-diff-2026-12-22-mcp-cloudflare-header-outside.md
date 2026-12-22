# /cso --diff — the MCP server's External MCP access gate and Cloudflare's request headers (2026-12-22)

**Scope**: commits `d4486da76..5ff7e0df9` against dev `3411f1378`: `src/mcp-server/src/external-access.ts`, `src/mcp-server/src/session-front.ts`, their tests, docs. Not a full run: no Docker pass, and no request was sent through a live tunnel.

**Result**: 1 finding, fixed on this branch before the first push. 0 open. The change only narrows a door.

## What changed in the attack surface
- No route, no schema, no dependency, no compose or nginx change.
- A request that the MCP server classes as inside by its socket address, and that carries `CF-Connecting-IP`, `Cf-Ray` or `CDN-Loop`, is treated as an outside caller: refused while External MCP access is off, served while it is on.
- The server behind the gate takes no header-count limit (`maxHeadersCount = 0`). Node's 16 KiB header size limit stays.

## Finding (fixed)
| # | Sev | Conf | Evidence | Finding | Where | Fixed in |
|---|---|---|---|---|---|---|
| 1 | MEDIUM | 8/10 | SUPPORTED on the gate, HYPOTHESIS through Cloudflare's edge | A request with more than 1,000 header lines loses its Cloudflare headers before the rule reads them, and is served as an inside caller | `session-front.ts::front()`, `external-access.ts::edgeHeader` | `e9b6f7bf5` |

- **Mechanism.** It depends on the Node version. Node 22.23.0 (the MCP server image on this date) and 24.16.0 keep the first 1,000 header lines of a request, drop the rest from `req.headers` and `req.rawHeaders` alike, and serve the request. Node 22.24 and 24.19 answer `431` (a reviewer's run), so there the finding does not apply. 1,000 short lines are about 6 KB, under the size limit.
- **Scenario.** The misrouted tunnel this change is about, with the switch off. An outside caller adds about 1,000 header lines that sort ahead of `Cdn-Loop`. The forwarder writes headers sorted by name (by reading its HTTP library, not run), so all three Cloudflare headers fall past line 1,000 and the request reaches the key check as an inside caller.
- **Shown.** On the real `front()` with the real peer rule: `403` with the headers present, `200` with 995 filler lines ahead of them. Not sent through Cloudflare: whether its edge forwards that many lines is not known, so the end-to-end path is a hypothesis.
- **Fix.** The captured server takes no header-count limit, so the rule sees every line on every version. A test sends the header as the last of 1,100 lines: `403` with the fix; without it, `200` on Node 24.16.0 and `431` on Node 22.24 and 24.19.

## Controls challenged
| Control | How it was challenged | Result |
|---|---|---|
| Restrict only | an outside peer with and without the headers stays outside; the only assignment is to off-box, and only when the peer rule said on-box. Mutation: the header looked for on every peer | held (red) |
| One answer for every reader | the class is stamped after the rule; the refusal, the stamped `x-trinity-peer-class` and the sign-in pointer read it; no other reader of the peer rule or the socket address exists in `src/mcp-server/src`. Mutations: the rule line removed, the stamp before the rule | held (red) |
| Presence only | each name alone, any letter case, an empty value, the header sent twice on the wire, a near name (`cf_ray`). Mutations: each name dropped, the value read | held (red) |
| A long request | finding 1. Mutation: Node's default count limit left in place | held (red) |
| The open paths stay open | `GET` / `HEAD /health` and `DELETE /mcp` with a header and the switch off | held |
| Session revival | its own requests return before the rule, but carry a per-process random marker compared in constant time, and their headers are built from scratch; a forged marker is stripped | held |
| Request forms | HTTP/1.0, an upgrade request, `Expect: 100-continue`, an absolute-form target, a forged `x-trinity-peer-class`: all `403` with the switch off | held |
| Failure direction | an inside address with a header and no verdict yet is held, then refused or served by the verdict; a failed read answers `503`, like any outside caller | held |
| The log line | a name from a fixed list of three and the socket address; no header value and no other request text. Mutation: the value in the line | held (red) |
| No inside caller sends the headers | agents (`docker/base-image/agent_server/services/trinity_mcp.py`), the backend's one caller, the scheduler (none), the helper MCP (another service), health checks (plain `wget` / `curl`): none sets any of the three | held |
| Hygiene | secret patterns in `base..HEAD`, invisible or bidi Unicode in changed files, the enterprise-docs guard pattern over added doc lines | none |

**Independent verifier**: a fresh-context agent was given the diff and the stated intent, not this run's conclusions, and asked to break it. It found finding 1, which was then reproduced here before the fix.

## Dropped candidates
- **The warning can be used up.** As first built, one request with a header from any inside address used up the single line per start. It is now one line per distinct inside address, for the first 8 after a start, so using it up takes eight inside addresses. The refusal does not depend on the line. Log-hiding class, excluded.
- **A forwarder that adds none of the headers.** A reverse proxy that is not behind Cloudflare, another tunnel product, or a raw TCP route through a tunnel, attached to the agent network, still counts as inside. Not introduced here; the diff narrows it. Stated in `docs/memory/architecture/security.md` §2a and in the user docs.
- **No header-count limit as a resource risk.** The 16 KiB header size limit bounds a request's header block and answers `431`.
- **An agent that sends one of the headers.** It puts itself under the switch and gains nothing.

## Coverage gaps
- No Docker pass (rule 8), and no request through a live tunnel: which of the three headers a tunnel request carries comes from Cloudflare's documentation.
- This run used Node 24.16.0. On the image's Node 22.23.0 only the header-count behaviour was probed, on a plain server; CI runs these tests on Node 22.
- Phase 3 scanners not run: no dependency change. Phases 4, 5, 6 and 11: no workflow, infrastructure, integration or data-store change in the diff.
