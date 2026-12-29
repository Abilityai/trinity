# Feature: Brain Orb — The Self-Rendering Mind (trinity-enterprise#58)

> **Type**: feature · P2 · `theme-ui-ux` · first child of the tighter-Cornelius-integration epic
>
> **One-line**: Capability-gated per-agent page that renders a Cornelius-class agent's live 3D knowledge-graph orb from data the agent produces in its own container, with live scope control and a client-held voice tile. **Shipped: Phase 1 (static render + read path) + Phase 2 (scope mount/unmount → re-export → live rebuild) + Phase 3 (client-held Gemini Live voice + read-only KB search) + Phase 4a (owner-gated KB-write actions: capture + link) + Phase 4b (voice-transcript capture + configurable post-session processing, #66) + the write→graph refresh loop (#67/#68).** Only `run_skill` (arbitrary headless exec from the orb) remains out of scope.

## Scope (and what is deferred)

The full issue describes voice (client-held Gemini Live), a scope mount→re-export→rebuild loop, KB-write actions, automatic transcript capture, and headless-skill injection. Delivered in self-contained, default-OFF phases:

- **Phase 1 — static render + read path.** First-party CSP-clean orb assets, gated route/tab, read-only `data.json` proxy.
- **Phase 2 — live scope control.** Button-driven scope mount/unmount → agent re-export → live in-place rebuild, via owner-gated broker + agent convention hooks. No Gemini/voice.
- **Phase 3 — client-held voice tile + read-only KB search.** The browser holds its own Gemini Live socket (ephemeral-token broker); visual tools + scope-by-voice run in-browser; a read-only `search` hook backs whole-vault lookup. KB WRITES stay off.
- **Phase 4a — owner-gated KB-write actions (capture + link).** Owner/admin-only capture-a-note and link-two-notes via a new broker `POST /action` route → an agent `~/.trinity/brain-orb/action` convention hook. Behind its own `BRAIN_ORB_WRITE_ENABLED` kill-switch, rate-limited, audit-logged, `Idempotency-Key`-deduped. Voice owners get capture/link folded into the locked manifest.
- **Phase 4b — voice-transcript capture + post-session processing (#66).** The mint enables Gemini `input/output_audio_transcription` (locked into the constrained token); `voice.js` buffers per-turn transcription into conversation events and, on `endConversation`, relays them to `orb.js` which POSTs `capture_transcript` (session-id = Idempotency-Key). The `action` hook renders a markdown transcript into `resources/inbox/Voice Conversations/` (ported from the original `transcript_io.py`). Optional **post-session processing**: `process_transcript` (or `capture_transcript {process:true}`) runs the agent's **configured prompt** (`~/.trinity/brain-orb/voice-postprocess.md` — configuring it is the opt-in) over the transcript via a **detached** `claude -p` (transcript piped on stdin — no shell string), writing a processed note. Mirrors `cornelius-internal/resources/agent-visualization/voice/`.
- **Write → graph refresh loop (#67 / #68).** Closes the loop so captured notes / links actually appear on the orb. `POST /brain-orb/refresh` (`OwnedAgentByName`, 200s, audited) → agent-server → the `action` hook's `refresh` verb reindexes + re-exports `data.json` (folds inbox notes + `_links.md` edges into the graph) → `orb.js` `refreshGraph()` refetches `/data` and rebuilds in place (same machinery as `setScope`). Auto-triggered after capture/link (voice writes debounced), plus a visible **"↻ integrate & refresh"** control + "integrating…" state + a "graph updated · +N notes, +M links" confirmation toast. The refresh **preserves the current selection** across the rebuild (snapshots the inspected node / highlighted group by ID, re-selects after) and **skips the rebuild entirely when nothing changed** so a no-op refresh never disturbs the selection (#72). After a capture it **auto-selects the newly-created note** once integrated — "add a node" focuses it, no separate "select it" step. **Hardened for real exporters (#103):** the pending auto-select tracks multiple keys (the H1 title AND the file stem from the capture's `path` — real exporters title inbox nodes by stem; `normTitle` now folds hyphens so stems match spoken titles); a refresh whose counts don't surface the note **polls `/data` briefly** (3×2.5s, cheap presence probe, rebuild only on appearance) instead of declaring "up to date" — covering async/net-zero exporters; a refresh arriving while one is running **joins the in-flight run and queues one follow-up** (never silently dropped); a failed refresh **keeps** the pending focus for the next attempt; and every backend error is surfaced (`postAction` maps FastAPI `detail` — e.g. 503 "Agent is not running" — into the toasts, and voice `capture_note` toasts created/failed so creation is never ambiguous).
- **Brain tab settings — post-voice-processing config (#73).** The Brain tab (`BrainPanel.vue`) is no longer a bare launch button: it carries a **"Post-voice processing"** section — an **on/off toggle** ("run a processing step after each voice session") + a **prompt editor**. Config is **agent-owned** (`~/.trinity/brain-orb/voice-postprocess.json` = `{enabled, prompt}`, legacy `.md` read-fallback); Trinity brokers it via `GET/PUT /api/agents/{name}/brain-orb/postprocess` (`OwnedAgentByName`, write-flag-gated, PUT audited) → agent-server direct file I/O. The `action` hook's `_spawn_postprocess` gates on `enabled` — off keeps the saved prompt but skips the `claude -p` (default OFF). Shown only when `brain_orb_write_available` + agent running.
- **Navigate/focus framing + link contract (#70 / #71).** `navigate_to_note`/`focusNode` frame the node **with its neighbours** (so a just-made link's other endpoint is on-screen) and derive the zoom distance from the selection's radius + angular spread (single note zooms in, cluster zooms out) — `frameNodes()`, replacing the old fixed 195/250. On a navigate-miss with an integration pending or running, it flushes/joins the refresh and retries so a just-created note is navigable — but waits a **bounded ~6s** (#103): a real-vault reindex can take minutes, and the voice tile's tool timeout is 8s, so past the bound it answers honestly ("still being folded in — it will be highlighted automatically") and the pending-focus auto-select lands it when the rebuild completes. The `action` hook's `link` verb **validates both endpoints exist** and returns a clear "note not found" error otherwise — no silent dangling references (agent-owned per Invariant #8; the orb surfaces the error).

**Still out of scope:** `run_skill` (arbitrary allow-listed headless exec from the orb) — the full exec surface with a template.yaml allow-list ceiling + #1083 detached-execution integration remains unbuilt; open a fresh issue if it's ever wanted.

## Phase 2 — live scope control

The orb's scope panel (the `S` key, un-hidden in Phase 2) lists the agent's vault scopes; toggling one mounts/unmounts it, the agent re-exports at the new scope (rewriting `data.json`), and the orb re-fetches `/data` and rebuilds **in place** (no reload). The old localhost voice proxy's per-start `X-Orb-Token` is replaced by the platform JWT (carried on the brokered fetches) + an owner gate on the mutation.

```
orb scope toggle → setScope(tokens)
  POST /api/agents/{name}/brain-orb/scope   (OwnedAgentByName; Bearer; body {tokens|mount|unmount})
    → agent-server POST /api/brain-orb/scope
        → runs ~/.trinity/brain-orb/scope  (stdin = body)  → mutate active set + re-export → rewrite data.json
        → stdout JSON {ok, active, nodes, edges}
  ← orb re-fetches GET .../brain-orb/data → applyData() rebuilds the graph in place

orb panel open → loadScopes()
  GET /api/agents/{name}/brain-orb/scopes   (AuthorizedAgentByName; Bearer)
    → agent-server GET /api/brain-orb/scopes → runs ~/.trinity/brain-orb/scopes → {active, available}
```

**Agent convention (Invariant #8 — agent owns scope state + generation):** the agent ships two executable hooks under `~/.trinity/brain-orb/` (mirrors `~/.trinity/pre-check`, #454) — `scopes` (prints `{active, available}` JSON) and `scope` (reads a `{tokens|mount|unmount}` JSON request on stdin, mutates the active set, re-runs its exporter, prints `{ok, active, nodes, edges}`). Trinity stays generic: the agent-server runs the hooks via **hardened async subprocess** (timeout-kill, 4 MB output cap, JSON-parse + non-zero-exit guards), and **404s when a hook is absent** (the agent doesn't support scope control → the orb's scope panel shows a degraded hint). The real Cornelius agent adopts the convention in its own repo — this PR ships the generic surface (like `pre-check`, `data_paths`, pipelines).

**Sweep-safe hook runs (#1501):** `_run_hook` registers the hook pid as a transient allowlist entry in the agent-server's `ProcessRegistry` for the duration of the run (removed in a `finally`; 300s TTL backstop against a missed removal) — a hook is a live agent-server child, and the #817 cgroup orphan sweep's hard-protect walk only goes UP the parent chain, so an unregistered 180s `refresh`/`scope` run reliably straddled a 30s periodic sweep and was SIGKILLed mid-run (exit -9 → 502 in the orb). The hook's own git/python children are covered transitively by the allowlist's ppid walk; a client disconnect now kills the hook deterministically instead of leaving it unprotected for the sweep. Shipped alongside: user `persistent-processes.allow` patterns protect the matched daemon's descendant tree (not just the bare pid), and Gemini's post-turn sweeps forward the registry allowlist instead of sweeping blanket. Regression-locked by `tests/unit/test_1501_hook_sweep_protection.py`.

**Auth split:** `GET /scopes` is `AuthorizedAgentByName` (read); **`POST /scope` is the only mutating brain-orb route and is `OwnedAgentByName`** (owner/admin) — body-capped at 64 KB, with a 200s backend timeout sitting just above the agent hook's 180s so a slow re-export surfaces as the agent's 504, not a premature one.

## Phase 3 — client-held Gemini Live voice tile + read-only KB search (#60)

The orb's voice tile (`#voiceTile`, un-hidden when voice is available) holds its **own** Gemini Live session **client-side**: the browser connects DIRECTLY to `wss://generativelanguage.googleapis.com` and streams mic/playback inside the same-origin iframe. Trinity never proxies the audio. This is a deliberate design choice (distinct from Trinity's backend-proxied workspace voice, VOICE-001) — it keeps the voice→tool→orb loop entirely in the browser.

```
voice tile Start → (voice iframe) requests a token from the parent orb page
  orb.js POST /api/agents/{name}/brain-orb/voice-token   (AuthorizedAgentByName; Bearer JWT; rate-limited)
    → brain_orb_voice_service.mint_voice_token()
        v1alpha genai.Client.auth_tokens.create(CreateAuthTokenConfig(
            uses=1, new_session_expire_time≈60s, expire_time=VOICE_MAX_DURATION,
            live_connect_constraints=LiveConnectConstraints(model=VOICE_MODEL, config=<LOCKED: prompt+voice+tools>)))
    ← {ephemeral_token, model, voice_name, expires_at, tools:[…]}   (field is NOT `token`)
  orb.js relays {token,model,…} to the voice iframe over postMessage  (JWT stays in orb.js)
  voice iframe → wss://…/v1alpha.GenerativeService.BidiGenerateContentConstrained?access_token=<token>
                 setup = {model}    (config is locked in the token)

Gemini toolCall → voice iframe → postMessage 'orb-tool' → orb.js ORB_TOOLS[name]() runs in-browser
                → 'orb-tool-result' → voice iframe → tool_response back to Gemini   (no server hop)
  · visual tools (highlight/navigate/list/…)  — pure Three.js, in-browser
  · mount_scope/unmount_scope                  — reuse the Phase-2 POST /scope broker
  · navigate_to_note vault fallback            — POST /brain-orb/tool → agent ~/.trinity/brain-orb/search
```

**Why client-held is safe without proxying audio:** the security envelope is the ephemeral token's own constraints, minted server-side — model-locked, whole-config-locked (so the browser can't widen the tool surface), single new-session use, and a short expiry. Trinity's only job is the JWT gate on the mint + a per-(user,agent) rate limit. No Redis ticket/intent dance (that pattern authenticates a socket back to *Trinity's* `/ws`; here the browser talks to Google).

**The JWT relay (three documents deep):** the voice tile is a nested iframe (host `AgentBrainOrb.vue` → `/brain-orb/index.html` → `voice/orb.html`) and must never hold the platform JWT. So the **orb page** (which received the JWT via the Phase-1 postMessage handshake) mints the token and relays only the short-lived Google token down to the voice iframe. Reconnect (the token is `uses=1`) re-requests a fresh token through the same relay.

**Writes stay off by construction (KB writes are a later child):** (1) the locked tool manifest declares only read/visual/scope tools — the browser cannot add `capture_note`/`find_connections`/`synthesize_insights`; (2) there is no `/session` route, so orb.js's `initActions()` keeps `ACTIONS.enabled=false` and the write panel stays hidden; (3) the voice-token field is `ephemeral_token`, never `token` (a `token` would flip `ACTIONS.enabled` on). Regression-locked by `tests/unit/test_brain_orb.py`.

**Read-only KB search:** `POST /api/agents/{name}/brain-orb/tool` (`AuthorizedAgentByName` — read) proxies to the agent-server `POST /api/brain-orb/tool`, which runs the agent's `~/.trinity/brain-orb/search` hook (a third convention sibling next to `scopes`/`scope`) via the same hardened `_run_hook` runner. Scope-aware and read-only by hook contract (fails closed to the core scope when none is mounted); 404 when the agent ships no `search` hook (the orb degrades to in-graph search).

**What the `search` hook is sent (hook-author contract).** `search` is the one read-tier Brain Orb hook that takes request input (`scopes` is read tier too, and takes none): everyone the agent is shared with can call it, and the hook is the agent repository's own script. The backend therefore never forwards the raw body. `services/brain_orb_query.normalise_tool_request` rebuilds it as `{query, limit?}` and nothing else: `query` is required text, not empty once cleaned, cut at 512 characters; `limit`, sent only when the caller gave one, is a whole number 1–50; every other field is dropped, so a hook cannot be handed an option the platform does not know. Cleaned text has no control or format characters, no backslash, backtick or `$` (each becomes a space), typographic quotes in place of `'` and `"`, collapsed whitespace and no leading dash. Because `'` and `"` arrive as `’` and `”`, a hook that matches text (a note title, a keyword scan) should treat both forms of each quote as equal, or a title such as `Bob's notes` will not match. A body that is not such an object is `400` before the agent is called. A hook must still treat `query` as untrusted text: pass it as an argument or on stdin, never splice it into a shell or interpreter source string. The platform's cleaning is a second fence, and it does not reach a caller inside the agent container.

**CSP / assets (no nginx change):** `connect-src` already allows bare `wss:`, so the direct browser→Gemini socket needs no CSP edit. `script-src 'self'` means the Gemini client is **hand-rolled** (no vendored SDK), the voice logic is externalized to `voice/voice.js`, and the mic AudioWorklet ships as a same-origin `voice/mic-worklet.js` (a `blob:` worklet would be blocked). The standalone Cornelius page's **hardcoded API key is stripped**; its **p5.js audio-reactive voice orb is retained but vendored locally** (`voice/vendor/p5.min.js`, no `eval`/`Function` → CSP-clean) instead of CDN-loaded — the output audio is routed through an `AnalyserNode` so the orb pulses with Cornelius's speech. The host iframe carries `allow="microphone"` so the nested `getUserMedia` resolves.

**Voice orb animation:** the voice tile renders its own audio-reactive orb (a p5 smoke/core sketch) that breathes when idle and pulses with the spoken audio (`enqueueAudio` connects each output buffer through `outAnalyser`). It was briefly cut with the CDN p5 removal and then restored by vendoring p5 locally — a separate visualization from the main three.js knowledge orb.

**Voice gating:** the platform flag `brain_orb_voice_available` = `base && voice && GEMINI_API_KEY` (default OFF; flags runtime-resolved since #85, see Gating) — **distinct** from the static `brain_orb_available` (which has no Gemini dependency). The orb un-hides the voice tile only when the host passes `voiceAvailable:true` in the init handshake (platform flag) AND the agent is brain-orb-capable. The mint route is independently gated on `base && voice` (404 when either is off, 503 when no key), so the flag is UI-only and can't be bypassed.

**SDK bump (required — the pinned SDK lacked ephemeral tokens):** `google-genai==1.12.1` has **no `auth_tokens` attribute**, so the mint 502'd on the shipped backend; the pin is bumped to **`1.63.0`** (`docker/backend/Dockerfile`). Verified in the local stack: `POST /voice-token` returns a real `auth_tokens/…` token with the model+voice locked and the 11 read/visual/scope tools (zero write tools, no bare `token` field), and `services/gemini_voice.py` (the existing backend-proxied VOICE-001 path) still imports cleanly under 1.63. **Pre-merge:** a live VOICE-001 smoke test (an actual browser voice session) confirming the bump didn't regress `aio.live.connect`.

**Residual /verify-only risk (documented):** the exact ephemeral-token **browser** handshake (`BidiGenerateContentConstrained` + `access_token=` + v1alpha) is only verifiable against the live Gemini API from a real browser — mirror the SDK's `live.py` Constrained path (setup = `{model}` only, config deleted). Non-blocking function calling for the 180s scope re-export (now available on 1.63) should be confirmed in the same spike. A real agent must ship an executable `~/.trinity/brain-orb/search` hook.

## Phase 4a — owner-gated KB-write actions (capture + link, #61)

The orb's action panel (`#actions`, the `A` key) and the inspector "connect" affordance — hidden since Phase 1 — are un-hidden and rewired from the dead standalone voice-proxy (`VOICE_PROXY+'/session'|'/action'` + `X-Orb-Token`) to the platform broker with Bearer JWT. Two write verbs: **capture** (a note into the agent's inbox) and **link** (`[[wikilink]]` two notes). `run_skill` (exec) + transcript capture are Phase 4b (#66) — deliberately out.

```
orb action (capture / link, or a voice capture_note/link_notes tool call)
  orb.js postAction(type,args)
    POST /api/agents/{name}/brain-orb/action   (OwnedAgentByName; Bearer; Idempotency-Key: <uuid>)
      body {action:"capture"|"link", ...}
    → routers/agent_brain_orb.py:
        _require_write_enabled()            # BRAIN_ORB_WRITE_ENABLED (distinct kill-switch)
        enum-validate action ∈ {capture, link}   # run_skill/capture_transcript → 400 (never forwarded)
        idempotency begin(scope=agent:{name}, key=action:{Idempotency-Key})   # replay → snapshot / 409 in-flight
        rate_limiter.enforce(user,agent,action)  # 429 → release the claim
        _agent_request → agent-server POST /api/brain-orb/action
            → _run_hook(~/.trinity/brain-orb/action, stdin=body)   # agent owns the write (Inv #8)
        idempotency complete(snapshot)  ·  platform_audit_service.log(brain_orb_capture|link)
  ← orb reflects the write (addLiveNote / addLiveEdge); joins the graph at the next reindex

orb panel open → initActions()
  GET /api/agents/{name}/brain-orb/actions   (OwnedAgentByName; Bearer)
    → agent-server GET /api/brain-orb/actions → _run_hook(action, {action:"list"}) → {enabled, skills}
  200 ⇒ body.brain-orb-write added → panel revealed; 403 (non-owner) / 404 (flag off / no hook) ⇒ stays hidden
```

**Auth boundary (airtight):** every write route is `OwnedAgentByName` (owner/admin) — a shared user gets 403 and the orb hides the panel. The voice-token mint stays `AuthorizedAgentByName` (shared users may voice-chat), but the mint route computes `can_write = is_brain_orb_write_enabled() and db.can_user_share_agent(user, agent)` and only then folds the `capture_note`/`link_notes` write tools into the **locked** manifest — so a shared-user session gets the read-only Phase-3 manifest, and even a crafted call hits the owner-gated `/action` route. The manifest is a UX affordance; the backend gate is the security boundary.

**Idempotency (Invariant #18, not #1084):** these are user→backend producer POSTs with no `execution_id`, so the effect_guard (`effect:{execution_id}`-scoped) doesn't fit; the trigger-boundary `Idempotency-Key` path is used instead, with the key folded per action verb (`brain_orb_action:{action}:{key}`) so a reused client key can't replay a different verb's snapshot. Dedups the HTTP POST (double-click / retry) — exactly-once at the KB sink remains the agent hook's responsibility.

**Agent convention (Invariant #8):** the agent ships one executable `~/.trinity/brain-orb/action` hook (a fourth sibling next to `scopes`/`scope`/`search`) that dispatches on the request's `action` field (`list` → allow-list, `capture`, `link`) and owns the write semantics; Trinity runs it via the same hardened `_run_hook` and 404s when absent. The backend enum-restricts the verb before forwarding.

**Kill-switch:** the write flag (runtime-resolved since #85: `brain_orb_write_enabled` setting → `BRAIN_ORB_WRITE_ENABLED` env opt-in → OFF — flippable from Settings → General without a restart) — distinct from the base flag so writes can be disabled without downing the read path or voice tile. Surfaced as `brain_orb_write_available` (`base && write`) in `GET /api/settings/feature-flags`; the host relays it to the orb (`writeAvailable`), which only attempts `initActions` when on.

## Phase 4b — voice-transcript capture + post-session processing (#66)

Mirrors the original `cornelius-internal/resources/agent-visualization/voice/` (proxy_server.py + transcript_io.py): the **client** captures per-turn transcription and the **agent** renders + saves it. Trinity brokers.

```
mint: brain_orb_voice_service adds input_audio_transcription + output_audio_transcription
      to the LOCKED LiveConnectConfig → the constrained ephemeral token returns transcription

voice.js (nested iframe, no JWT):
  handleServerMessage → buffer content.inputTranscription / outputTranscription per turn
    → on turnComplete: push {event:user_turn|model_turn, text}; tool calls → {event:tool_call}
  endConversation()  ← the correct flush seam (onclose early-returns on wsClosedByUs)
    → flushTranscript(): append {event:session_end} → postMessage 'orb-capture-transcript'
                         {session_id, events} to the parent orb

orb.js (holds the JWT):
  on 'orb-capture-transcript' (always relayed by voice.js, even with no dialogue — #102) →
    no dialogue → toast only; !ACTIONS.enabled → toast "NOT saved" (never a silent drop)
    postAction('capture_transcript', {session_id, events, process:true}, idemKey=session_id)
    POST /api/agents/{name}/brain-orb/action  (OwnedAgentByName; Idempotency-Key=session_id)

backend (routers/agent_brain_orb.py):
  strips `process` from the hook payload (#102 — an older hook seeing it would fork its
  own invisible claude) → agent-server → ~/.trinity/brain-orb/action hook:
    capture_transcript → render markdown → .../Voice Conversations/Voice - <ts>.md
  then, if `process` was requested and the hook reports saved:
    services/brain_orb_postprocess.dispatch_postprocess:
      GET agent-server /api/brain-orb/postprocess → {enabled, prompt} (agent-owned, #73)
      enabled+prompt → pre-create execution row → background
        execute_task(triggered_by="voice", message = framed(prompt, transcript path))
      response gains {postprocess: {dispatched, execution_id | reason}} → orb toasts it
```

- **Transcription is proven on the constrained path**: `auth_tokens.create` accepts the transcription config, and the mint returns a real token. Live-verified 2026-07-06 (#102 investigation): a real session's per-turn transcription streamed and saved.
- **Idempotency by session**: the session id is the `Idempotency-Key`, so a double `session_end`/`onclose` saves exactly one transcript — and dispatches exactly one postprocess (the dispatch happens inside the idempotency claim; a replay returns the stored snapshot with the original `execution_id`).
- **Post-session processing runs as a standard execution (#102)** — NOT the hook's detached `claude -p` anymore. The detached fork was invisible to the platform (no execution row/cost/failure surface; a billing error became the "processed" note's content) and the agent-server's periodic cgroup orphan sweep (#817) SIGKILLs exactly that shape of unregistered process. The platform now owns the trigger: `dispatch_postprocess` reads the agent's `{enabled, prompt}` config (agent still owns semantics, Invariant #8) and runs the prompt via `execute_task(triggered_by="voice")` — registered in the process registry (sweep-safe), visible under Executions, cost-tracked, and a failure is a FAILED row. `process_transcript` (manual re-run) never reaches the hook either; it dispatches the same way. Every skip/failure is surfaced: orb toasts (saved / started / skipped+reason / failed), the response's `postprocess` field, and the audit row's `postprocess_dispatched`/`postprocess_execution_id`.
- **Owner-only**: transcripts save only when the caller owns the agent (`ACTIONS.enabled` + `OwnedAgentByName`) — a shared user's session isn't persisted (no cross-user KB write).

## Ambient mode — the watch-only screen (trinity-enterprise#1302)

`M` (or the "ambient" row in the controls legend) turns the orb into a hands-off view for a wall screen or a demo: what the agent is doing now, the notes it used, live stats and a one-word mood. Any deliberate key, click or scroll leaves it; the orb comes back with its selection, scope and camera untouched.

```
orb.js  M / #ambientBtn → AMBIENT.enter()            (snapshot: quaternion, zoom, pinned selection, demo flag)
ambient-mode.js  poll every 15s, paused while the tab is hidden — GET only, existing routes:
    /api/agents/{name}                        status
    /api/agents/{name}/executions?limit=40    running / last run, 24h runs · failures · cost, context
    /api/agents/{name}/queue · /schedules     queued · next scheduled run (schedules every 5 min)
    /api/agents/{name}/executions/{id}/stream running run → fetch + ReadableStream (EventSource cannot carry the Bearer)
    /api/agents/{name}/executions/{id}/log    most recent finished run, fetched once per run id
    /api/agents/{name}/brain-orb/data         note / link counts, every 15 min
ambient-core.js  (DOM-free, unit-tested)
    createClassifier → typed events {kind, state, label, notes}     createNoteMatcher → path → node id
    runName → playbook / schedule name or "a chat turn" / "a task"   deriveMood → the ladder
capture-phase keydown / pointerdown / wheel → AMBIENT.exit() → restore(snapshot)
```

- **No new backend surface.** Every read already exists and is already scoped to the viewer (a share holder's execution list and stream are their own turns, ent#875), so the mode can show nothing the viewer could not open elsewhere. A viewer whose runs are not visible gets graph + status and a line saying what is hidden.
- **What is withheld** is decided in `ambient-core.js`, not in markup: prompt text, replies, reasoning, raw commands, search queries, web addresses and non-note file names never become an event label. A Bash step shows the agent-written `description`; a run is named only when its message is a playbook (`/name`) or it belongs to a named schedule.
- **Path → note** is a suffix match of the tool's path against the rendered node ids at a `/` boundary (the vault root is not known to the platform). A name that fits two nodes is dropped. Notes a search reached are taken from its result text only when a full node id appears there. A note outside the rendered sample is not in the graph, so it shows as "a file".
- **Mood** is one ladder, first match wins, with the deciding signal printed beside the word and the whole ladder in the tooltip: unknown (signals unreadable) → asleep (agent stopped) → struggling (last run failed, or 2 of the last 5) → strained (context ≥ 85%) → working → backed up (queue > 0) → digesting (wrote notes in the last 15 min) → neglected (no run in 7 days) → resting.
- **Honest status.** `stopped`, `live feed lost` (two failed polls), `signed out` (a 401 — the JWT lives 7 days and dies on a backend restart) are words on the status line and stop the stream and the replay. Idle shows last run + next scheduled. The idle replay walks the last run's notes and is labelled "replaying the last run · not live". The scripted auto-demo (`P`) is switched off while the mode is on, and the mode never borrows the orb states that fake activity (`ingesting` ignites a random node).
- **The exit seam** is registered first, in the capture phase, and consumes the event (plus the matching `pointerup`), so the click that leaves the mode never also picks a node and `Escape` never also clears the selection.
- **Camera** uses `focusDir` directly, not `frameNodes()`: the latter stamps `lastZoom`, which freezes all motion for 20 s — on a watch-only screen that reads as a dead page.
- **Longevity.** Events, ribbon ticks, labels, arcs, shock rings and the open-tool map are capped; arcs and rings dispose their geometry/material on expiry and on exit; one stream at a time behind an `AbortController`, its reader cancelled in `finally`; a reconnect skips the entries already played (the agent replays its buffer from the start).
- **Phone width (#5071).** Under 760 px the key legend is hidden, but its "ambient" row stays as a 44 px button in the bottom-right corner (`#ambientBtn` is a real `<button>` named "Ambient mode" at every width; leaving the mode returns focus to it when it was the way in; on a touch screen that still shows the legend its tap area is 44 px tall). While it is that button the legend is not clamped, dragged or saved (`orb-panels.js`), so a position given to the legend on a wide screen survives a visit at phone width. The HUD becomes a grid of rows (name · clock, status, the sphere's room, mood, verb, ribbon), each panel in its own cell; a phone held sideways (320–375 px tall, too short for those rows) gets two columns instead: the status panel down the left, the mood and the verb down the right, the ribbon across the bottom. Most phones held sideways are wider than 760 px (844 × 390 and up) and keep the wide layout; there, under 500 px of height, the status panel and "notes used" start 1em below the name and the clock instead of at 14vmin, which would put them on the caption and the date. On a touch phone the button reads "ambient" without the `M` key hint, and while a note's panel (`#inspector`) is open the button gives way (`body:has(#inspector.show)`), so the panel keeps its full height; closing the note brings the button back. A long agent name ends in an ellipsis at every width. `orb-view.js` `createView` owns the camera: the vertical field of view is widened on a narrow canvas so the whole sphere fits across the width with a 10 % margin each side (wide screens keep 52°), ambient mode never brings the camera nearer than that fit (its note focus at 250 and a zoom kept from before the mode), and the breath multiplies the eased state scale instead of being fed back each frame (it used to compound to 0.72–1.59 × at 60 fps). The on-page title reads the agent's name (`showAgentName`) instead of "CORNELIUS"; the standalone page, which has no agent, shows the neutral "BRAIN ORB". The host route hides the floating help launcher (`meta.hideHelpLauncher`), which sat on the orb's own bottom-right corner.
- **Cache tokens.** `ambient-mode.js` / `ambient-core.js` / `orb-view.js` are imported with the same `?v=` date token as `orb.js`, and `orb-trinity.css` now carries one too — bump all of them together.

Tests: `src/frontend/tests/unit/brainOrbAmbientCore.spec.js` (classifier, redaction, matcher, run names, mood ladder), `brainOrbViewFit.spec.js` (sphere size per canvas, breathing, `createView` with a fake camera, the ambient distance bound), `brainOrbPhoneLayout.spec.js` (the control and the HUD grid at 390 / 760 px and on five phones held sideways, five wider phones held sideways keeping the panels below the name and the clock, the key hint on touch, the button giving way to an open note, the wide layout unchanged — values from the stylesheets, not a layout), `brainOrbWiring.spec.js` (orb.js call sites, source-derived), `brainOrbPanels.spec.js` (panel positions; the legend kept while it is the phone's button), `brainOrbAmbientFocus.spec.js`, `helpWidgetBrainOrb.mount.spec.js`, `src/frontend/e2e/brain-orb-ambient.spec.js` (enter / leave restores the orb; a mocked running run, stopped agent and expired sign-in; GET-only; tap entry, no overlaps, a long name, the sphere's fit zoomed in and after a resize at 390 × 844, every HUD line inside the frame with the longest words at three upright and five sideways phone sizes, a long note's panel at full height with the button hidden, and the button back and tappable once the note closes, at seven phone sizes and three agent-page frames, the key hint hidden on touch, keyboard entry and focus return at 1440).

## Why first-party + iframe (the CSP nuance, #979)

The orb is a vanilla Three.js page with an inline ES-module, CDN deps, and a `localhost:8770` voice proxy. Prod CSP is `script-src 'self'; font-src 'self'; frame-ancestors 'self'` + `X-Frame-Options: SAMEORIGIN`. #979 only bit because it iframed **agent-origin** content with **inline** scripts. The resolution:

- Ship the orb as **first-party static assets** under `src/frontend/public/brain-orb/` (served from the frontend origin) → same-origin, external scripts → CSP-clean with **no nginx change**.
- Host it in a thin Vue view via a **same-origin iframe** — first-party, not agent-origin, so it does not trip #979.

Mechanical edits only (AC #1): externalize the inline module to `orb.js`; vendor `three`/`marked`/`DOMPurify`/JetBrains-Mono locally (drop the importmap + Google-Fonts link); repoint the data fetch at the backend proxy; neutralize the deferred voice-proxy base (`VOICE_PROXY=''`); hide the voice/scope/action panels via `orb-trinity.css`. DOMPurify sanitizes rendered note bodies (H-005).

## End-to-end flow

```
AgentDetail.vue  (visibleTabs: Brain tab when brainOrbAvailable && capabilities⊇'brain-orb')
   │ select tab → router.push
   ▼
/agents/:name/brain  (router beforeEnter: redirect unless brainOrbAvailable AND agent /info capabilities ⊇ 'brain-orb')
   ▼
AgentBrainOrb.vue  ── same-origin iframe ──>  /brain-orb/index.html  (first-party static page)
   │  postMessage handshake (origin-pinned):
   │    iframe → host:  {type:'brain-orb:ready'}
   │    host  → iframe: {type:'brain-orb:init', agentName, apiBase:'', authToken: <JWT>}
   │    iframe → host:  {type:'brain-orb:error'}  → host shows "hasn't rendered its mind yet"
   ▼ orb.js loadData()
GET /api/agents/{name}/brain-orb/data   (Authorization: Bearer <JWT>)
   ▼ routers/agent_brain_orb.py  — AuthorizedAgentByName (owner/shared); flag-gated
     agent_httpx_client(name) (#1159 per-agent token)  →  byte pass-through (no re-serialize)
   ▼
GET http://agent-{name}:8000/api/brain-orb/data   (X-Trinity-Agent-Token; auto-gated by #1159 middleware)
   ▼ agent_server/routers/brain_orb.py
FileResponse(~/resources/agent-visualization/data.json)   (agent owns generation — Invariant #8)
```

## Gating

`brainOrbAvailable = brain_orb_available (platform flag) && template.yaml.capabilities ⊇ 'brain-orb' (per-agent)`.

- **All three platform flags are runtime-resolved and admin-configurable (trinity-enterprise#85):**
  `system_settings` row (`brain_orb_enabled` / `brain_orb_voice_enabled` / `brain_orb_write_enabled`,
  wins in both directions) → `BRAIN_ORB_*` env var as **opt-in** fallback → default OFF. Resolution
  lives in `settings_service.is_brain_orb_*_enabled()` (one shared `_resolve_bool_flag` helper;
  fail-open on a settings-read failure so `feature-flags` never 500s; uncached — `--workers 2`,
  #506 rationale). Admin surface: `GET/PUT /api/settings/brain-orb` (per-flag `{value, source:
  override|env|default}`; `clear: [flag,…]` reverts a flag to env/default — once a stored row
  exists the env var is ignored until cleared) + a Settings → General panel. Route gates and
  `feature-flags` read the resolvers, so an admin flip needs **no restart**; open user sessions
  pick it up on the next page load (`feature-flags` is fetched at load, not WS-pushed; the
  admin's own session force-refetches after a save).
- Base flag → `brain_orb_available` in `GET /api/settings/feature-flags`. The static render has **no** Gemini dependency.
- Voice flag (Phase 3): `brain_orb_voice_available = base && voice && GEMINI_API_KEY` (the key stays env-only — secret; #85 added the base term so a downed orb never advertises its voice tile). Un-hides the voice tile only when on AND the agent is brain-orb-capable; the `voice-token` mint route gates on `base && voice` itself, so the flag is UI-only and can't be bypassed.
- Per-agent capability: a **generalizable** `brain-orb` token in the agent's `template.yaml capabilities` list (surfaced by `GET /api/agents/{name}/info`, read frontend-side) — never a hardcoded agent/template name. Mirrors the `sessionAvailable` + `hasDashboard` idioms.
- The **route guard AND the tab both enforce the per-agent capability** (#60): the guard (`router/index.js beforeEnter`) fetches `GET /api/agents/{name}/info` and redirects to AgentDetail unless the agent declares `brain-orb` (and the platform flag is on) — so the orb is **never launchable on a non-Cornelius agent, even via a raw URL** (a stopped/uncapable agent redirects, not an empty orb). Because the route is capability-gated, the voice tile inside it only needs the platform voice flag.

## Auth

The data route uses standard `AuthorizedAgentByName` Bearer auth like every other `/api/agents/{name}/*` route — no new ticket primitive. A `fetch()` from the same-origin iframe doesn't auto-carry the JWT, so the host hands it over via origin-pinned `postMessage` (`targetOrigin = window.location.origin`); the token never enters a URL. The agent-server route is auto-gated by the #1159 `X-Trinity-Agent-Token` middleware (only `/health` is exempt).

## Files

| Layer | Path |
|-------|------|
| Orb assets | `src/frontend/public/brain-orb/{index.html, orb.js, styles.css, orb-trinity.css, vendor/*}` |
| Ambient mode (ent#1302) | `src/frontend/public/brain-orb/{ambient-mode.js, ambient-core.js}` + the `#ambientHud` block in `index.html` / `orb-trinity.css` |
| Voice tile (Phase 3) | `src/frontend/public/brain-orb/voice/{orb.html, voice.js, mic-worklet.js}` |
| Frontend host | `src/frontend/src/views/AgentBrainOrb.vue` (`allow="microphone"`, relays `voiceAvailable`) |
| Route | `src/frontend/src/router/index.js` (`/agents/:name/brain`) |
| Flag (FE) | `src/frontend/src/stores/sessions.js` (`brainOrbAvailable`, `brainOrbVoiceAvailable`) |
| Tab + capability | `src/frontend/src/views/AgentDetail.vue` (`visibleTabs`, `checkBrainOrbCapability`) |
| Backend proxy | `src/backend/routers/agent_brain_orb.py` (data/scopes/scope + voice-token/tool + **actions/action** — Phase 4a) |
| Mint service (Phase 3/4a) | `src/backend/services/brain_orb_voice_service.py` (v1alpha ephemeral token + locked tool manifest; **`can_write` → owner-only capture/link tools**) |
| Flag (BE) | `src/backend/services/settings_service.py` (`_resolve_bool_flag` + `is_brain_orb_*_enabled` + `BRAIN_ORB_FLAGS` registry — #85; `config.py` holds no constants anymore), `src/backend/routers/settings.py` (feature-flags + `GET/PUT /api/settings/brain-orb`), `src/backend/models.py` (`BrainOrbSettingsUpdate`), **`docker-compose.yml`** (each `BRAIN_ORB_*` env var must be in the backend `environment:` block for the env-fallback leg to reach the container) |
| Agent-server | `docker/base-image/agent_server/routers/brain_orb.py` (data/scopes/scope + search + **action** hook — Phase 4a) |
| Flag (FE) | `src/frontend/src/stores/sessions.js` (`brainOrbAvailable`, `brainOrbVoiceAvailable`, **`brainOrbWriteAvailable`**) |
| Admin panel (#85) | `src/frontend/src/views/Settings.vue` (General → Brain Orb panel), `src/frontend/src/stores/settings.js` (`get/setBrainOrbSettings`) |
| Tests | `tests/unit/test_brain_orb.py`, `tests/unit/test_85_brain_orb_settings.py`; page text rendering (jsdom, the real `orb.js`): `src/frontend/tests/unit/brainOrbAgentText.spec.js`; HUD (Playwright `@smoke` against the standalone page's FALLBACK graph — no agent, no auth; skips without WebGL): `src/frontend/e2e/brain-orb-wheel-latch.spec.js` (#2538), `src/frontend/e2e/brain-orb-inspector-layout.spec.js` (#2539), helper `src/frontend/e2e/helpers/brain-orb.js` |

**Page text.** A title, label, topic, metric or scope field from the agent's export (`data.json`, `/scopes`) is written by `orb.js` as escaped text (`_esc`), in the briefing rail, the scope list, the tension box and the inspector's connection list; the lifecycle-bar `flex` values are numbers, and a scope token round-trips through the checkbox's `dataset` unchanged. Test: `src/frontend/tests/unit/brainOrbAgentText.spec.js` (the real `orb.js` over the real `index.html` body in jsdom).

**Caching.** `orb.js` and its imports are cached for a year by the static-asset rule and are named by a `?v=` token; `/brain-orb/index.html` has its own nginx location with `Cache-Control: no-cache`, so a viewer who has opened the page before picks up a new token (`tests/unit/test_brain_orb_page_cache.py`). The vendored libraries under `vendor/` carry no token.

## Invariants honored

#5 agent-server mirror · #8 agent owns generation (Trinity only reads) · #4 route order (the 5-segment path never collides with the `/{name}` catch-all) · #15 agent-scoped nesting. No MCP tool (this is a UI page, not an agent-facing tool), no DB change, no migration, no new secret.

## Known limitations / follow-ups

- `data.json` is multi-MB and re-fetched per visit (`Cache-Control: no-store`); a future refresh/cache strategy can ride the same proxy.
- `/brain-orb/{orb.js,styles.css}` are non-hashed assets under prod nginx's 1y-immutable static cache (Vite copies `public/` verbatim), so `index.html` loads both with one shared `?v=<YYYY-MM-DD>` query token — **bump BOTH tokens to today's date on every edit** (the HTML comment above the `<link>` tags says so; first bumped to `2026-09-06` by #2538/#2539, the first orb edits to reach `dev` since the v0.8.0 release — Phases 2–4 had already edited it before that release). `/brain-orb/index.html` itself now has its own `= /brain-orb/index.html` location with `Cache-Control: no-cache` (see **Caching** above), so returning users pick up new tokens on their next visit. A copy a browser cached before that location existed (served with no `Cache-Control`) keeps its heuristic freshness until it expires.
- Visual + functional parity (AC) is verified at the asset level (vendored bundle renders the real `data.json`); full in-stack parity needs a real Cornelius agent.
- Scope `POST /scope` is owner-gated (which bounds abuse) but not yet rate-limited; a per-agent rate limit on the re-export trigger is a cheap hardening follow-up. The agent-side `scope` hook is responsible for serializing concurrent re-exports (the Cornelius proxy uses an RLock).
