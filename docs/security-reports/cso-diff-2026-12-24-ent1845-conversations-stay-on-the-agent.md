# /cso --diff: fix/1845-gemini-conversation-growth (abilityai/trinity-enterprise#1845)

Date 2026-12-24 · daily gate · diff against `aa5365b85` · not a full run.

Scope: tracked conversations and documents are frozen in Git on an agent image that cannot keep an untracked file through a rebase; Git's refusal over such a file becomes one sentence for people; the session sweep removes Gemini CLI and Codex conversations nobody can continue; the Files policy covers the whole `.gemini/tmp/` folder.

No HTTP endpoint, MCP tool, WebSocket channel, dependency, workflow or Dockerfile change. New: one command the backend runs in the agent's container (the conversation prune), and one new wording of an existing platform alert.

## Findings (both fixed on the branch)

| # | Sev | Conf | Status | Evidence | Category | Finding | Phase | File |
|---|---|---|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | VERIFIED | SUPPORTED | agent-text-in-platform-alert | An agent could put its own words into a platform alert | P7 (ASI09) | `src/backend/services/sync_health_service.py` (`_observe_sync_failing`) |
| 2 | MEDIUM | 9/10 | VERIFIED | SUPPORTED | agent-text-blocks-event-loop | A crafted error text could hold the backend's event loop on every health poll | P9 (A10) | `src/backend/services/git_service/personal_files.py` (`explain_kept_file_refusal`) |

**1.** The recorded sync error comes from `.trinity/sync-state.json`, a file the agent writes. The alert took the whole text as its question when it held the words "keeps its own copy of". An agent could write a request with a link there and have it shown to the owner as the platform's own alert. A text over the queue's 16 KB limit would have been refused, so no alert was filed. Now the question is a fixed sentence (`KEPT_FILE_REFUSED`) with no word of the agent's. The excerpt stays in the alert's details, cut at 240 characters. Test: `test_a_forged_error_puts_no_words_into_the_alert`.

**2.** Two searches for a file name in Git's error cost about four times more when the text doubles, and the poller ran them on the event loop over the whole text. 63 KB, just under the agent server's 64 KB limit, held the loop for 0.65 s in the real poll function; one text of 280 KB took 24 s. Now only the first 8 KB is searched and the name in the sentence is cut at 200 characters. The 500-character limit on the recorded pull error, which the new sentence went around, applies again. Tests: `test_only_the_start_of_an_error_is_searched`, `test_the_name_in_the_sentence_is_cut`, `test_the_recorded_pull_error_keeps_its_limit`.

Nothing open.

## Checked, nothing found

- Same two patterns in the rest of the diff: the Push, Pull and adopt-main answers go through the same bounded function; the freeze policy only looks for a fixed phrase and gives fixed advice; the fleet health strings leave the error text out.
- Shell: every pattern and path in the new Git commands is quoted; file names travel NUL-separated. The prune gets an argument list, and only strict conversation ids.
- Deletion: the prune follows no link, removes only what it recognises in full after 24 idle hours, and removes nothing when the keep set, the agent's own id or the runtime cannot be read.
- What comes back from the container: counts only, in an exact shape. No name or text is logged.
- SQL: one new read through SQLAlchemy with bound values, for one agent.
- Files policy: narrower than before, and its three copies are identical.
- Secrets, addresses, hidden characters, private-feature text: none in the diff.

## Coverage gaps

- No independent reviewer read the branch for this report; both findings were proved by running the code.
- Phases 3, 4 and 5 have no overlap with the diff. Of phase 8 only the templates' `.gitignore` files are in it.

## Trend

First run on this branch.
