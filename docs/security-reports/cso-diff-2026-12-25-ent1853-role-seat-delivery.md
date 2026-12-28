# /cso --diff: feature/1853-seat-address-reaches-agent (abilityai/trinity-enterprise#1853)

Date 2026-12-25 · daily gate · diff against `b9977ae94` · not a full run.

Scope: a report or a message to `role:<id>` reaches the person seated in the role or, when nobody is, starts one one-way turn on the agent that holds the seat.

No new HTTP endpoint, MCP tool, WebSocket channel, table, dependency, workflow or Dockerfile change. New: two existing agent-callable routes (`POST /api/agents/{name}/reports`, `/messages`) can start a paid turn on another agent, and text written by one agent enters another agent's prompt through them.

## Findings

None at the daily gate. Two low-severity robustness points from the independent review are fixed on the branch: a large report was serialised on the event loop before the size check, and a failed insert used up the hourly budget.

## Checked, nothing found

- **ASI03, whose turn it is.** Only the sender's own agent key, naming its own running turn, starts one. The holder's row is attributed from that turn and rated by the platform's delegation rule; a public-link visitor's result runs as a shared turn. An ephemeral sender and a sender whose owner is a Workspace-only account reach nobody. The "may call" permission and the owner's access to the holder are both required.
- **Enumeration (Invariant #8).** "Nobody holds it", "you may not call it" and "another owner's agent holds it" are one body through the same reads. No answer of the two routes names the holder: the dispatch's own errors become fixed reason words.
- **ASI01 / ASI07, agent-written text in a prompt.** The platform's words come first; title, type, period and payload stand between the event-payload markers, both of which are stripped from the content. Credentials are scrubbed. The skill gate scans the text that is sent.
- **ASI08 / LLM10, loops and cost.** The call-chain limit holds on this path, the sender is not woken when the holder ends, 10 deliveries per sender and role per hour, 50,000 characters each, one run per identical send.
- **Deciding.** A holder is never among the people of a role, so it still answers no ask.
- **Failure directions.** An unreadable ephemeral flag, provider or turn refuses. The rate limiter and the idempotency store keep their documented fail-open.
- Secrets, addresses, hidden characters, private-feature text: none in the diff.

## Stated behaviour

Content that names a gated skill is held for approval. The gate then tells the sender what was decided and how the approved run ended, and names the agent, as for any call it holds. The sender already has permission to call that agent.

## Coverage gaps

- One independent reviewer read the branch; they ran no tests. No live agent was used: the live rows are still to run.
- Phases 3, 4, 5 and 8 have no overlap with the diff.

## Trend

First run on this branch.
