/**
 * Workspace / client portal store (epic #78 / #79; OSS core since ent#356).
 *
 * Domain store for the client-facing portal surface. First slice: the
 * "My Agents" roster (agents shared with the signed-in email) + the operator
 * exposure config. Backed by the gated `/api/enterprise/client-portal/*`
 * endpoints — 404 in OSS/unentitled builds, but the route guard
 * ent#356 moved the module into OSS core, so it ships in every build.
 */
import { markRaw } from 'vue'
import { defineStore } from 'pinia'
import {
  collaborationRecency, normalizeRoomRow, WORKSPACE_ROOT } from '@/components/portal/portalUtils'
import {
  applyBriefings,
  briefingHydrationPlan,
  mergeRosterBriefings,
  shouldRequestBriefing,
} from '@/components/portal/portalBriefingState'
import axios from 'axios'
import { notifyPlatformUnauthorized, setPlatformUnauthorizedHandler } from '@/utils/platformSession'
import { isTermsRefusal, notifyTermsRefusal } from '@/utils/termsGate'
import { useAuthStore } from './auth'
// The value the auth store sends on its own sign-in calls (`client: 'web'`),
// spelled here rather than imported: specs mock the auth store whole.
const SPA_CLIENT = 'web'
import { laterInstant, READ_UP_TO_NOW } from '@/utils/readThrough'
import { joinFresh, markChanged } from '@/utils/inflight'
import { forgetThumbnails } from '@/components/portal/portalMessageAttachments'
// A cycle by shape (that store reads this one's `clientEmail`), safe by use:
// neither side touches the other at module evaluation, only inside actions.
import { usePortalDraftsStore } from './portalDrafts'

// trinity-enterprise#1872: product analytics, loaded on first use. The facade brings the operator
// API client with it, which this store (shared with a client's session) does not otherwise load.
// The facade itself refuses to send on a client's session (its screen is not measured).
function track(...args) {
  return import('@/utils/productAnalytics').then((m) => m.track(...args)).catch(() => false)
}

// --- carry-log bounds (#2794 follow-up) --------------------------------------
//
// Entries retain the `File` object, so the log is bounded three ways and the
// tightest one wins. Age is the honest bound (a carry is a seconds-to-minutes
// gesture); count and bytes exist so a pathological session cannot pin
// hundreds of megabytes in memory waiting for an age-out that may never come.
export const CARRY_MAX_AGE_MS = 15 * 60 * 1000
export const CARRY_MAX_ENTRIES = 20
export const CARRY_MAX_BYTES = 64 * 1024 * 1024

/** Newest-last, within every bound. Pure — exported for the unit suite. */
export function pruneCarryLog(entries, now = Date.now()) {
  let kept = (Array.isArray(entries) ? entries : [])
    .filter((e) => e && e.file && now - e.at <= CARRY_MAX_AGE_MS)
  if (kept.length > CARRY_MAX_ENTRIES) kept = kept.slice(kept.length - CARRY_MAX_ENTRIES)
  // Drop oldest until the retained bytes fit. A single file over the cap is
  // kept regardless: the alternative is silently refusing to carry the one
  // file the person actually cares about.
  let bytes = kept.reduce((n, e) => n + (e.size || 0), 0)
  while (kept.length > 1 && bytes > CARRY_MAX_BYTES) {
    bytes -= kept[0].size || 0
    kept = kept.slice(1)
  }
  return kept
}
// #2162: the page size for a windowed report read. A dependency-free leaf
// shared with the operator reports store — never re-typed here, since the
// backend already owns REPORT_ROWS_PAGE_DEFAULT and a third hand-written copy
// is the shape that drifts while each side's tests pin its own version.
import { REPORT_ROWS_PAGE as ROWS_PAGE } from '@/utils/reportPaging'

// trinity-enterprise#748: how long a Dismiss can be undone. Nothing reaches the
// server — and so nothing reaches the agent — until it lapses.
export const ASK_DISMISS_UNDO_MS = 5000
// The pending dismissals' timers, by ask id. Outside the state on purpose: a
// timer handle is not data any surface renders, and Pinia would proxy it.
const askDismissTimers = new Map()
let askDismissSeq = 0

// #2791: exported so the cross-tab listener and the shared 401 verdict can ask
// whether a CLIENT session is live without re-deriving the key.
export const PORTAL_TOKEN_KEY = 'trinity.portalToken'
// #2261 — per-TAB, so an operator working in another tab is untouched by a
// client's idle timeout (that is the whole reason expiry may not end the
// platform session). sessionStorage, not localStorage: it must survive a
// refresh of THIS tab and nothing wider.
const FALLBACK_SUPPRESSED_KEY = 'trinity.workspaceFallbackSuppressed'

function readSuppressed() {
  try {
    return sessionStorage.getItem(FALLBACK_SUPPRESSED_KEY) === '1'
  } catch {
    // Private mode / storage disabled: fail to NOT-suppressed, which is the
    // pre-#2261 behaviour rather than a workspace nobody can enter.
    return false
  }
}

function writeSuppressed(on) {
  try {
    if (on) sessionStorage.setItem(FALLBACK_SUPPRESSED_KEY, '1')
    else sessionStorage.removeItem(FALLBACK_SUPPRESSED_KEY)
  } catch {
    /* state still holds for this page-life; the refresh case degrades, loudly enough */
  }
}

// #2261 — every workspace request goes through THIS instance, and its
// interceptor is the single place a workspace credential is decided.
//
// Why an instance at all: `auth.js` installs the platform JWT as
// `axios.defaults.headers.common.Authorization`, and per-request headers MERGE
// over defaults. So on the bare `axios` export, a workspace call that passes no
// Authorization still sends the operator's — which is why #2258 rejected a
// "suppress the fallback" flag as dishonest: it hid the operator's roster on
// screen while the wire kept carrying the operator's credential.
//
// The interceptor DELETES whatever was inherited and then sets exactly what the
// store decided, so "the workspace is signed out" is a statement about the wire
// and not only about the screen. That is what makes the suppression above
// honest, and it is asserted directly (a request built with a platform JWT in
// `axios.defaults` and a suppressed session must carry no Authorization).
export const portalHttp = axios.create()

// ent#465 — the suggestions read is reused this long across the two
// placements that mount it together (the Info tab and the empty chat).
export const SUGGESTIONS_FRESH_MS = 60_000

// #2261 — what to do when a workspace request 401s while the workspace session
// IS the platform session (ent#357's operator case).
//
// The global `axios` 401 interceptor in `main.js` used to catch these, and it
// decided with `onWorkspace && localStorage['token']`. Two things changed. Moving
// workspace calls onto `portalHttp` took them out of that interceptor's reach, so
// the operator bounce had to be re-established here or an operator whose JWT
// expired would sit on "Failed to load your agents" forever. And that predicate
// was already the wrong one: on the browser this issue is about, a CLIENT is
// signed in while `localStorage['token']` is an operator's — so one mistyped
// digit on the OTP form would 401 and throw the client onto /login while
// destroying the operator's session (the hazard `workspace-session-signout.md`
// lists as objection 3 to a suppression flag). `isPlatformSession` is the
// question actually being asked, and it answers false in exactly that case.
//
// A callback rather than a router import: the store is imported BY the views the
// router loads, so importing the router here is a cycle.
// #2791: the per-module callback this file used to own is gone — the reaction is
// registered once, on `utils/platformSession.js`, and reached from all three
// transports. Kept as a thin re-export so an out-of-tree caller (or a test that
// has not been updated) still resolves to the one handler rather than silently
// registering a second.
export { setPlatformUnauthorizedHandler as setPlatformSessionLostHandler }

// #4671 — one turn end sent 17–21 requests, several of them the same read
// twice: the turn's own refresh, the 20 s tick, a tab-focus refresh and the
// title-settle timers each issued their own sessions / chat-state / rooms /
// asks whenever they overlapped. `joinedGet` is the seam that stops that: a GET
// for the same URL, parameters and credential joins the one already in flight.
//
// `joinFresh`, not a plain join — see `utils/inflight.js`. A refresh that
// follows a write must not be answered by a read that left before it, so every
// write on this transport moves the change epoch when it is SENT (a read that
// left earlier may or may not see it) and again when it SETTLES (a read that
// left meanwhile may have raced it). `noteWorkspaceChange` does the same for a
// change that did not travel through this transport: a turn ending, a push.
//
// A write under `/chat-state/` (mark read, star) changes the chat-state read
// and nothing else — the thread list carries neither unread counts nor stars;
// the shell stamps both on from chat state (`decorate`). It is scoped, so the
// mark-read every turn end sends does not force the thread and room lists to
// be read again behind it. Every other write may change anything.
//
// Not joined: a request with an abort `signal` (one caller's cancel must not
// cancel another's read) or a `responseType` (a blob is its caller's own).
const CHAT_STATE = '/client-portal/chat-state'
const isWrite = (config) => !!config && String(config.method || 'get').toLowerCase() !== 'get'
const scopeOf = (url) => (String(url || '').includes(CHAT_STATE) ? 'chat-state' : null)
const noteWrite = (config) => { if (isWrite(config)) markChanged(scopeOf(config.url)) }

export function joinedGet(url, config = {}) {
  if (config.signal || config.responseType) return portalHttp.get(url, config)
  const who = config.headers?.Authorization || ''
  const key = `${who}|${url}|${JSON.stringify(config.params || {})}`
  return joinFresh(key, () => portalHttp.get(url, config), scopeOf(url))
}

// `noteWrite` is called from the two interceptors this transport already has
// (the credential one below, the rotation one in `installRotationInterceptor`)
// rather than from a pair of its own: several specs address those by position.

portalHttp.interceptors.request.use((config) => {
  noteWrite(config)   // #4671: a write is leaving — see `joinedGet`
  // The store is the ONLY source of a workspace credential. Whatever arrived on
  // the config — a caller's `headers: this.authHeader`, or anything axios merged
  // in from defaults — is discarded and replaced by the current decision.
  //
  // Rebuilding from the store rather than preserving what was there is the whole
  // point, and the first version of this got it wrong: it kept any `Authorization`
  // it found, which cannot tell "the store decided this" from "axios inherited
  // this", so it would have PRESERVED an inherited platform JWT rather than
  // stripping it. That mattered less than it looked (verified: axios 1.19.0 does
  // not propagate later `axios.defaults.headers.common` mutations into an instance
  // created earlier, so nothing is inherited today) — but the property this
  // interceptor exists to guarantee cannot rest on a merge behaviour we do not
  // control and do not test. Now it holds by construction.
  //
  // Fail-closed if the store is unreachable (Pinia not active): send no credential
  // rather than a stale one. Every workspace call originates from a component or
  // action with Pinia active; the two that do not (`requestCode`/`verifyCode`)
  // need no credential anyway.
  const headers = config.headers || {}
  delete headers.Authorization
  delete headers.authorization
  try {
    const decided = useClientPortalStore().authHeader?.Authorization
    if (decided) headers.Authorization = decided
  } catch {
    /* no store, no credential */
  }
  config.headers = headers
  return config
})
// #2258: where a PLATFORM principal lands after signing out of the Workspace —
// the platform login, because the session they just ended was the platform
// one. Exported so the test pins the destination the view actually pushes.
export const PLATFORM_LOGIN_ROUTE = '/login'
// Mirrors `SESSION_ROTATION_HEADER` in client_portal/portal_auth.py (ent#375).
// Lower-case: axios normalises response header names.
const SESSION_ROTATION_HEADER = 'x-trinity-session-token'

// #2128 — the one sentence shown when a chat with several agents cannot be
// started on this instance. Exported from the STORE, not from portalUtils: this
// is the message the store's own guard throws, and no store in this codebase
// imports from `@/components` — adding that edge would invert the dependency
// direction for one string.
//
// It states the capability and stops. Never "not licensed", never an edition
// name, never an upgrade prompt: the audience for this surface is the
// operator's customer, who can neither buy the missing module nor act on
// knowing it exists.
export const MULTI_AGENT_UNAVAILABLE =
  'Chats with more than one agent are not available on this instance.'

// ent#375 — adopt a rotated session token wherever it arrives.
//
// ONE interceptor rather than touching all 13 request sites: a new portal call
// added later cannot forget to opt in, and forgetting would be invisible (the
// session just stops sliding and the user is back to re-authenticating, which
// is the bug this issue fixes). Scoped to portal URLs and to responses that
// actually carry the header, so it is inert for every other request in the app.
//
// Registered at module scope, guarded so hot-reload cannot stack duplicates.
let _rotationInterceptorInstalled = false

function installRotationInterceptor() {
  if (_rotationInterceptorInstalled) return
  _rotationInterceptorInstalled = true
  // #2261: registered on `portalHttp`, not the bare `axios` export — every
  // workspace call moved onto the instance, and a response interceptor on the
  // global would no longer see any of them. Missing that is exactly the silent
  // failure this interceptor's own comment warns about: the session simply stops
  // sliding and the client is back to re-authenticating.
  portalHttp.interceptors.response.use(
    (response) => {
    noteWrite(response?.config)   // #4671: a write settled — see `joinedGet`
    const fresh = response?.headers?.[SESSION_ROTATION_HEADER]
    if (fresh) {
      const url = response?.config?.url || ''
      if (url.includes('/client-portal/')) {
        const current = localStorage.getItem(PORTAL_TOKEN_KEY)
        // Only a CLIENT session rotates. An operator previewing on a platform
        // JWT holds no portal token and must not acquire one from a header.
        if (current && current !== fresh) {
          localStorage.setItem(PORTAL_TOKEN_KEY, fresh)
          try {
            useClientPortalStore().portalToken = fresh
          } catch {
            // Pinia not active yet — localStorage is the source of truth on the
            // next store construction, so the rotation is not lost.
          }
        }
      }
    }
    return response
    },
    (error) => {
      noteWrite(error?.config)   // #4671: a failed write settled too
      // ent#357's operator bounce, re-homed onto the instance the workspace now
      // uses — and asked with the right discriminator (see the note beside
      // `setPlatformSessionLostHandler`). A CLIENT's 401 (wrong code, expired
      // token) must never reach it: their tab may well hold an operator's JWT,
      // and bouncing would destroy a session that did nothing wrong.
      if (error?.response?.status === 401) {
        // #2791: the third 401 site now reports to the SAME handler as
        // `api.js` and the global interceptor, which owns the verdict.
        //
        // `isPlatformSession` stays as the local gate, and it is not redundant
        // with the shared verdict: it is the only thing that knows this tab's
        // client session was SUPPRESSED (#2261's `platformFallbackSuppressed`),
        // a state no amount of reading localStorage can reconstruct. The shared
        // verdict then adds what this site could never see — whether the token
        // that failed is still the stored one.
        try {
          if (useClientPortalStore().isPlatformSession) notifyPlatformUnauthorized(error)
        } catch {
          // Pinia not active (module-scope request, or teardown): no session to
          // reason about, so there is nothing to bounce.
        }
      } else if (error?.response?.status === 403) {
        // trinity-enterprise#1054: the terms gate refuses a Workspace-only
        // PLATFORM account, never a client's portal session — same local gate.
        try {
          if (useClientPortalStore().isPlatformSession) notifyTermsRefusal(error)
        } catch {
          // Pinia not active: no session, nothing to send anywhere.
        }
      }
      return Promise.reject(error)
    },
  )
}

// Live from import, so a session restored from localStorage rotates too — not
// only one created by a fresh sign-in in this tab.
installRotationInterceptor()

// #2163 — in-flight and per-session attempt bookkeeping for briefing
// hydration. Module-level rather than store state on purpose: nothing renders
// it, and reactive state that nothing renders is a re-render budget spent on
// bookkeeping (the store's own precedent). `briefingAttempts` implements the
// one-retry-per-agent-per-session rule from `shouldRequestBriefing`, so a
// wedged agent costs one extra bounded call rather than one per chat open.
const briefingsInFlight = new Set()
const briefingAttempts = new Map()
let briefingsBatchInFlight = false
// #2703: agents whose briefing changed WHILE a hydration for them was in
// flight. `ensureBriefing`/`revalidateBriefing` return early on an in-flight
// name; without this a WS trigger landing mid-hydration would be lost and the
// stale answer would win. `hydrateBriefings` re-runs once for a dirty name.
const briefingsDirty = new Set()

// trinity-enterprise#748: the ask as the server WILL project it once the
// dismissal lands — shown during the Undo window.
function dismissedLocally(ask) {
  return { ...ask, status: 'dismissed', ended_by: 'you', ended_at: new Date().toISOString() }
}

// The machine-readable refusal code beside a human `detail`
// (`X-Trinity-Error-Code`, the convention `utils/skillGate.js` reads).
function refusalCode(err) {
  const headers = err?.response?.headers || {}
  return (typeof headers.get === 'function' ? headers.get('x-trinity-error-code') : headers['x-trinity-error-code']) || null
}

export const useClientPortalStore = defineStore('clientPortal', {
  state: () => ({
    // ent#555 — agent name → the canvas id the rail currently shows.
    openCanvasByAgent: {},
    clientEmail: null,
    agents: [],
    loading: false,
    error: null,
    // ent#357: set when the backend says the workspace module is absent /
    // unentitled (404), so the view can say so instead of showing an empty
    // roster that looks like "nobody shared anything with you".
    unavailable: false,
    // A portal session token (verified email, no platform account). When set,
    // it authenticates the workspace endpoints; else we fall back to the
    // platform session. Persisted so an external client stays signed in.
    portalToken: localStorage.getItem(PORTAL_TOKEN_KEY) || null,
    // ent#375 — set when a session ENDED rather than never existing. The
    // sign-in form reads it to say "your session expired" instead of silently
    // re-appearing, which is indistinguishable from "you were never signed in"
    // and reads as the app having lost the thread.
    sessionExpired: false,
    // trinity#3894: the platform account has no email, so the Workspace cannot
    // seat it (the backend names the case with `X-Trinity-Error-Code`). The
    // Workspace shows the remedy instead of a roster that can never load.
    accountHasNoEmail: false,
    // #2261 — while true, a platform session does NOT re-derive a workspace
    // session in this tab. Set when a CLIENT session expires here, so the
    // browser that was a client's does not silently become the operator's; the
    // operator's own session is untouched (see `continueAsPlatform`).
    platformFallbackSuppressed: readSuppressed(),
    // ent#364 — agent-initiated asks addressed to this user. ONE list, read by all
    // three surfaces (sidebar count, agent page, inline in chat), because the
    // underlying row is one row: answering anywhere clears it everywhere with no
    // sync step, and three separate queries is how that stops being true.
    asks: [],
    asksAvailable: false,   // false when the backend does not serve /asks (404/403)
    // trinity-enterprise#610: the 404/403 VERDICT, distinct from "not fetched
    // yet" (both leave `asksAvailable` false). The Inbox's Action tab needs it:
    // an instance that does not serve asks has an empty Action, not a skeleton.
    asksAbsent: false,
    // trinity-enterprise#610 (PR A0): the read's honesty. `asksLoaded` latches on
    // the first success; `asksFailed` is the LAST read's verdict for anything but
    // 404/403 (a 5xx, 503 `asks_unavailable`, a network error) — the list keeps
    // what it last knew, so a surface can say "couldn't refresh" instead of
    // claiming nothing is waiting. `asksLoadedAt` feeds the stale banner.
    asksLoaded: false,
    asksFailed: false,
    asksLoadedAt: null,
    // trinity-enterprise#631 — people who tagged this person in a chat or a
    // room. Unread items in the Inbox (never Action). Same honesty as asks: a
    // failed read keeps the last good list; 404/403 is absence (an older
    // backend), not an error.
    mentions: [],
    mentionsLoaded: false,
    mentionsFailed: false,
    // trinity-enterprise#748: dismissals not yet confirmed by the server, by ask
    // id → `{ before, committing }`: the row as it was, and — once the POST is
    // on the wire, when it can no longer be undone — that request's token. The list shows the
    // ask as dismissed meanwhile, so it leaves every surface at once.
    askDismissals: {},
    // A dismissal the server refused, by ask id → the message; the ask is back.
    askDismissErrors: {},
    // trinity-enterprise#747: an answer that woke its agent — `{ askId,
    // agentName, chatId, since }` — whose result the chat `chatId` is waiting
    // to show. Cleared when the result lands or the wait gives up.
    askResultWatch: null,
    // trinity-enterprise#1010: the server's `as_of` for the newest chat-state
    // read — the instant the badges on screen were read. A read write sends it
    // back as `through` when nothing newer was rendered for that chat.
    chatStateAsOf: null,
    // trinity-enterprise#1010 (review of #4103): per `${kind}:${id}`, the
    // instant the last read write for that chat covered — what a later load
    // compares against (`heldPast`), not the newest `as_of`, which a poll can
    // advance past an arrival the read never covered. A lower bound: a write
    // with no body read "up to now", recorded as the `as_of` known when it left.
    readCovered: {},
    // Where the user was when it expired, so re-authenticating returns them
    // there instead of the roster root.
    resumePath: null,
    // #2128 — may a chat hold MORE THAN ONE agent on this instance? Carried on
    // the roster payload, because the platform feature-flag endpoint is
    // JWT-gated and an external client on a portal session cannot read it.
    //
    // Default false is the live policy for everything unconfigured, so it has
    // to be the safe value: the picker renders single-select until a roster
    // actually says otherwise, and the component never sees an undefined
    // tri-state.
    multiAgentChatAvailable: false,
    // ent#1201 — the viewer's own agent is still being set up (seated or
    // started). Carried on the roster; only a successful roster that says
    // exactly `true` raises it, so an OSS build and an older backend read false.
    agentSetupPending: false,
    // trinity-enterprise#1226 — the set-up failed and the team has been told.
    // Same channel, same strictness: an OSS build and an older backend read
    // false, so the Workspace never says the team was told when it cannot know.
    agentSetupStalled: false,
    // ent#661 — may THIS principal use Workspace Projects? Same channel and
    // same fail-closed direction as the flag above: only a successful roster
    // that says so raises it (internal-only, so an outside client never does).
    projectsAvailable: false,
    // ent#534 — may THIS principal start a real-time voice call from the
    // Workspace, and if not, why (words for the disabled control). Fail-closed
    // like the flag above; `reason: null` for a portal-token client means the
    // control is not rendered at all. Named for the capability, not the
    // provider (ent#354).
    realtimeVoice: { available: false, reason: null },
    // trinity-enterprise#1046. Same fail-closed reading as the field above.
    directVoice: { available: false, reason: null, provider: null },
    // ent#403 — the curated model list the composer may offer, from the roster.
    // Instance-level, so it rides the roster and not every card; empty is the
    // fail-closed value and renders no control, exactly like the two flags
    // above. The per-agent resolved default lives on the CARD
    // (`agent.model_default`), because that is the only part that varies.
    modelOptions: [],
    // Set once a roster attempt REACHED A VERDICT for this session. The room
    // route needs to tell "still loading" from "loaded, and the answer is no" —
    // without it a hard-loaded /workspace/r/:id would flash a refusal it then
    // takes back on an entitled instance.
    rosterLoaded: false,
    // trinity-enterprise#1082: the roster was refused by the terms gate — one
    // of `TERMS_REFUSAL_CODES`, or null. The stage names the state and links to
    // /terms; the HTTP interceptor stays the only thing that navigates there.
    termsRefusal: null,
    // trinity-enterprise#1107 ruling A(1): the terms a portal session reads and
    // accepts INSIDE the Workspace, on its own token (`loadTerms` /
    // `acceptTerms`); `{ required, version, title, text, accepted, is_default }`
    // or null. A platform session is sent to /terms instead (the interceptor).
    terms: null,

    // #2198 — the last successfully-loaded thread list, and whether the most
    // recent attempt failed.
    //
    // Both exist because the batch inverted a failure mode. The old per-agent
    // fan-out could not reject: each call was individually caught
    // (`catch { return [] }`) so "one down agent never blanks the whole list".
    // One request cannot degrade per agent, so without a remembered list a
    // single 500 would blank a populated sidebar — which
    // design-system-contract:43/55 forbid ("no skeleton re-flash", "nothing
    // shifts on arrival") and which `Portal.vue::bootstrap()` cannot survive:
    // it awaits refreshThreads() before resolveAgentQuery(), so a transient
    // blip would break Workspace deep-link landing entirely.
    lastSessions: [],
    sessionsFailed: false,

    // ent#491 — the sidebar's agent order, held for the SESSION rather than
    // recomputed from threads on every refresh.
    //
    // The AC has two halves that pull against each other: sending must move an
    // agent to the top at once, and a reply arriving must NOT re-sort. Derived
    // order alone cannot do both — a reply moves `last_message_at` exactly like
    // a send, so a brief landing for another agent would reshuffle the list
    // under the cursor mid-read.
    //
    // So: seeded from thread recency (filling only agents it does not yet know,
    // so a seed can never undo a bump), and advanced ONLY by the user's own
    // sends. A reload re-derives from the server and is correct again.
    agentRecency: {},

    // --- Reports tab (#2162) ---
    // Which agent the report state below belongs to, and a monotonic counter
    // every report request captures before its first await. A reset bumps it,
    // so a response that arrives after an agent switch is discarded instead of
    // landing under the new agent's name.
    // trinity-enterprise#1621: moves whenever the person reading may have changed
    // (`dropPersonViews`). The page cache lives outside the store and follows it.
    personEpoch: 0,

    reportsAgent: null,
    _reportsGeneration: 0,
    reports: [],
    // Set ONLY by a fetch that succeeded — the empty state reads it, and
    // "loaded" must never mean "failed and returned nothing" (contract #15).
    reportsLoaded: false,
    reportsError: null,
    // ent#637 — what this agent remembers about the viewer and the writes
    // behind it. Same generation guard as reports: a response landing after an
    // agent switch is discarded, never shown under the new agent's name.
    memoryAgent: null,
    _memoryGeneration: 0,
    memory: null,            // {agent_name, notes, updated_at, writes: [...]}
    memoryLoaded: false,     // set ONLY by a fetch that succeeded (contract #15)
    memoryError: null,
    memoryUndoError: null,   // the failed verb's home, next to the control (contract #18)
    memoryUndoing: null,     // write id in flight
    memoryLoadingMore: false, // ent#962: "Load more" in flight
    memoryMoreError: null,
    // ent#527 — the role card: a projection of the agent's own files, plus the
    // owner's readiness stamp. Same generation guard as reports.
    roleAgent: null,
    _roleGeneration: 0,
    role: null,              // PortalRoleCard, or {role: null} for an agent with none
    roleLoaded: false,
    roleError: null,
    roleFlipError: null,
    roleFlipping: false,
    // ent#638 — the seat decision record: why things were approved, deferred
    // or killed. Same generation guard; refusals (the grammar receipt) land
    // next to the form, keyed by field.
    decisionsAgent: null,
    _decisionsGeneration: 0,
    decisions: null,          // PortalSeatDecisions
    decisionsLoaded: false,
    decisionsError: null,
    decisionError: null,      // {code, message, fields:{}} of the failed verb
    decisionBusy: null,       // 'record' | decision id in flight
    // ent#465 — suggestions for one viewer + one agent (platform door only).
    // Same generation guard. Both placements (the Info tab and the empty chat)
    // read this one slice, so a dismiss in one is gone from the other.
    suggestionsAgent: null,
    _suggestionsGeneration: 0,
    suggestions: null,        // PortalSuggestions
    suggestionsLoaded: false,
    suggestionsError: null,
    suggestionsFetchedAt: 0,
    suggestionError: null,    // {key, message} of the failed dismiss
    _suggestionsInFlight: null, // the running load, shared by both placements
    _suggestionsLoadSeq: 0,     // only the LATEST load may write
    _suggestionsDismissed: [],  // keys dismissed since the last load STARTED
    // ent#641 — the autonomy dial: what this agent may do unprompted for me.
    autonomyAgent: null,
    _autonomyGeneration: 0,
    autonomy: null,           // PortalAutonomyDial
    autonomyLoaded: false,
    autonomyError: null,
    autonomyActionError: null,
    autonomyBusy: null,       // ask_class in flight
    reportPayloads: {},
    // id -> {total, loaded}; present only for a payload the server actually
    // windowed, so a bounded document never renders a paging footer.
    reportRowMeta: {},
    // id -> message. Deliberately NOT stored inside reportPayloads: an error
    // object there would be handed to the renderer and presented as a report.
    reportErrors: {},
    _reportInFlight: {},

    // --- Files tab (#2582) ---
    // Agents whose inbox has just gained a file and whose rail listing is
    // therefore stale. A SET (as a plain object used as one, so Pinia's reactive
    // proxy tracks it), never a scalar "last upload" — the two real gestures
    // both defeat a scalar:
    //
    //   * a multi-file drop uploads SEQUENTIALLY and does not await the feed
    //     re-read, so a scalar consumer that joins the in-flight read gets a
    //     listing snapshotted before the later files landed;
    //   * a room's drop is `for (const name of names) await uploadDocument(...)`
    //     — one file into three DIFFERENT agents — and Vue coalesces mutations
    //     landing in one flush window into a single watcher call carrying only
    //     the last value, silently dropping the first two.
    //
    // The rail owner drains it (`usePortalRailFeeds`); nothing else reads it.
    pendingUploadNotes: {},

    // --- Carry log (#2794 follow-up) ---
    // Files uploaded to an agent that have NOT yet gone out with a message, so
    // an escalation into a room can take them along.
    //
    // It lives on the store rather than in the composer because there are TWO
    // upload surfaces and only one of them is the composer: the rail's Files
    // panel (`PortalRailFiles.vue::uploadBatch`) sends straight to its "Send
    // to" target and keeps no pending state at all. A user who attaches there
    // and then @mentions a second agent got nothing carried and — because the
    // composer had no attachments — not even a notice saying so. `uploadDocument`
    // is the ONE funnel all three surfaces already share (#2582), so recording
    // here is what makes the carry surface-agnostic.
    //
    // Bounded three ways because these entries retain the `File` itself:
    // by count, by age, and by total retained bytes (see `noteUploadForCarry`).
    uploadCarryLog: [],
    // agent -> ms timestamp. Everything logged at or before it has already gone
    // out with a message (or belongs to a previous visit) and is not carried.
    uploadsCarriedAt: {},
  }),

  getters: {
    // Portal-session token wins; otherwise the platform session.
    authHeader() {
      if (this.portalToken) return { Authorization: `Bearer ${this.portalToken}` }
      // #2261 — the suppression has to reach the WIRE, not just the screen. This
      // getter is the explicit half (it stops handing the platform header to a
      // tab whose client session expired); `portalHttp`'s interceptor is the
      // implicit half (it strips the same header when axios merges it in from
      // `axios.defaults`). Either alone leaves the operator's credential going
      // out under a signed-out UI — which is the exact objection that sank the
      // suppression flag in #2258.
      if (this.platformFallbackSuppressed) return {}
      const authStore = useAuthStore()
      return authStore.authHeader
    },

    // ent#357: TWO ways to be signed in to the workspace.
    //
    // This getter used to be `!!state.portalToken`, which is why an
    // already-signed-in platform user was shown the email-OTP form on a surface
    // they were entitled to see: the transport layer below already fell back to
    // the platform header, and the backend's `get_portal_identity` already
    // accepts a platform JWT and resolves it to that user's email — only this
    // one predicate disagreed, so the round-trip it forced was pure ceremony.
    //
    // Deriving the internal case from the platform session is also what makes
    // "signing out of the platform ends it" true by construction: there is no
    // second credential to revoke, so `authStore.logout()` ends the workspace
    // session in the same act.
    //
    // #2258: the SAME derivation runs the other way, and that is the trap.
    // Signing out of the WORKSPACE has to end the platform session too when
    // one exists — clearing only the portal token is precisely what activates
    // this fallback, so a "Sign out" that stopped there re-entered the
    // Workspace as the operator on the next refresh. See `signOutEverywhere`.
    // #2261: `platformFallbackSuppressed` is the third term, and it is the whole
    // fix. Expiry cannot end the platform credential (that would log out an
    // operator in another tab over a client's idle timeout), so the only place
    // left to break the derivation is the derivation itself — for this tab, until
    // someone says otherwise.
    isPlatformSession() {
      if (this.platformFallbackSuppressed) return false
      return !this.portalToken && !!useAuthStore().isAuthenticated
    },
    isClientSignedIn() {
      return !!this.portalToken || this.isPlatformSession
    },
    // ent#364: only PENDING asks are actionable. An expired one still renders (see
    // `asks`), but it is not something the badge should nag about — the person did
    // not fail to answer something they can still answer.
    openAsks: (state) => state.asks.filter((a) => a.status === 'pending'),
    askCount() {
      return this.openAsks.length
    },
    asksForAgent() {
      return (agentName) => this.asks.filter((a) => a.agent_name === agentName)
    },
  },

  actions: {
    // Step 1 — request a 6-digit code. Always resolves (generic response); the
    // backend reveals nothing about whether the email has access.
    async requestCode(email) {
      await portalHttp.post('/api/enterprise/client-portal/auth/request', { email })
    },

    // Step 2 — verify the code → portal session token (persisted).
    // `client: 'web'` (trinity-enterprise#1107 ruling A): the Workspace declares
    // the session interactive, which is what makes it one the terms gate asks.
    async verifyCode(email, code) {
      const { data } = await portalHttp.post('/api/enterprise/client-portal/auth/verify', { email, code, client: SPA_CLIENT })
      this.portalToken = data.token
      this.clientEmail = data.email
      // Not every session before this one ended in `signOut()`: a platform one
      // can end in a sibling tab (`applySessionEndedElsewhere`).
      this.dropPersonViews()
      // #2261 — a successful client sign-in is a new session in this tab, so the
      // expiry marker is spent. Leaving it would cost an operator who later
      // works in this tab a needless "Continue as" click, and a marker that
      // outlives what it described is how the next reader stops trusting it.
      this.platformFallbackSuppressed = false
      writeSuppressed(false)
      this.sessionExpired = false
      localStorage.setItem(PORTAL_TOKEN_KEY, data.token)
      return data
    },

    // trinity-enterprise#1107 ruling A(1): the terms routes accept the portal
    // token (`routers/terms.py::terms_caller`), so a client session reads and
    // accepts here, on `portalHttp`, never through the platform `api` client.
    async loadTerms() {
      const { data } = await portalHttp.get('/api/terms/current', { headers: this.authHeader })
      this.terms = data
      return data
    },

    // Accept `version` — the one the person read. Rejects with the server's
    // error (409 `version_stale`, 403 a closed invitation); on success the
    // screen emits `accepted` and the shell re-bootstraps.
    //
    // #4515: `termsRefusal` is deliberately NOT cleared here. It is what keeps
    // `PortalTerms` mounted (`Portal.vue`'s `v-else-if`), and clearing it lets
    // the scheduler flush unmount the screen before its `emit('accepted')`
    // runs — Vue drops an emit from an unmounted instance, so the shell never
    // re-bootstrapped and the refusal's message stayed on the stage. The
    // re-bootstrap's own roster read clears it (`fetchRoster`, on success).
    async acceptTerms(version) {
      const { data } = await portalHttp.post('/api/terms/accept', { version }, { headers: this.authHeader })
      if (this.terms) this.terms = { ...this.terms, version: data.version, accepted: true }
      return data
    },

    // ent#375 — the backend slides the session and hands back a rotated token
    // in a response header. Swapping it in is the whole client side of renewal.
    // A response without the header is the normal case (rotation only happens
    // once a session is halfway through its idle window), so this is a no-op
    // almost always.
    adoptRotatedToken(response) {
      const fresh = response?.headers?.[SESSION_ROTATION_HEADER]
      if (!fresh || fresh === this.portalToken) return
      // Only a CLIENT session rotates. An operator previewing with a platform
      // JWT has no portal token, and must not acquire one from a header.
      if (!this.portalToken) return
      this.portalToken = fresh
      localStorage.setItem(PORTAL_TOKEN_KEY, fresh)
    },

    // An ended session, told honestly. `expired` distinguishes "your session
    // ran out" from "you signed out" — the user sees the same form either way,
    // so the reason has to be carried explicitly.
    endSession({ expired = false, resumePath = null } = {}) {
      this.signOut()
      this.sessionExpired = expired
      this.resumePath = expired ? resumePath : null
      // #2261 — ONLY on expiry, and only after `signOut()` (which clears it).
      // A user-initiated sign-out destroys the platform credential outright
      // (`signOutEverywhere`), so suppressing there would leave a stale marker
      // that greets the next legitimate platform login in this tab with a
      // needless "Continue as" step.
      if (expired) {
        this.platformFallbackSuppressed = true
        writeSuppressed(true)
      }
    },

    signOut() {
      this.portalToken = null
      this.clientEmail = null
      this.agents = []
      this.sessionExpired = false
      this.resumePath = null
      // #2128: both are per-session facts. A different client signing in on the
      // same browser must not inherit the previous one's capability verdict,
      // and `rosterLoaded` must go back to "no verdict yet" or the room route
      // would read a stale one as authoritative.
      this.multiAgentChatAvailable = false
      // ent#1201 / trinity-enterprise#1226: the set-up verdict is this session's
      // too. A failed read keeps both flags as they were, so a stale `stalled`
      // would tell the next person "the team has been told" about someone
      // else's set-up; clearing `pending` also stops the view's set-up poll.
      this.agentSetupPending = false
      this.agentSetupStalled = false
      this.realtimeVoice = { available: false, reason: null }
      this.directVoice = { available: false, reason: null, provider: null }
      // ent#403: a per-session capability like the two above — a different
      // client signing in on the same browser must not inherit this list.
      this.modelOptions = []
      this.rosterLoaded = false
      this.termsRefusal = null
      this.terms = null
      // #3894: the no-email verdict is this session's roster refusal — the next
      // client signing in must not see the "Add an email" page before its own
      // roster answers.
      this.accountHasNoEmail = false
      // trinity-enterprise#610 (PR A0): a failed read keeps the last good list,
      // so the list must not outlive the session it belongs to — or the next
      // client's first failed read shows them the previous client's asks.
      this.asks = []
      this.asksAvailable = false
      this.asksAbsent = false
      this.asksLoaded = false
      this.asksFailed = false
      this.asksLoadedAt = null
      // trinity-enterprise#631 — tags are the session's like asks.
      this.mentions = []
      this.mentionsLoaded = false
      this.mentionsFailed = false
      // trinity-enterprise#748: a dismissal still in its Undo window belongs to
      // the session that made it — it is dropped, never sent under the next one.
      askDismissTimers.forEach(clearTimeout)
      askDismissTimers.clear()
      this.askDismissals = {}
      this.askDismissErrors = {}
      this.askResultWatch = null
      // Round-3 /cso: the session list keeps its last good copy the same way
      // (#2198), so it is session state and goes with the session too.
      this.lastSessions = []
      this.sessionsFailed = false
      // #2261: the primitive clears the suppression; `endSession({expired})`
      // re-arms it immediately afterwards. Keeping the clear HERE is what stops
      // a marker from outliving the session it was about.
      this.platformFallbackSuppressed = false
      writeSuppressed(false)
      localStorage.removeItem(PORTAL_TOKEN_KEY)
      this.dropPersonViews()
    },

    // #2261 — the operator's escape from the suppression above.
    //
    // The suppression has to fail CLOSED (a tab that was a client's shows the
    // sign-in form), which necessarily catches the case where the operator is
    // the person sitting there. This is their one explicit click back in, and it
    // is explicit on purpose: re-deriving the platform identity automatically is
    // the bug. Nothing here mints or reads a credential — the platform JWT was
    // always live; what changes is whether this tab treats it as a workspace
    // session.
    continueAsPlatform() {
      this.platformFallbackSuppressed = false
      writeSuppressed(false)
      this.sessionExpired = false
      this.resumePath = null
    },

    // #2258 — the whole user-initiated sign-out, in one place, so the sequence
    // is pinned by a unit test instead of trapped in a component this suite
    // cannot mount (`vitest.config.js` is node-only, no plugin-vue).
    //
    // A platform session IS a workspace session (ent#357), so signing out of
    // the Workspace while one exists has to end THAT. There is no portal
    // credential to clear for a platform user; and for a client on a browser
    // that also holds a platform login, clearing only the portal token is what
    // ACTIVATES the platform fallback — the reported bug.
    //
    // A persisted "suppress the platform fallback" flag was the issue's own
    // suggestion and was rejected on evidence: `auth.js` installs the platform
    // JWT as an axios DEFAULT header, and per-request headers MERGE over
    // defaults, so a flag hides the operator's roster on screen while every
    // portal request still carries the operator's credential and the backend
    // still answers as them (`get_portal_principal` scopes by whatever it is
    // handed). Destroying the credential is the one design where the wire and
    // the screen agree, and it needs no flag, no persistence, and leaves the
    // 401-bounce predicate (`localStorage['token']`) correct by construction.
    //
    // ORDER is load-bearing. The platform credential goes FIRST, so there is
    // no window in which `portalToken` is already gone while
    // `isAuthenticated` is still true — that is exactly the state in which
    // `authHeader` would hand an in-flight portal poll the operator's
    // identity. `signOut()` stays the plain state-clearing primitive:
    // `endSession({expired})` calls it, and an EXPIRED portal session must
    // never end a platform session (expiry is not a user act, and would take
    // an operator working in another tab with it).
    //
    // Known residual, stated rather than hidden: a CLIENT session that merely
    // EXPIRES on a browser which later gained a platform login still falls
    // back to that platform identity through `endSession` → `signOut`. It is
    // the same class by a route the UI does not produce (the OTP form never
    // renders while a platform JWT exists, so that ordering needs the platform
    // login to arrive AFTER the client signed in) and is tracked as #2261.
    //
    // Returns where the caller should navigate: an operator to the platform
    // login (they signed out of Trinity), a client to the workspace root (the
    // OTP form). The `wasPlatform` read must happen before either clear.
    async signOutEverywhere() {
      const wasPlatform = this.isPlatformSession
      // trinity-enterprise#657: an explicit sign-out takes the person's unsent
      // drafts with it — they are message text, and on a shared browser the
      // portal token is removed at this same moment. BEFORE `signOut()`: that
      // nulls `clientEmail`, which swaps the drafts store's identity to null,
      // and a clear after it would remove nothing. Expiry (`endSession`) does
      // not clear — it is not the person's act, and a draft is what they come
      // back for.
      usePortalDraftsStore().clearBucket()
      const authStore = useAuthStore()
      if (authStore.isAuthenticated) await authStore.logout()
      this.signOut()
      return wasPlatform ? PLATFORM_LOGIN_ROUTE : WORKSPACE_ROOT
    },

    // Chat one turn with a rostered agent over the portal session (the gated,
    // roster-scoped endpoint — the OSS chat endpoint fences the portal token).
    // Returns `{response, cost, session_id}` — the echoed session_id lets the
    // caller adopt the thread a first (session-less) turn landed in.
    // ent#451: `newThread` says a null `sessionId` means "start a fresh one",
    // not "I don't know which". The backend cannot tell those apart from the
    // absence alone — which is why New chat used to land in the existing
    // conversation — and it ignores the flag when a session IS named.
    /**
     * ent#555 — which canvas the rail has open, per agent.
     *
     * Kept in the store rather than passed down because the two ends are in
     * different subtrees: the selection happens in the rail's CanvasPanel and
     * is needed by the composer in the conversation. Per-agent, so switching
     * chats cannot carry one agent's selection into another's turn.
     */
    setOpenCanvas(agentName, canvasId) {
      if (!agentName) return
      this.openCanvasByAgent = { ...this.openCanvasByAgent, [agentName]: canvasId || null }
    },

    // ent#403: `model` is the user's explicit pick, or null/'' to inherit. Sent
    // on BOTH turn actions — a field honoured by only one brings the bug back
    // exactly when streaming fails and this fallback runs.
    async sendPortalChat(agentName, message, sessionId = null,
                    { newThread = false, openCanvasId = null, model = null, replyToMessageId = null,
                      attachments = null, tags = null } = {}) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/chat`,
        {
          message,
          session_id: sessionId,
          new_thread: newThread,
          model: model || null,
          // ent#555 — the canvas on screen, so "add a column to this" resolves.
          // Server-validated: an id the caller cannot see is discarded there,
          // so sending it is never a way to reach a canvas they could not open.
          open_canvas_id: openCanvasId,
          // ent#610 — the message this turn replies to. An id only: the server
          // quotes the stored row into the prompt, and refuses (422) one that
          // is not in this caller's thread.
          reply_to_message_id: replyToMessageId || null,
          // #3265 — the files this message carries, by upload name. The server
          // keeps only names in this caller's own uploads, and stores them on
          // the user row so a reload shows them.
          attachments: attachments && attachments.length ? attachments : null,
          // trinity-enterprise#631 — the people this message tags (addresses,
          // as picked). Only when there are some: every other body is unchanged.
          ...(tags && tags.length ? { tags } : {}),
        },
        { headers: this.authHeader }
      )
      return data
    },

    // ent#286: begin a turn and get its id back immediately (202), so the UI can
    // show live tool activity while the agent works. The synchronous
    // `sendPortalChat` above is untouched — it stays the documented API surface
    // for headless clients (ent#83), and is still the fallback when streaming
    // is unavailable.
    async startPortalChat(agentName, message, sessionId = null,
                    { newThread = false, openCanvasId = null, model = null, replyToMessageId = null,
                      attachments = null, tags = null, voiceCallId = null, idempotencyKey = null } = {}) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/chat/stream`,
        {
          message,
          session_id: sessionId,
          new_thread: newThread,
          model: model || null,
          // ent#555 — the canvas on screen, so "add a column to this" resolves.
          // Server-validated: an id the caller cannot see is discarded there,
          // so sending it is never a way to reach a canvas they could not open.
          open_canvas_id: openCanvasId,
          // ent#610 — the message this turn replies to. An id only: the server
          // quotes the stored row into the prompt, and refuses (422) one that
          // is not in this caller's thread.
          reply_to_message_id: replyToMessageId || null,
          // #3265 — the files this message carries, by upload name. The server
          // keeps only names in this caller's own uploads, and stores them on
          // the user row so a reload shows them.
          attachments: attachments && attachments.length ? attachments : null,
          // trinity-enterprise#1046 — this turn is part of the live Direct call.
          voice_call_id: voiceCallId || null,
          // trinity-enterprise#631 — the people this message tags (addresses,
          // as picked). Only when there are some: every other body is unchanged.
          ...(tags && tags.length ? { tags } : {}),
        },
        // trinity-enterprise#1195: a task's Start sends its first message with
        // a deterministic key, so a double click or a retry runs ONE turn
        // (Invariant #18). Every other caller is unchanged.
        { headers: idempotencyKey ? { ...this.authHeader, 'Idempotency-Key': idempotencyKey } : this.authHeader }
      )
      return data   // {execution_id, session_id}
    },

    // ent#155: stop one of my own in-flight turns. Roster-scoped and
    // started-by-this-caller-scoped server-side; a turn that already ended
    // answers `already_terminal` rather than an error, because losing that
    // race is not something the person can act on.
    async cancelPortalTurn(agentName, executionId) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/executions/${executionId}/terminate`,
        {},
        { headers: this.authHeader }
      )
      return data
    },

    // Read one turn's live log. `fetch` + ReadableStream rather than
    // EventSource: EventSource cannot send an Authorization header, which would
    // force the portal token into the query string — the same credential-in-URL
    // leak #550 removed from WebSockets. `onEvent` is called per parsed SSE
    // payload; the promise resolves when the stream ends.
    async streamPortalExecution(agentName, executionId, onEvent, { signal } = {}) {
      const res = await fetch(
        `/api/enterprise/client-portal/agents/${agentName}/executions/${executionId}/stream`,
        { headers: { ...this.authHeader, Accept: 'text/event-stream' }, signal }
      )
      if (!res.ok || !res.body) throw new Error(`stream failed: ${res.status}`)

      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      // SSE frames are separated by a blank line and can be split across
      // chunks, so parse on the boundary rather than per chunk.
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const frames = buffer.split('\n\n')
        buffer = frames.pop() || ''
        for (const frame of frames) {
          const line = frame.split('\n').find((l) => l.startsWith('data:'))
          if (!line) continue
          let payload
          try { payload = JSON.parse(line.slice(5).trim()) } catch { continue }
          onEvent(payload)
          if (payload?.type === 'stream_end') return
        }
      }
    },

    // --- Multi-agent chats, backed by rooms (ent#361) ------------------------
    //
    // A chat with ONE agent stays a portal thread: that path resumes, streams
    // and reattaches (ent#358/#286). A chat with two or more is a room, because
    // rooms are the only substrate that models several agents, @mention-waking
    // and per-participant budgets. The sidebar merges both.

    // #2128 — ONE chokepoint in front of every room call. A build with no rooms
    // substrate must never issue one: the request is a guaranteed 4xx whose
    // generic failure copy is the dead end this issue is about.
    //
    // Applied to all FIVE room actions, not just the two reachable today. Three
    // of them have exactly one caller each, inside a component the render gate
    // stops mounting — so gating them is redundant *for the current call graph*,
    // which is precisely the claim `learnings.md` 2026-07-01 records failing: a
    // kill-switch is only as airtight as its least-gated entry point. Cost:
    // three lines. Deliberate, not oversight.
    _requireRooms() {
      if (this.multiAgentChatAvailable) return
      const err = new Error(MULTI_AGENT_UNAVAILABLE)
      // A typed code, never message-sniffing: the view has to tell this apart
      // from a transport failure, which needs different copy.
      err.code = 'rooms_unavailable'
      throw err
    },

    // The capability can vanish BETWEEN the roster load and the confirm (an
    // entitlement lapsing, an instance restarted into lockdown). A definitive
    // refusal from the rooms endpoint itself is evidence the substrate is gone,
    // so lower the flag and let the picker collapse on the same tick. Without
    // this the gate is correct at load and still dead-ends mid-session.
    //
    // 404/403 only. A network error or a 5xx is "could not ask", not "is
    // absent", and lowering on those would unmount a live room over a blip.
    //
    // But the STATUS ALONE IS NOT THE SIGNAL, and reading it as one is a live
    // bug: on a fully entitled instance the rooms module answers "you cannot
    // reach that agent" with a 403 and "you are not in that room" with a
    // uniform 404. Lowering on those turns one denied request into a
    // session-long false claim about the operator's build — and overwrites the
    // only message that tells the user what to do.
    //
    // The two are cleanly separable by the BODY, because absence and denial are
    // authored by different layers: a module that is SERVING answers with its
    // own structured `detail: {code, message}`, while absence is a plain string
    // — FastAPI's own "Not Found" when the route was never mounted, and the
    // entitlement gate's one-sentence 403 when it is mounted but unlicensed. A
    // coded detail therefore PROVES the substrate is present; treat it as an
    // ordinary refusal and let the caller surface the server's own words.
    //
    // Runs on all FIVE room calls, for the same reason `_requireRooms` does —
    // and here it is not redundant. `refreshThreads()` is event-driven, not
    // periodic, so a capability that lapses while a room is OPEN is only ever
    // observed by the room's own calls: without this the 3s poll swallows its
    // 404 (`load()` only reports on a full load), sending shows the generic
    // "That message was not delivered.", and the state never converges — the
    // gate is correct at load and the room is a dead end for the rest of the
    // session. With it, the poll lowers the flag, `<PortalRoom>` unmounts, and
    // the room route's honest refusal takes the stage. That is AC #4 holding
    // THROUGH a transition, and it is only safe because of the discriminator
    // above: `/api/rooms/:id` answers a uniform coded 404 for a room the caller
    // is not in, and reading THAT as absence would let a stale room link switch
    // an entitled workspace to single-select.
    _noteRoomsRefusal(err) {
      const status = err?.response?.status
      if (status !== 404 && status !== 403) return err
      const detail = err?.response?.data?.detail
      if (detail && typeof detail === 'object' && detail.code) return err
      this.multiAgentChatAvailable = false
      err.code = 'rooms_unavailable'
      err.message = MULTI_AGENT_UNAVAILABLE
      return err
    },

    async createRoom(agentNames, name) {
      this._requireRooms()
      try {
        const { data } = await portalHttp.post(
          '/api/rooms',
          { name: name || 'New room', agents: agentNames },
          { headers: this.authHeader }
        )
        return data
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    async fetchRooms() {
      // Returns [] rather than throwing: this one is called on every sidebar
      // refresh and its caller already treats "no rooms" as normal. Returning
      // early removes a guaranteed-4xx round-trip per refresh.
      if (!this.multiAgentChatAvailable) return []
      try {
        const { data } = await joinedGet('/api/rooms', { headers: this.authHeader })
        return (data.rooms || []).map((r) => ({ ...r, is_room: true }))
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    // ent#360 — the agent page. One call for the whole page: it is one screen,
    // and fetching header/stats/asks/work separately renders it in pieces.
    async fetchAgentPage(agentName, window = '7d') {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/page`,
        { headers: this.authHeader, params: { window } },
      )
      return data
    },

    async fetchAgentReports(agentName) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/reports`,
        { headers: this.authHeader },
      )
      return data.reports || []
    },

    // ent#366 — one click on a message or a deliverable. Deliberately NOT
    // fail-soft like the deliverables read: a rating that silently did not
    // record would leave the person believing they were heard, so the caller
    // gets the error and shows it next to the control.
    async submitRating(agentName, body) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/ratings`,
        body,
        { headers: this.authHeader },
      )
      return data
    },

    // ent#365 — deliverables produced in ONE chat, for the inline cards. Same
    // endpoint, narrowed server-side: the audience condition is applied
    // regardless, so a session id belonging to someone else returns nothing
    // rather than their deliverables. Fail-soft to [] — a chat that cannot list
    // its deliverables must still be a working chat.
    async fetchSessionDeliverables(agentName, sessionId) {
      try {
        return await this.fetchSessionDeliverablesStrict(agentName, sessionId)
      } catch {
        return []
      }
    },

    // trinity-enterprise#610 (D11): the same read, but it RETHROWS. The Inbox
    // pane must tell "this chat has no deliverables" from "the list failed" —
    // the fail-soft twin above cannot, by design.
    async fetchSessionDeliverablesStrict(agentName, sessionId) {
      if (!agentName || !sessionId) return []
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/reports`,
        { headers: this.authHeader, params: { session_id: sessionId } },
      )
      return data.reports || []
    },

    // #2162: `rowsLimit` windows a TABULAR payload server-side. Sent on every
    // expand — the server decides whether the payload actually has a row axis,
    // so the client never predicts the shape from an agent-authored
    // `display_hint` that can disagree with what was filed. A non-tabular
    // payload simply comes back whole with no `row_meta`.
    async fetchAgentReport(agentName, reportId, { rowsOffset, rowsLimit } = {}) {
      const params = {}
      if (rowsLimit !== undefined && rowsLimit !== null) {
        params.rows_limit = rowsLimit
        params.rows_offset = rowsOffset || 0
      }
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/reports/${encodeURIComponent(reportId)}`,
        { headers: this.authHeader, params },
      )
      return data
    },

    // --- Reports tab orchestration (#2162) --------------------------------
    //
    // Lives in the store, not the component (design contract #21: loading flags
    // belong to stores). That is not only tidiness — it is what makes the three
    // riskiest paths here testable at all, since this project has no
    // component-mount harness but does unit-test store fetchers against a
    // mocked axios.
    //
    // EVERY await is generation-guarded. Clearing refs on agent switch cannot
    // cancel a promise already in flight, so without this:
    //
    //   on agent A, open Reports   → fetch starts
    //   click agent B              → state cleared
    //   A's fetch resolves         → writes A's reports into the cleared state
    //   open Reports on B          → "already loaded" → no refetch
    //                              → A's reports render under B's name
    //
    // …which is the ent#359 class of bug, and adding a `reportsLoaded` flag
    // makes it PERMANENT rather than self-correcting: B stays marked
    // loaded-with-A's-data for the life of the mount. The flag and the guard
    // have to ship together.

    /**
     * Forget everything the agent panel holds for the person reading it: these
     * parts are kept by agent NAME, so the next person to open the same agent in
     * this tab would read them (trinity-enterprise#1621). Each reset also makes
     * a request still in flight land nowhere. The conversation's two go with
     * them: the pictures, and the files that would go along into a room.
     *
     * `reload`: the person changed while the panel is open (another account
     * adopted in place), so what was held is read again as them. A part loads on
     * mount or on an agent change only, and neither happens here.
     */
    dropPersonViews({ reload = false } = {}) {
      this.personEpoch += 1
      for (const part of ['Reports', 'Memory', 'Role', 'Decisions', 'Suggestions', 'Autonomy']) {
        const agent = this[`${part.toLowerCase()}Agent`]
        this[`resetAgent${part}`]()
        if (reload && agent) this[`loadAgent${part}`](agent)
      }
      forgetThumbnails()
      this.uploadCarryLog = []
      this.uploadsCarriedAt = {}
    },

    /** Drop all report state and invalidate every in-flight report request. */
    resetAgentReports(agentName = null) {
      this._reportsGeneration += 1
      this.reportsAgent = agentName
      this.reports = []
      this.reportsLoaded = false
      this.reportsError = null
      this.reportPayloads = {}
      this.reportRowMeta = {}
      this.reportErrors = {}
      this._reportInFlight = {}
    },

    // ---- ent#637: the viewer's memory with an agent ------------------------

    resetAgentMemory(agentName = null) {
      this._memoryGeneration += 1
      this.memoryAgent = agentName
      this.memory = null
      this.memoryLoaded = false
      this.memoryError = null
      this.memoryUndoError = null
      this.memoryUndoing = null
      this.memoryLoadingMore = false
      this.memoryMoreError = null
    },

    /**
     * Read the viewer's memory. `keepRows` (ent#962) re-reads at least that
     * many history rows, following the cursor, so a refresh after Undo keeps
     * the list as long as it was and every Undo flag comes from one read.
     */
    async loadAgentMemory(agentName, { keepRows = 0 } = {}) {
      if (this.memoryAgent !== agentName) this.resetAgentMemory(agentName)
      const gen = this._memoryGeneration
      this.memoryError = null
      const url = `/api/enterprise/client-portal/agents/${agentName}/memory`
      try {
        const { data } = await portalHttp.get(url, { headers: this.authHeader })
        if (gen !== this._memoryGeneration) return
        let writes = data?.writes || []
        let cursor = data?.next_before || null
        while (cursor && writes.length < keepRows) {
          const page = await portalHttp.get(url, { headers: this.authHeader, params: { before: cursor } })
          if (gen !== this._memoryGeneration) return
          writes = writes.concat(page.data?.writes || [])
          cursor = page.data?.next_before || null
        }
        this.memory = { ...data, writes, next_before: cursor }
        this.memoryLoaded = true
      } catch {
        if (gen !== this._memoryGeneration) return
        this.memoryError = 'The request failed. Check your connection and try again.'
      }
    },

    /** The next page of the viewer's memory history (ent#962), by cursor. */
    async loadMoreAgentMemory(agentName) {
      if (this.memoryAgent !== agentName || !this.memory?.next_before || this.memoryLoadingMore) return
      const gen = this._memoryGeneration
      this.memoryLoadingMore = true
      this.memoryMoreError = null
      try {
        const { data } = await portalHttp.get(
          `/api/enterprise/client-portal/agents/${agentName}/memory`,
          { headers: this.authHeader, params: { before: this.memory.next_before } },
        )
        if (gen !== this._memoryGeneration) return
        const seen = new Set((this.memory.writes || []).map((w) => w.id))
        this.memory = {
          ...this.memory,
          writes: (this.memory.writes || []).concat((data?.writes || []).filter((w) => !seen.has(w.id))),
          next_before: data?.next_before || null,
        }
      } catch {
        if (gen !== this._memoryGeneration) return
        this.memoryMoreError = 'Could not load more changes. Try again.'
      } finally {
        if (gen === this._memoryGeneration) this.memoryLoadingMore = false
      }
    },

    /**
     * Undo one write: the notes revert to what they were before it. The
     * server decides what is undoable (latest, not already undone) and names
     * a refusal (`not_latest` / `already_undone`) — rendered next to the
     * control, never swallowed. On success the payload is re-read so the
     * list and the notes come from the same read.
     */
    async undoMemoryWrite(agentName, writeId) {
      const gen = this._memoryGeneration
      this.memoryUndoError = null
      this.memoryUndoing = writeId
      try {
        await portalHttp.post(
          `/api/enterprise/client-portal/agents/${agentName}/memory/writes/${writeId}/undo`,
          null, { headers: this.authHeader },
        )
        if (gen !== this._memoryGeneration) return true
        await this.loadAgentMemory(agentName, { keepRows: (this.memory?.writes || []).length })
        return true
      } catch (e) {
        if (gen !== this._memoryGeneration) return false
        const d = e?.response?.data?.detail
        this.memoryUndoError = (d && typeof d === 'object' && d.message)
          || (typeof d === 'string' ? d : null)
          || 'Could not undo that change. Try again.'
        return false
      } finally {
        if (gen === this._memoryGeneration) this.memoryUndoing = null
      }
    },

    // ---- ent#527: the role card ------------------------------------------

    resetAgentRole(agentName = null) {
      this._roleGeneration += 1
      this.roleAgent = agentName
      this.role = null
      this.roleLoaded = false
      this.roleError = null
      this.roleFlipError = null
      this.roleFlipping = false
    },

    async loadAgentRole(agentName) {
      if (this.roleAgent !== agentName) this.resetAgentRole(agentName)
      const gen = this._roleGeneration
      this.roleError = null
      try {
        const { data } = await portalHttp.get(
          `/api/enterprise/client-portal/agents/${agentName}/role`,
          { headers: this.authHeader },
        )
        if (gen !== this._roleGeneration) return
        this.role = data
        this.roleLoaded = true
      } catch {
        if (gen !== this._roleGeneration) return
        this.roleError = 'The request failed. Check your connection and try again.'
      }
    },

    /** The owner's flip (#663). A named refusal lands next to the control. */
    async flipAgentReadiness(agentName, status) {
      const gen = this._roleGeneration
      this.roleFlipError = null
      this.roleFlipping = true
      try {
        await portalHttp.post(
          `/api/enterprise/client-portal/agents/${agentName}/role/readiness`,
          { status }, { headers: this.authHeader },
        )
        if (gen !== this._roleGeneration) return true
        await this.loadAgentRole(agentName)
        return true
      } catch (e) {
        if (gen !== this._roleGeneration) return false
        const d = e?.response?.data?.detail
        this.roleFlipError = (d && typeof d === 'object' && d.message)
          || (typeof d === 'string' ? d : null)
          || 'Could not change readiness. Try again.'
        return false
      } finally {
        if (gen === this._roleGeneration) this.roleFlipping = false
      }
    },

    // ---- ent#465: suggestions ------------------------------------------

    resetAgentSuggestions(agentName = null) {
      this._suggestionsGeneration += 1
      this.suggestionsAgent = agentName
      this.suggestions = null
      this.suggestionsLoaded = false
      this.suggestionsError = null
      this.suggestionsFetchedAt = 0
      this.suggestionError = null
      this._suggestionsInFlight = null
      this._suggestionsDismissed = []
    },

    /**
     * Load (or reuse, when fresh) this agent's suggestions. Two placements
     * mount at once, so a fetch younger than `SUGGESTIONS_FRESH_MS` is reused
     * rather than repeated; `force` bypasses it.
     */
    async loadAgentSuggestions(agentName, { force = false } = {}) {
      if (this.suggestionsAgent !== agentName) this.resetAgentSuggestions(agentName)
      if (!force && this.suggestionsLoaded && Date.now() - this.suggestionsFetchedAt < SUGGESTIONS_FRESH_MS) return
      // Both placements mount together: the second caller joins the first
      // request instead of sending (and making the agent answer) its own.
      if (!force && this._suggestionsInFlight) return this._suggestionsInFlight
      const gen = this._suggestionsGeneration
      const seq = ++this._suggestionsLoadSeq
      this.suggestionsError = null
      this._suggestionsDismissed = []
      // Superseded: an older load answering after a newer (forced) one must not
      // overwrite it — same generation, so the agent guard alone cannot tell.
      const stale = () => gen !== this._suggestionsGeneration || seq !== this._suggestionsLoadSeq
      const run = (async () => {
        try {
          const { data } = await portalHttp.get(
            `/api/enterprise/client-portal/agents/${encodeURIComponent(agentName)}/suggestions`,
            { headers: this.authHeader },
          )
          if (stale()) return
          // A dismiss that landed while this load was in flight must not come
          // back with it (the server may have answered before the write).
          const gone = new Set(this._suggestionsDismissed)
          const list = (data.suggestions || []).filter((x) => !gone.has(x.key))
          this.suggestions = { ...data, suggestions: list, total: Math.max(0, (data.total || 0) - ((data.suggestions || []).length - list.length)) }
          this.suggestionsLoaded = true
          this.suggestionsFetchedAt = Date.now()
        } catch {
          if (stale()) return
          this.suggestionsError = "Couldn't load suggestions. Check your connection and try again."
        } finally {
          if (gen === this._suggestionsGeneration && this._suggestionsInFlight === run) this._suggestionsInFlight = null
        }
      })()
      this._suggestionsInFlight = run
      return run
    },

    /**
     * Dismiss: hidden at once, restored with the error beside it if the write
     * fails (design system p18 — a verb's failure sits next to its control).
     */
    async dismissSuggestion(agentName, key) {
      const gen = this._suggestionsGeneration
      const list = this.suggestions?.suggestions || []
      const index = list.findIndex((s) => s.key === key)
      const removed = index >= 0 ? list[index] : null
      this.suggestionError = null
      if (removed) {
        this.suggestions = {
          ...this.suggestions,
          suggestions: list.filter((s) => s.key !== key),
          total: Math.max(0, (this.suggestions.total || 0) - 1),
        }
      }
      this._suggestionsDismissed = [...this._suggestionsDismissed, key]
      try {
        await portalHttp.post(
          `/api/enterprise/client-portal/agents/${encodeURIComponent(agentName)}/suggestions/feedback`,
          { key, action: 'dismiss' }, { headers: this.authHeader },
        )
        return true
      } catch {
        if (gen !== this._suggestionsGeneration) return false
        this._suggestionsDismissed = this._suggestionsDismissed.filter((k) => k !== key)
        // Put back only the item this dismiss removed, into whatever list is
        // current now — never a snapshot that a newer load has replaced.
        const now = this.suggestions?.suggestions || []
        if (removed && !now.some((s) => s.key === key)) {
          const next = now.slice()
          next.splice(Math.min(index, next.length), 0, removed)
          this.suggestions = { ...this.suggestions, suggestions: next, total: (this.suggestions.total || 0) + 1 }
        }
        this.suggestionError = { key, message: "Couldn't dismiss that. Try again." }
        return false
      }
    },

    /**
     * Accept is recorded for usefulness only. The action itself (prefill, open,
     * link) has already happened on the client, so a failed record is not the
     * person's problem and is deliberately not surfaced.
     */
    async acceptSuggestion(agentName, key) {
      try {
        await portalHttp.post(
          `/api/enterprise/client-portal/agents/${encodeURIComponent(agentName)}/suggestions/feedback`,
          { key, action: 'accept' }, { headers: this.authHeader },
        )
      } catch { /* usefulness data only — see the docblock */ }
    },

    clearSuggestionError() { this.suggestionError = null },

    // ---- ent#641: the autonomy dial --------------------------------------

    resetAgentAutonomy(agentName = null) {
      this._autonomyGeneration += 1
      this.autonomyAgent = agentName
      this.autonomy = null
      this.autonomyLoaded = false
      this.autonomyError = null
      this.autonomyActionError = null
      this.autonomyBusy = null
    },

    async loadAgentAutonomy(agentName) {
      if (this.autonomyAgent !== agentName) this.resetAgentAutonomy(agentName)
      const gen = this._autonomyGeneration
      this.autonomyError = null
      try {
        const { data } = await portalHttp.get(
          `/api/enterprise/client-portal/agents/${agentName}/autonomy`,
          { headers: this.authHeader },
        )
        if (gen !== this._autonomyGeneration) return
        this.autonomy = data
        this.autonomyLoaded = true
      } catch {
        if (gen !== this._autonomyGeneration) return
        this.autonomyError = 'The request failed. Check your connection and try again.'
      }
    },

    /** hold (anyone, own seat) / release (owner only — a grant). */
    async actOnAskClass(agentName, askClass, body) {
      const gen = this._autonomyGeneration
      this.autonomyActionError = null
      this.autonomyBusy = askClass
      try {
        const { data } = await portalHttp.post(
          `/api/enterprise/client-portal/agents/${agentName}/autonomy/classes/${encodeURIComponent(askClass)}`,
          body, { headers: this.authHeader },
        )
        if (gen !== this._autonomyGeneration) return data
        await this.loadAgentAutonomy(agentName)
        return data
      } catch (e) {
        if (gen !== this._autonomyGeneration) return null
        const d = e?.response?.data?.detail
        this.autonomyActionError = {
          askClass,
          message: (d && typeof d === 'object' && d.message) || (typeof d === 'string' ? d : null)
            || 'That did not work. Try again.',
        }
        return null
      } finally {
        if (gen === this._autonomyGeneration) this.autonomyBusy = null
      }
    },

    // ---- ent#638: the seat decision record ------------------------------

    resetAgentDecisions(agentName = null) {
      this._decisionsGeneration += 1
      this.decisionsAgent = agentName
      this.decisions = null
      this.decisionsLoaded = false
      this.decisionsError = null
      this.decisionError = null
      this.decisionBusy = null
    },

    async loadAgentDecisions(agentName) {
      if (this.decisionsAgent !== agentName) this.resetAgentDecisions(agentName)
      const gen = this._decisionsGeneration
      this.decisionsError = null
      try {
        const { data } = await portalHttp.get(
          `/api/enterprise/client-portal/agents/${agentName}/decisions`,
          { headers: this.authHeader },
        )
        if (gen !== this._decisionsGeneration) return
        this.decisions = data
        this.decisionsLoaded = true
      } catch {
        if (gen !== this._decisionsGeneration) return
        this.decisionsError = 'The request failed. Check your connection and try again.'
      }
    },

    _decisionRefusal(e) {
      const d = e?.response?.data?.detail
      if (d && typeof d === 'object') {
        return { code: d.code || null, message: d.message || 'The record was refused.',
                 fields: (d.receipt && d.receipt.fields) || {} }
      }
      return { code: null, message: typeof d === 'string' ? d : 'The request failed. Try again.', fields: {} }
    },

    /** Record a decision for my seat. Returns the result or null on refusal. */
    async recordSeatDecision(agentName, body) {
      const gen = this._decisionsGeneration
      this.decisionError = null
      this.decisionBusy = 'record'
      try {
        const { data } = await portalHttp.post(
          `/api/enterprise/client-portal/agents/${agentName}/decisions`,
          body, { headers: this.authHeader },
        )
        if (gen !== this._decisionsGeneration) return data
        await this.loadAgentDecisions(agentName)
        return data
      } catch (e) {
        if (gen !== this._decisionsGeneration) return null
        this.decisionError = this._decisionRefusal(e)
        return null
      } finally {
        if (gen === this._decisionsGeneration) this.decisionBusy = null
      }
    },

    /** close / reverse / reconfirm / supersede one of my decisions. */
    async actOnSeatDecision(agentName, decisionId, body) {
      const gen = this._decisionsGeneration
      this.decisionError = null
      this.decisionBusy = decisionId
      try {
        const { data } = await portalHttp.post(
          `/api/enterprise/client-portal/agents/${agentName}/decisions/${decisionId}/actions`,
          body, { headers: this.authHeader },
        )
        if (gen !== this._decisionsGeneration) return data
        await this.loadAgentDecisions(agentName)
        return data
      } catch (e) {
        if (gen !== this._decisionsGeneration) return null
        this.decisionError = { ...this._decisionRefusal(e), decisionId }
        return null
      } finally {
        if (gen === this._decisionsGeneration) this.decisionBusy = null
      }
    },

    async loadAgentReports(agentName) {
      // Self-correcting: a caller that loads for a different agent without
      // resetting first gets the reset anyway, rather than merging two agents.
      if (this.reportsAgent !== agentName) this.resetAgentReports(agentName)
      const gen = this._reportsGeneration
      this.reportsError = null
      try {
        const rows = await this.fetchAgentReports(agentName)
        if (gen !== this._reportsGeneration) return
        this.reports = rows
        // Only a SUCCEEDED fetch may set this: the empty state gates on it, and
        // an empty list after a failure is the wrong sentence (contract #15).
        this.reportsLoaded = true
      } catch {
        if (gen !== this._reportsGeneration) return
        // Paired with `LoadFailed`'s title ("Couldn't load reports"), so this
        // says what to DO rather than restating what happened (contract #25).
        this.reportsError = 'The request failed. Check your connection and try again.'
      }
    },

    async loadAgentReport(agentName, reportId) {
      if (this.reportPayloads[reportId] || this._reportInFlight[reportId]) return
      const gen = this._reportsGeneration
      this._reportInFlight = { ...this._reportInFlight, [reportId]: true }
      // Clear a previous failure up front, so a retry that succeeds does not
      // leave the error banner sitting under a rendered report.
      const { [reportId]: _dropped, ...remainingErrors } = this.reportErrors
      this.reportErrors = remainingErrors
      try {
        const data = await this.fetchAgentReport(agentName, reportId, {
          rowsOffset: 0, rowsLimit: ROWS_PAGE,
        })
        if (gen !== this._reportsGeneration) return
        const payload = data?.payload ?? {}
        this.reportPayloads = { ...this.reportPayloads, [reportId]: payload }
        // `row_meta` present ⇒ the server windowed a real table. Absent ⇒ a
        // bounded document, and no paging footer must render for it.
        const meta = data?.row_meta
        if (meta && Array.isArray(payload.rows)) {
          this.reportRowMeta = {
            ...this.reportRowMeta,
            [reportId]: { total: meta.total, loaded: payload.rows.length },
          }
        }
      } catch {
        if (gen !== this._reportsGeneration) return
        // Deliberately NOT written into reportPayloads: a `{error: …}` object
        // there would be handed to the renderer and presented AS a report.
        //
        // Retryable regardless of status: the read swallows a DB fault into the
        // same 404 a missing report gets (invariant #8), so the client cannot
        // tell a transient failure from a gone report — and stranding someone on
        // a transient one is the worse of the two mistakes.
        this.reportErrors = {
          ...this.reportErrors, [reportId]: 'Could not load this report.',
        }
      } finally {
        // Generation-guarded like every other write: a reset already emptied
        // this map, so clearing "our" key afterwards would clear a NEW request's
        // marker instead and let a duplicate through — the guard leaking through
        // its own bookkeeping.
        if (gen === this._reportsGeneration) {
          const { [reportId]: _done, ...stillInFlight } = this._reportInFlight
          this._reportInFlight = stillInFlight
        }
      }
    },

    /** Dismiss one report's error banner without retrying (contract #18). */
    clearReportError(reportId) {
      if (!this.reportErrors[reportId]) return
      const { [reportId]: _dropped, ...rest } = this.reportErrors
      this.reportErrors = rest
    },

    async loadMoreReportRows(agentName, reportId) {
      const meta = this.reportRowMeta[reportId]
      const current = this.reportPayloads[reportId]
      // Terminal guard. Without it a click at loaded === total appends [],
      // `loaded` never moves, and ReportTable's `meta.total > rows.length`
      // never goes false — a permanently visible, permanently inert button.
      if (!meta || !current || meta.loaded >= meta.total) return
      if (this._reportInFlight[reportId]) return
      const gen = this._reportsGeneration
      this._reportInFlight = { ...this._reportInFlight, [reportId]: true }
      try {
        const data = await this.fetchAgentReport(agentName, reportId, {
          rowsOffset: meta.loaded, rowsLimit: ROWS_PAGE,
        })
        if (gen !== this._reportsGeneration) return
        const next = data?.payload?.rows
        const nextMeta = data?.row_meta
        if (!Array.isArray(next) || !nextMeta) return
        // Re-read through the store rather than trusting the `current` captured
        // before the await — the same reason the operator store captures it.
        const held = this.reportPayloads[reportId]
        if (!held || !Array.isArray(held.rows)) return
        const merged = [...held.rows, ...next]
        this.reportPayloads = {
          ...this.reportPayloads, [reportId]: { ...held, rows: merged },
        }
        this.reportRowMeta = {
          ...this.reportRowMeta,
          [reportId]: { total: nextMeta.total, loaded: merged.length },
        }
      } catch {
        if (gen !== this._reportsGeneration) return
        this.reportErrors = {
          ...this.reportErrors, [reportId]: 'Could not load more rows.',
        }
      } finally {
        // Generation-guarded like every other write: a reset already emptied
        // this map, so clearing "our" key afterwards would clear a NEW request's
        // marker instead and let a duplicate through — the guard leaking through
        // its own bookkeeping.
        if (gen === this._reportsGeneration) {
          const { [reportId]: _done, ...stillInFlight } = this._reportInFlight
          this._reportInFlight = stillInFlight
        }
      }
    },

    // ent#359 — per-viewer star + unread state, for BOTH chat kinds in one call.
    // Threads and rooms come from different endpoints (and different repos) but
    // sort into a single sidebar list, so their view state has to arrive
    // together or the list would reshuffle as the second response landed.
    //
    // Keyed `${kind}:${id}`: the two id spaces are independent, so an id alone
    // is not a key.
    // trinity-enterprise#610 (D5): called with NO argument it returns the
    // `kind:id` → entry map, exactly as before — every existing caller keeps
    // its shape. Called with an options object it returns `{state, previews}`:
    // `previews` maps `kind:id` → `{latest, first_unread_message_id}` for the
    // entries the server enriched (only with `previews: true`, only while the
    // Inbox is mounted). Counts and previews come from one response, so the
    // row's "N new" and its excerpt cannot drift. An older backend ignores the
    // flag and `previews` is simply empty.
    // #4671: something the Workspace's lists describe changed without a write
    // on this transport — a turn ended (the reply came over the stream), a
    // push arrived. A read issued after this never joins one that left before
    // it. See `joinedGet` above.
    noteWorkspaceChange() {
      markChanged()
    },

    async fetchChatState(opts) {
      const withPreviews = !!(opts && opts.previews)
      const { data } = await joinedGet('/api/enterprise/client-portal/chat-state', {
        headers: this.authHeader,
        ...(withPreviews ? { params: { previews: true } } : {}),
      })
      const out = {}
      const previews = {}
      if (data && data.as_of) this.chatStateAsOf = laterInstant(this.chatStateAsOf, data.as_of)
      for (const c of data.chats || []) {
        if (!(c && c.kind && c.id)) continue
        const key = `${c.kind}:${c.id}`
        out[key] = c
        if (c.latest || c.first_unread_message_id) {
          previews[key] = { latest: c.latest || null, first_unread_message_id: c.first_unread_message_id || null }
        }
      }
      return opts === undefined ? out : { state: out, previews }
    },

    async setChatStar(kind, chatId, starred) {
      const url = `/api/enterprise/client-portal/chat-state/${kind}/${encodeURIComponent(chatId)}/star`
      const cfg = { headers: this.authHeader }
      if (starred) await portalHttp.put(url, null, cfg)
      else await portalHttp.delete(url, cfg)
    },

    // Fire-and-forget by design: a failed read marker leaves a stale badge,
    // which is not worth interrupting navigation over, and the next state fetch
    // corrects it.
    //
    // trinity-enterprise#1010: `through` is the newest instant this client held
    // for the chat — the cursor moves there, not to the server's now, so an
    // arrival after the last fetch still counts. Omitted, it falls back to the
    // last chat-state `as_of`; with neither — or READ_UP_TO_NOW — no body, and
    // the server reads up to now.
    async markChatRead(kind, chatId, through) {
      try {
        await this.markChatReadStrict(kind, chatId, through)
      } catch { /* stale badge only */ }
    },

    // trinity-enterprise#610 (D11): the same write, but it RETHROWS. Mark all
    // read settles many of these and must report how many failed —
    // `markChatRead` swallows every error by design, so `Promise.allSettled`
    // over it would report zero failures even if all of them failed.
    //
    // Before any chat state was read there is no `as_of`, and a `through` taken
    // from one chat's rows would also be the viewer's FIRST read — the ent#557
    // account baseline, set at that instant for every chat they never opened.
    // So with no `as_of` yet, no body: the server reads up to now, as before #1010.
    async markChatReadStrict(kind, chatId, through) {
      const held = through === READ_UP_TO_NOW || !this.chatStateAsOf
        ? null : laterInstant(this.chatStateAsOf, through)
      const key = `${kind}:${chatId}`
      this.readCovered = { ...this.readCovered, [key]: laterInstant(this.readCovered[key], held || this.chatStateAsOf) }
      await portalHttp.post(
        `/api/enterprise/client-portal/chat-state/${kind}/${encodeURIComponent(chatId)}/read`,
        held ? { through: held } : null,
        { headers: this.authHeader },
      )
    },

    // `since` is the seq cursor: 0 loads the whole transcript, a later value
    // fetches only what the client has not seen.
    async fetchRoom(roomId, since = 0) {
      this._requireRooms()
      try {
        const { data } = await portalHttp.get(`/api/rooms/${roomId}`, {
          headers: this.authHeader, params: { since },
        })
        return data
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    // trinity-enterprise#631: `tags` are the PEOPLE the message tags (addresses,
    // as picked) — sent only when there are some, so every other post's body
    // is byte-identical to before.
    async postRoomMessage(roomId, content, { tags = [] } = {}) {
      this._requireRooms()
      try {
        const { data } = await portalHttp.post(
          `/api/rooms/${roomId}/messages`,
          tags && tags.length ? { content, tags } : { content },
          { headers: this.authHeader }
        )
        return data   // {room_id, seq, mentions, woke, tags}
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    // trinity#4302 — a person wakes the agents a paused mention chain left
    // waiting. `seq` is `room.paused_chain.seq`; the server's receipt is the
    // once-per-stop guard, so no Idempotency-Key is sent from here.
    async continueRoomChain(roomId, seq) {
      this._requireRooms()
      try {
        const { data } = await portalHttp.post(
          `/api/rooms/${encodeURIComponent(roomId)}/continue`, { seq },
          { headers: this.authHeader }
        )
        return data   // {room_id, seq, woke}
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    async addRoomParticipant(roomId, agentName) {
      this._requireRooms()
      try {
        const { data } = await portalHttp.post(
          `/api/rooms/${roomId}/participants`, { agent_name: agentName, role: 'member' },
          { headers: this.authHeader }
        )
        return data
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    // trinity-enterprise#701 — a person leaves a room. The room is gone for
    // them afterwards (the server answers its uniform 404).
    async leaveRoom(roomId) {
      this._requireRooms()
      try {
        const { data } = await portalHttp.post(
          `/api/rooms/${encodeURIComponent(roomId)}/leave`, {}, { headers: this.authHeader }
        )
        return data
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    // trinity-enterprise#701 — seating a colleague. Offered only when the room
    // says `can_seat_people`; these calls do NOT go through
    // `_noteRoomsRefusal`, because a refusal here is about seating, never a
    // sign that rooms themselves are unavailable.
    async fetchSeatablePeople(roomId, q) {
      const { data } = await portalHttp.get(
        `/api/enterprise/rooms/${encodeURIComponent(roomId)}/seatable`,
        { headers: this.authHeader, params: { q } }
      )
      return Array.isArray(data?.people) ? data.people : []
    },

    async seatPerson(roomId, username, { showHistory = false } = {}) {
      const { data } = await portalHttp.post(
        `/api/enterprise/rooms/${encodeURIComponent(roomId)}/people`,
        { username, show_history: showHistory }, { headers: this.authHeader }
      )
      return data
    },

    async removePerson(roomId, username) {
      const { data } = await portalHttp.delete(
        `/api/enterprise/rooms/${encodeURIComponent(roomId)}/people/${encodeURIComponent(username)}`,
        { headers: this.authHeader }
      )
      return data
    },

    async showPersonHistory(roomId, username) {
      const { data } = await portalHttp.post(
        `/api/enterprise/rooms/${encodeURIComponent(roomId)}/people/${encodeURIComponent(username)}/history`,
        {}, { headers: this.authHeader }
      )
      return data
    },

    // The client's conversation threads with an agent (most-recent first) — the
    // chat-history list backing the session switcher.
    //
    // #2579: this read is also the only one that MINTS the pinned Main chat
    // (`list_sessions` → `ensure_main_session`); the cross-agent batch
    // deliberately never does. Returns an ARRAY, not `{ sessions }` — a caller
    // that destructures gets `undefined` and silently takes its miss branch.
    async fetchSessions(agentName) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/sessions`,
        { headers: this.authHeader }
      )
      return data.sessions || []
    },

    // #2579 — the operator-only title-generation health, for the notice under
    // the Workspace tab strip. Same payload the settings panel reads.
    //
    // `portalHttp`, deliberately, not `@/api` — for the credential, not for the
    // bounce. This store's request interceptor is the ONE place that decides a
    // workspace `Authorization` (portal token, else the platform JWT, else
    // nothing), and every other workspace read already goes through it; adding
    // `@/api` here would put a second credential decision in this file for a
    // single diagnostic.
    //
    // Not the bounce: since #2791 `@/api` and `portalHttp` report a 401 to the
    // same handler (`notifyPlatformUnauthorized`), and neither hard-navigates.
    // A dead platform session ends the same way through either — `/login`,
    // carrying this page to come back to (#3444).
    //
    // Fail-soft on purpose: the caller treats any refusal as "no notice". The
    // endpoint is `assert_admin`-gated, which is the authority; the client-side
    // `shouldFetchTitleHealth` gate only avoids the request.
    async fetchTitleGenerationHealth() {
      const { data } = await portalHttp.get('/api/settings/portal-session-policy', {
        headers: this.authHeader,
      })
      return data?.title_generation || null
    },

    // Open a fresh conversation thread ("New chat"). Returns the empty session.
    // ent#473 — a person titles their thread. One PATCH per committed rename;
    // the boundary's named 400 (`invalid_title`) is left on the error for the
    // editor to render verbatim.
    async renameThread(agentName, sessionId, title) {
      const { data } = await portalHttp.patch(
        `/api/enterprise/client-portal/agents/${agentName}/sessions/${encodeURIComponent(sessionId)}`,
        { title },
        { headers: this.authHeader }
      )
      return data
    },

    // ent#841 — close a chat from its tab (archive, never delete), or reopen
    // it. Rethrows: the shell reverts its optimistic move and names the refusal.
    async setThreadArchived(agentName, sessionId, archived) {
      const url = `/api/enterprise/client-portal/agents/${agentName}/sessions/${encodeURIComponent(sessionId)}/archive`
      const cfg = { headers: this.authHeader }
      const { data } = archived ? await portalHttp.put(url, null, cfg) : await portalHttp.delete(url, cfg)
      return data
    },

    // ent#473 — the room twin. Membership-scoped server-side; a coded refusal
    // passes through `_noteRoomsRefusal` untouched (#2128).
    async renameRoom(roomId, name) {
      this._requireRooms()
      try {
        const { data } = await portalHttp.patch(
          `/api/rooms/${roomId}`, { name },
          { headers: this.authHeader }
        )
        return data
      } catch (err) {
        throw this._noteRoomsRefusal(err)
      }
    },

    // ent#534 — start a real-time voice call bound to a Workspace thread. The
    // platform-principal route (uniform 404 for anyone else). The response
    // carries the audio socket's single-use ticket (trinity-enterprise#595),
    // so the socket is authorized by THIS request's credential decision
    // (`authHeader` + the `portalHttp` interceptor) — never by reading a
    // session token for the socket.
    async startWorkspaceVoice(agentName, portalSessionId, voiceName = null, mode = 'live') {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/voice/start`,
        { portal_session_id: portalSessionId, voice_name: voiceName, mode },
        { headers: this.authHeader }
      )
      // trinity-enterprise#1872: sent only on an operator's own Workspace (the facade's rule).
      track('voice_started')
      return data
    },

    async createSession(agentName) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/sessions`,
        {},
        { headers: this.authHeader }
      )
      return data
    },

    // ent#523 — Reset Main: archive what is there, start the agent cold.
    //
    // The error is rethrown UNTOUCHED so the caller can read the server's named
    // 409 (`detail.code` of `turn_in_flight` / `reset_raced`) and say which one
    // happened. Swallowing it into a generic failure is what would make Reset
    // feel broken while a turn runs — the one moment it is most likely to be
    // pressed.
    async resetMainChat(agentName) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/sessions/main/reset`,
        {},
        { headers: this.authHeader }
      )
      return data
    },

    // Voice mode (#78): synthesize a reply to speech via the agent's ElevenLabs
    // voice. Returns a playable object URL for an <audio> src, or null when voice
    // is unavailable / synthesis failed / over the cost cap (caller stays text).
    async synthesizeTts(agentName, text) {
      try {
        const { data } = await portalHttp.post(
          `/api/enterprise/client-portal/agents/${agentName}/tts`,
          { text },
          // ent#440 review: `portalHttp` is created with no `timeout`, and this
          // call is awaited in SPEAKING — the one live state with no timer of
          // its own (barge-in and Stop are its only exits). A hung /tts
          // therefore holds the mic stream open indefinitely with nothing
          // counting, which is the same hot-mic outcome FR-9 forbids that the
          // /stt timeout was added to close. Same 60s bound, same reason.
          { headers: this.authHeader, responseType: 'blob', timeout: 60000 }
        )
        return URL.createObjectURL(data)
      } catch {
        return null
      }
    },

    // Speech-to-text for voice input on browsers without the Web Speech API
    // (Firefox): a recorded audio Blob → transcript via ElevenLabs Scribe.
    async transcribeStt(agentName, blob) {
      const form = new FormData()
      const ext = blob.type.includes('ogg') ? 'ogg' : blob.type.includes('webm') ? 'webm' : blob.type.includes('mp4') ? 'mp4' : 'dat'
      form.append('file', blob, `voice.${ext}`)
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/stt`,
        form,
        // ent#440 review (NEW-1): `portalHttp` is created with no `timeout`,
        // i.e. axios's `timeout: 0` — a hung /stt never settles. That is the
        // root cause behind the hot mic: the hands-free loop sat in
        // TRANSCRIBING with the microphone tracks live until the user pressed
        // Stop. The caller's watchdog now spans this await too, so this is a
        // second layer — but a promise that can never settle is the wrong
        // primitive to hand a UI regardless of who is watching it. Comfortably
        // above a real transcription of a bounded utterance (MAX_UTTERANCE_MS
        // is 30s).
        { headers: this.authHeader, timeout: 60000 }
      )
      return data.text || ''
    },

    // Cross-chat search over the client's conversations (all rostered agents), by
    // thread title or message content. Returns [{agent_name, session_id, title,
    // snippet, last_message_at}] newest-active first.
    async searchChats(query) {
      const { data } = await portalHttp.get('/api/enterprise/client-portal/search', {
        headers: this.authHeader,
        params: { q: query },
      })
      return data.results || []
    },

    // Files a rostered agent has shared (FILES-001), each with a download URL
    // (`?sig=` token is the credential — the download route is public).
    // ent#438 — the canvases this agent published to the people it works
    // with. Metadata only; blocks come per canvas on open, the same split the
    // reports pair uses and for the same reason (a canvas is capped at 512 KiB
    // and a list of them is not a list view).
    async fetchAgentCanvases(agentName) {
      const { data } = await joinedGet(
        `/api/enterprise/client-portal/agents/${agentName}/canvas`,
        { headers: this.authHeader }
      )
      return data.canvases || []
    },

    async fetchAgentCanvas(agentName, canvasId) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/canvas/${encodeURIComponent(canvasId)}`,
        { headers: this.authHeader }
      )
      track('canvas_opened')
      return data
    },

    // ent#553 — the lifecycle writes. Roster-scoped and owner-gated server
    // side; the card's `can_manage_canvases` only decides whether the control
    // is rendered, so these never need to guess at permission themselves.
    async deleteAgentCanvas(agentName, canvasId) {
      await portalHttp.delete(
        `/api/enterprise/client-portal/agents/${agentName}/canvas/${encodeURIComponent(canvasId)}`,
        { headers: this.authHeader }
      )
      return true
    },

    async bulkDeleteAgentCanvases(agentName, canvasIds) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/canvas/bulk-delete`,
        { canvas_ids: canvasIds },
        { headers: this.authHeader }
      )
      return data
    },

    async pinAgentCanvas(agentName, canvasId, pinned) {
      await portalHttp.put(
        `/api/enterprise/client-portal/agents/${agentName}/canvas/${encodeURIComponent(canvasId)}/pin`,
        { pinned },
        { headers: this.authHeader }
      )
      return true
    },

    async fetchDocuments(agentName) {
      const { data } = await joinedGet(
        `/api/enterprise/client-portal/agents/${agentName}/documents`,
        { headers: this.authHeader }
      )
      return data.documents || []
    },

    // The client's persisted conversation with an agent (oldest-first) — so the
    // chat survives a refresh / re-sign-in. With `sessionId` loads that thread;
    // without, the most-recent. Returns `{ session_id, messages }` so the caller
    // can adopt the resolved thread when it didn't specify one.
    // #2694: two reads by intent. No `limit` → the thread WINDOW (the newest
    // 100 typed turns plus the spoken rows of the calls among them; `truncated`
    // when the row ceiling cut the old end). `limit` (≤ 50) → the newest N rows
    // whatever their source — the reply poll's narrow read, which runs every
    // few hundred milliseconds and only needs the newest reply.
    // trinity-enterprise#594: `before` (a previous read's `nextBefore`) reads
    // the next OLDER window; never combined with `limit` (the server refuses).
    async fetchHistory(agentName, sessionId = null, { limit = null, before = null } = {}) {
      const params = {}
      if (sessionId) params.session_id = sessionId
      if (limit) params.limit = limit
      if (before) params.before = before
      const { data } = await joinedGet(
        `/api/enterprise/client-portal/agents/${agentName}/history`,
        { headers: this.authHeader, params }
      )
      return {
        sessionId: data.session_id || null,
        messages: data.messages || [],
        truncated: data.truncated === true,
        // trinity-enterprise#594: older rows exist, and the cursor that reads
        // them. No cursor (an older backend) → nothing a client can page to.
        hasEarlier: data.has_earlier === true && !!data.next_before,
        nextBefore: data.next_before || null,
        // ent#286: non-null when a turn is running on this thread right now —
        // what a client that reloaded mid-turn resubscribes to.
        inFlightExecutionId: data.in_flight_execution_id || null,
        // #2214: how long that turn may honestly be waited for — the server
        // marker's remaining TTL in seconds. Null/absent (old backend, TTL
        // unreadable) → the component falls back via resolveWaitBudgetMs.
        inFlightWaitBudgetSeconds: data.in_flight_wait_budget_seconds ?? null,
        // #2320: why the last turn ended, when it ended badly. Absent on an
        // older backend and on a thread whose last turn answered — both mean
        // "no verdict", and the caller degrades to its pre-#2320 handling.
        lastTurnOutcome: data.last_turn_outcome || null,
      }
    },

    // Files the client has sent to an agent (their inbox) — lets them review
    // what they uploaded.
    async fetchUploads(agentName) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/uploads`,
        { headers: this.authHeader }
      )
      return data.uploads || []
    },

    // Send a file TO a rostered agent (lands in its inbox). Multipart; let the
    // browser set the boundary — only add the portal auth header.
    //
    // #2582: this is the ONE funnel every upload surface goes through — the
    // conversation composer, a room's fan-out, and the rail's Files tab — so it
    // is where the rail learns a file arrived. Notifying here rather than from
    // each surface is what lets "Files you sent" update before any agent reply
    // WITHOUT touching PortalConversation.vue or PortalRoom.vue.
    async uploadDocument(agentName, file) {
      const form = new FormData()
      form.append('file', file)
      const person = this.personEpoch
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/agents/${agentName}/documents`,
        form,
        { headers: this.authHeader }
      )
      this.noteUploadPending(agentName)
      // Sent by somebody who has left since: it waits for nobody.
      if (this.personEpoch === person) this.noteUploadForCarry(agentName, file)
      return data
    },

    /**
     * Remember a successful upload so an escalation can carry it (#2794).
     *
     * Only ever called from `uploadDocument`, i.e. after the server took the
     * file — a refused upload is not carryable and must not be logged.
     */
    noteUploadForCarry(agentName, file) {
      if (!agentName || !file) return
      const now = Date.now()
      const entry = {
        agent: agentName,
        name: file.name,
        size: Number(file.size) || 0,
        // `markRaw` for the reason `usePortalFileDrop` gives: a proxied `File`
        // fails deep inside `FormData.append`, where the cause is invisible.
        file: markRaw(file),
        at: now,
      }
      const next = this.uploadCarryLog.concat(entry)
      this.uploadCarryLog = pruneCarryLog(next, now)
    },

    /**
     * Everything logged for this agent up to now has been accounted for — it
     * went out with a message, or the conversation was just opened. The
     * composer's chips clear at exactly these moments; this is the same act for
     * the surfaces that have no chips.
     */
    markUploadsCarried(agentName) {
      if (!agentName) return
      this.uploadsCarriedAt = { ...this.uploadsCarriedAt, [agentName]: Date.now() }
    },

    /** Files sent to `agentName` that have not gone out with a message yet. */
    carryableUploadsFor(agentName) {
      if (!agentName) return []
      const since = this.uploadsCarriedAt[agentName] || 0
      const fresh = pruneCarryLog(this.uploadCarryLog, Date.now())
      return fresh.filter((e) => e.agent === agentName && e.at > since)
    },

    /** Mark one agent's inbox listing stale. Drained by the rail owner (#2582). */
    noteUploadPending(agentName) {
      if (!agentName) return
      // A new object, not a mutation: the rail owner watches this by identity,
      // and re-setting an already-present key must still re-fire (two uploads
      // to the same agent in one gesture are two events, not one).
      this.pendingUploadNotes = { ...this.pendingUploadNotes, [agentName]: (this.pendingUploadNotes[agentName] || 0) + 1 }
    },

    /** Clear the agents the rail owner has now read. */
    clearUploadPending(agentNames) {
      const drop = new Set(agentNames || [])
      if (!drop.size) return
      const next = {}
      for (const [name, seq] of Object.entries(this.pendingUploadNotes)) {
        if (!drop.has(name)) next[name] = seq
      }
      this.pendingUploadNotes = next
    },

    // #2582 — one of the client's OWN uploads, as bytes. A client upload has no
    // DB row and therefore no signed URL, so this is the only way to read one
    // back; the response is `attachment` and `no-store` server-side.
    async fetchUploadBlob(agentName, filename) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${agentName}/uploads/${encodeURIComponent(filename)}`,
        { headers: this.authHeader, responseType: 'blob' }
      )
      return data
    },

    async deleteUpload(agentName, filename) {
      await portalHttp.delete(
        `/api/enterprise/client-portal/agents/${agentName}/uploads/${encodeURIComponent(filename)}`,
        { headers: this.authHeader }
      )
    },

    /**
     * A composer chip was removed after its file reached `agentName` (#3738).
     *
     * The carry log is forgotten FIRST and synchronously, so an @mention
     * escalation cannot re-carry the removed file even when the DELETE below
     * fails — that log is matched by `File` identity, the same object the chip
     * held. Rejects on a failed DELETE so the caller can log it; the composer
     * shows nothing either way.
     */
    async discardComposerUpload(agentName, filename, file) {
      this.uploadCarryLog = this.uploadCarryLog.filter((e) => !(e.agent === agentName && e.file === file))
      await this.deleteUpload(agentName, filename)
      this.noteUploadPending(agentName)
    },

    // `scope`: 'me' hides it from this viewer's list only; 'everyone' revokes
    // the share and needs the agent's owner in a platform session.
    async deleteDocument(agentName, fileId, scope = 'me') {
      await portalHttp.delete(
        `/api/enterprise/client-portal/agents/${agentName}/documents/${encodeURIComponent(fileId)}`,
        { headers: this.authHeader, params: { scope } }
      )
    },

    // #138 / #2198: unified history across ALL rostered agents for the sidebar.
    //
    // ONE viewer-scoped call (`GET /client-portal/sessions`), not one per
    // rostered agent. The fan-out this replaces was N+1 in HTTP and 2N-3N in DB
    // queries — `list_sessions` re-resolves the roster per agent before reading
    // the session table — and it ran on all SIX `refreshThreads()` call sites,
    // including every thread open and every completed turn.
    //
    // Sorted most-recently-active first; each thread carries its agent so the
    // sidebar can show the colour dot and route to the right conversation.
    // `agent_name` now comes from the DB row rather than being stamped on
    // client-side from `this.agents`.
    async fetchAllSessions() {
      const agents = this.agents || []
      let lists = []
      if (agents.length) {
        try {
          lists = [await this.fetchSessionsBatch()]
          this.sessionsFailed = false
        } catch (err) {
          // TRANSITIONAL (#2198) — delete one release after the batch ships.
          //
          // Deploy skew: a cached or partially-rolled-out bundle can reach a
          // backend that does not have `/client-portal/sessions` yet. That 404s,
          // and the sidebar — the most client-visible surface in the product —
          // would simply empty. Fall back to the per-agent fan-out this replaced.
          //
          // 404 ONLY, deliberately. A 5xx or a network error already degrades
          // correctly above (keep the last good list), and fanning out there
          // would turn one failed request into N.
          if (err?.response?.status === 404) {
            try {
              lists = [await this._fetchSessionsFanout()]
              this.sessionsFailed = false
              return this._mergeThreadList(lists, await this._fetchRoomsSafe())
            } catch { /* fall through to the last-good-list path below */ }
          }
          // NEVER blank an already-populated sidebar. Return what we last had
          // and flag the failure so the UI can say so honestly.
          this.sessionsFailed = true
          console.warn('[portal] session list refresh failed:', err?.message || err)
          return this.lastSessions
        }
      }
      // ent#361: multi-agent chats are rooms, and they belong in the same list —
      // to the user these are all just conversations. Room fetch failure
      // degrades to threads-only rather than emptying the sidebar (an
      // unentitled or OSS build has no rooms at all, and that is not an error).
      const rooms = await this._fetchRoomsSafe()
      return this._mergeThreadList(lists, rooms)
    },

    // TRANSITIONAL (#2198) — the pre-batch per-agent fan-out, kept only for the
    // deploy-skew window above. Delete with its caller.
    async _fetchSessionsFanout() {
      const agents = this.agents || []
      const lists = await Promise.all(agents.map(async (a) => {
        try {
          const sessions = await this.fetchSessions(a.name)
          return sessions.map((s) => ({ ...s, agent_name: a.name }))
        } catch { return [] }   // one down agent never blanks the whole list
      }))
      return lists.flat()
    },

    async _fetchRoomsSafe() {
      try { return await this.fetchRooms() } catch { return [] }
    },

    // Merge threads + rooms into the single recency-sorted list the sidebar
    // renders, and remember it (see `lastSessions`).
    /**
     * Fill in recency for agents this session has not ranked yet (ent#491).
     *
     * Only fills MISSING keys: a later thread refresh must never walk back a
     * `noteAgentInteraction` bump, which is what would let an incoming reply
     * re-sort the list.
     */
    seedAgentRecency(threads) {
      const derived = collaborationRecency(threads)
      const next = { ...this.agentRecency }
      let changed = false
      for (const [name, ms] of derived) {
        if (next[name] === undefined) { next[name] = ms; changed = true }
      }
      if (changed) this.agentRecency = next
    },

    /**
     * The user just sent to these agents — move them to the top now, without
     * waiting for a roster or thread refresh (ent#491). A room send passes every
     * participating agent, the `unreadByAgent` fan-out rule.
     */
    noteAgentInteraction(names) {
      const list = (Array.isArray(names) ? names : [names]).filter(Boolean)
      if (!list.length) return
      const now = Date.now()
      const next = { ...this.agentRecency }
      for (const n of list) next[n] = now
      this.agentRecency = next
    },

    _mergeThreadList(lists, rooms) {
      const merged = lists.flat().concat((rooms || []).map(normalizeRoomRow))
      merged.sort((x, y) => {
        const tx = x.last_message_at || x.created_at || ''
        const ty = y.last_message_at || y.created_at || ''
        return ty.localeCompare(tx)
      })
      this.lastSessions = merged
      return merged
    },

    // The batch read behind `fetchAllSessions`, scoped client-side to the
    // DISPLAYED roster.
    //
    // The backend scopes by the caller's roster — that is the access boundary
    // and it is not negotiable here. This second, narrower filter is a
    // rendering rule: `this.agents` is what the sidebar actually shows, and a
    // thread whose agent is not in it would route nowhere (a dead end,
    // design-system-contract principle 16). Today the two sets are identical,
    // so this is a no-op that preserves current rendering exactly — and it
    // keeps the sidebar correct whatever #2196 decides about hiding
    // container-less agents from the displayed roster.
    async fetchSessionsBatch() {
      const { data } = await joinedGet(
        '/api/enterprise/client-portal/sessions',
        { headers: this.authHeader }
      )
      const shown = new Set((this.agents || []).map((a) => a.name))
      const rows = data.sessions || []
      const kept = rows.filter((s) => shown.has(s.agent_name))
      if (import.meta.env.DEV && kept.length !== rows.length) {
        // Not a normal condition: it means the displayed roster and the
        // backend's roster have diverged. Worth knowing about.
        console.warn(
          `[portal] ${rows.length - kept.length} thread(s) dropped — their agent is not on the displayed roster`
        )
      }
      return kept
    },

    // ent#364 — the ONE read all three surfaces use.
    //
    // Runs on `portalHttp` like every other workspace call: #2261 moved the
    // store onto a dedicated instance so a workspace request can never inherit
    // the platform JWT from `axios.defaults`.
    //
    // Absence degrades to silence. Asks are OSS core since ent#428, so a CURRENT
    // backend always serves this; against an OLDER one — which either predates
    // the surface or still gates it behind the entitlement it used to carry — the
    // 404/403 is not an error worth showing a client. `asksAvailable` stays
    // false and every surface renders nothing.
    //
    // A FAILURE is not absence (trinity-enterprise#610, PR A0). Anything else —
    // 5xx, 503 `asks_unavailable`, network — sets `asksFailed`, keeps the last
    // good list and leaves `asksAvailable` alone: clearing either would blank
    // every PortalAsks surface and zero the badge, i.e. "nothing needs you"
    // during an outage (#2915; the contract's "never overwrite the data with a
    // synthetic empty payload in a catch", ent#253).
    //
    // A 401 is neither: the SESSION ended. It goes through `endSession` exactly
    // as the roster fetch's 401 does (ent#375), which clears the list via
    // `signOut()`. Folding it into `asksFailed` kept the previous client's list
    // on screen: the 20s poll runs this and `refreshThreads`, never the roster,
    // and `portalHttp`'s 401 interceptor acts only for a platform session — so
    // for a portal-token client nothing else would ever end it.
    //
    // A read that resolves after the session it was issued under has ended
    // (sign-out, expiry, another client signing in) is dropped: writing it
    // would put that session's asks back into the store the sign-out cleared.
    async fetchAsks(agentName = null) {
      if (!this.isClientSignedIn) return []
      const issuedUnder = this.portalToken
      const stale = () => this.portalToken !== issuedUnder || !this.isClientSignedIn
      try {
        // trinity-enterprise#611: the asks that ended in the last 7 days ride the
        // same list, so a person sees how an ask ended instead of watching it
        // vanish; `openAsks` (the badges and the asks-waiting line) stays pending-only.
        const { data } = await joinedGet('/api/enterprise/client-portal/asks', {
          headers: this.authHeader,
          params: agentName ? { agent_name: agentName, include_ended: true } : { include_ended: true },
        })
        if (stale()) return []
        // trinity-enterprise#748: an ask inside its Undo window stays dismissed
        // on screen; the poll's "pending" is only the server not knowing yet.
        // One the server already ended some other way (answered, expired)
        // has nothing left to dismiss or undo: its window closes here.
        this.asks = (Array.isArray(data) ? data : []).map((a) => {
          const d = this.askDismissals[a.id]
          if (!d) return a
          if (a.status === 'pending') return dismissedLocally(a)
          if (!d.committing) this.dropAskDismissal(a.id)
          return a
        })
        this.asksAvailable = true
        this.asksAbsent = false
        this.asksLoaded = true
        this.asksFailed = false
        this.asksLoadedAt = Date.now()
        return this.asks
      } catch (err) {
        if (stale()) return []
        if (err.response?.status === 401 && this.portalToken) {
          this.endSession({
            expired: true,
            resumePath: typeof window !== 'undefined' ? window.location.pathname : null,
          })
          return []
        }
        if ([403, 404].includes(err.response?.status)) {
          this.asksAvailable = false
          this.asksAbsent = true
          this.asksLoaded = false
          this.asksFailed = false
          this.asks = []
          return []
        }
        console.warn('[workspace] asks unavailable:', err?.message || err)
        this.asksFailed = true
        return this.asks
      }
    },

    // ---- trinity-enterprise#631: person tags -------------------------------------

    // The tags addressed to this person (Unread + All). Absence (404/403 — an
    // older backend) leaves an empty, loaded list; a failure keeps the last
    // good list and says so (never a synthetic empty, ent#253).
    async fetchMentions() {
      if (!this.isClientSignedIn) return []
      const issuedUnder = this.portalToken
      const stale = () => this.portalToken !== issuedUnder || !this.isClientSignedIn
      try {
        const { data } = await joinedGet('/api/enterprise/client-portal/mentions', {
          headers: this.authHeader,
        })
        if (stale()) return []
        this.mentions = Array.isArray(data) ? data : []
        this.mentionsLoaded = true
        this.mentionsFailed = false
        return this.mentions
      } catch (err) {
        if (stale()) return []
        if ([403, 404].includes(err.response?.status)) {
          this.mentions = []
          this.mentionsLoaded = true
          this.mentionsFailed = false
          return []
        }
        console.warn('[workspace] mentions unavailable:', err?.message || err)
        this.mentionsFailed = true
        return this.mentions
      }
    },

    // One tag, opened. RETHROWS: the pane must tell "can't see" (an answer)
    // from "couldn't load" (a failure).
    async openMention(id) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/mentions/${encodeURIComponent(id)}`,
        { headers: this.authHeader },
      )
      return data
    },

    // Mark a tag read; the row is REPLACED by the server's projection. Resolves
    // true / false, never rejects (the Inbox's `markRead` contract).
    async markMentionRead(id) {
      try {
        const { data } = await portalHttp.post(
          `/api/enterprise/client-portal/mentions/${encodeURIComponent(id)}/read`, {},
          { headers: this.authHeader },
        )
        if (data && data.id === id) this.mentions = this.mentions.map((m) => (m.id === id ? data : m))
        return true
      } catch (err) {
        console.warn('[workspace] could not mark a mention read:', err?.message || err)
        return false
      }
    },

    // The people picker: who can be tagged in a room / a 1:1 chat with an
    // agent, matching `q`. RETHROWS — a refusal (403: this principal may not
    // tag) is how the composer learns to offer agents only.
    async fetchRoomPeople(roomId, q) {
      const { data } = await portalHttp.get(`/api/rooms/${encodeURIComponent(roomId)}/people`, {
        headers: this.authHeader, params: { q },
      })
      return Array.isArray(data) ? data : []
    },
    async fetchChatPeople(agentName, q) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/agents/${encodeURIComponent(agentName)}/people`,
        { headers: this.authHeader, params: { q } },
      )
      return Array.isArray(data) ? data : []
    },

    // trinity-enterprise#610 (the 09-30 ruling, amended): ONE chat's chat-turn
    // asks, pending and ended with no ended window — an ended one stays in that
    // chat's history for the queue's retention, past the 7 days `asks` carries.
    // Returns the rows and writes nothing: `asks` stays the one list the counts
    // read. Rethrows; the chat keeps what `asks` gives it when this fails.
    async fetchChatTurnAsks(chatId) {
      if (!this.isClientSignedIn || !chatId) return []
      const { data } = await joinedGet('/api/enterprise/client-portal/asks', {
        headers: this.authHeader,
        params: { chat_id: chatId },
      })
      return Array.isArray(data) ? data : []
    },

    // ent#525: the chat's work — what its participants are doing now and did
    // recently — one request for every participant. Platform door only: the
    // route 404s a portal token, and the rail never feeds the store for one.
    // Throws (the store reads the failure as "couldn't load", never as empty).
    async fetchWork(agentNames, chatId = null) {
      const params = { agents: (agentNames || []).filter(Boolean).join(',') }
      if (chatId) params.chat_id = chatId
      const { data } = await joinedGet('/api/enterprise/client-portal/work', {
        headers: this.authHeader,
        params,
      })
      return data
    },

    // trinity-enterprise#620: the live activity lines alone — what each
    // running execution of these agents is doing right now, from the agents'
    // heartbeats. Polled every few seconds by the Work store ONLY while a
    // card is live; the full `fetchWork` stays at its 12 s cadence.
    async fetchWorkActivity(agentNames) {
      const { data } = await portalHttp.get('/api/enterprise/client-portal/work/activity', {
        headers: this.authHeader,
        params: { agents: (agentNames || []).filter(Boolean).join(',') },
      })
      return data
    },

    // trinity-enterprise#610 PR A2 §3g L7 (E1): one ask's context — its origin,
    // the run that raised it, the viewer's recent answers. It RETHROWS: the
    // pane must tell "this ask has no context" from "the read failed".
    async fetchAskContext(askId) {
      const { data } = await portalHttp.get(
        `/api/enterprise/client-portal/asks/${encodeURIComponent(askId)}/context`,
        { headers: this.authHeader },
      )
      return data
    },

    // Answer one ask. On success the row is REPLACED by the server's projection
    // of it — now `answered`, by you (trinity-enterprise#611: an ended ask stays
    // listed) — never patched locally: the server's answer is authoritative, and
    // a client that kept a stale "pending" copy would offer to answer it twice.
    async answerAsk(askId, { response = null, responseText = null, acknowledgeDivergence = false } = {}) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/asks/${askId}/answer`,
        // #2915: the key rides only when the person acknowledged — the body
        // stays byte-identical to the #2375 shape for every other answer.
        { response, response_text: responseText, ...(acknowledgeDivergence ? { acknowledge_divergence: true } : {}) },
        { headers: this.authHeader },
      )
      track('inbox_item_answered')
      return this.mergeAnsweredAsk(askId, data)
    },

    // trinity-enterprise#1066 — the secret field's one call. The value travels
    // in the BODY of one POST (never a URL, never stored here, never logged);
    // what comes back is the ask, ended `provided` by name, merged like any
    // other answer.
    async provideCredential(askId, value) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/asks/${askId}/credential`,
        { value },
        { headers: this.authHeader },
      )
      return this.mergeAnsweredAsk(askId, data)
    },

    // The answered row replaces the waiting one (shared by `answerAsk` and
    // `provideCredential`).
    mergeAnsweredAsk(askId, data) {
      this.asks = data && data.id === askId
        ? this.asks.map((a) => (a.id === askId ? data : a))
        : this.asks.filter((a) => a.id !== askId)
      // trinity-enterprise#747: the agent was woken with this answer, and its
      // result will land as a message in the ask's DISCUSSION chat, and only
      // there (the backend's `_workspace_destination`, #3181 review F1 — an
      // undiscussed ask's run stays owner-only). The open chat watches for it
      // (no history poll exists otherwise, ent#457).
      if (data && data.resume_requested === true) {
        const chatId = data.discussion_chat_id || null
        this.askResultWatch = chatId
          ? { askId, agentName: data.agent_name, chatId, since: Date.now() }
          : null
      }
      return data
    },

    // trinity-enterprise#748 — Dismiss, in one click, with an Undo window.
    //
    // The ask is shown as dismissed at once (every surface reads `asks`, so it
    // leaves the Inbox, the chat and the counts together), and the server is
    // told only when `delayMs` lapses. Undo inside the window restores the row
    // and sends nothing — so nothing reaches the agent. Closing the tab inside
    // the window drops the dismissal: the ask stays waiting, the safe direction.
    dismissAsk(askId, { delayMs = ASK_DISMISS_UNDO_MS } = {}) {
      const row = this.asks.find((a) => a.id === askId)
      if (!row || row.status !== 'pending' || this.askDismissals[askId]) return false
      this.askDismissals = { ...this.askDismissals, [askId]: { before: row, committing: false } }
      const { [askId]: _cleared, ...errors } = this.askDismissErrors
      this.askDismissErrors = errors
      this.asks = this.asks.map((a) => (a.id === askId ? dismissedLocally(a) : a))
      askDismissTimers.set(askId, setTimeout(() => { this.commitDismissAsk(askId) }, delayMs))
      return true
    },

    // Undo a dismissal still in its window. False once it went out: the
    // server may already have told the agent.
    undoDismissAsk(askId) {
      const d = this.askDismissals[askId]
      if (!d || d.committing) return false
      this.dropAskDismissal(askId)
      this.asks = this.asks.map((a) => (a.id === askId ? d.before : a))
      return true
    },

    dropAskDismissal(askId) {
      clearTimeout(askDismissTimers.get(askId))
      askDismissTimers.delete(askId)
      const { [askId]: _gone, ...rest } = this.askDismissals
      this.askDismissals = rest
    },

    // The window lapsed: tell the server. The row is replaced by the server's
    // projection — `dismissed`, or how the ask really ended when an answer or
    // the deadline got there first (the server's no-op). A refusal puts the
    // ask back as it was and says why, beside it.
    async commitDismissAsk(askId) {
      const d = this.askDismissals[askId]
      clearTimeout(askDismissTimers.get(askId))
      askDismissTimers.delete(askId)
      if (!d || d.committing) return null
      // On the wire from here: Undo is withdrawn before the request, never after.
      // A token, not the entry object: state reads come back as reactive
      // proxies, so object identity never matches.
      const token = ++askDismissSeq
      this.askDismissals = { ...this.askDismissals, [askId]: { before: d.before, committing: token } }
      const mine = () => this.askDismissals[askId]?.committing === token
      try {
        const { data } = await portalHttp.post(
          `/api/enterprise/client-portal/asks/${encodeURIComponent(askId)}/dismiss`,
          {},
          { headers: this.authHeader },
        )
        if (!mine()) return data
        this.dropAskDismissal(askId)
        if (data && data.id === askId) this.asks = this.asks.map((a) => (a.id === askId ? data : a))
        return data
      } catch (err) {
        if (!mine()) return null
        this.dropAskDismissal(askId)
        this.asks = this.asks.map((a) => (a.id === askId ? d.before : a))
        this.askDismissErrors = {
          ...this.askDismissErrors,
          [askId]: err.response?.data?.detail?.message || 'Could not dismiss this ask. Try again.',
        }
        return null
      }
    },

    // trinity-enterprise#747 — open (or continue) the chat in which this ask is
    // talked through with its agent. The ask row is refreshed from the reply,
    // so every surface learns its `discussion_chat_id` at once. Rethrows: the
    // control that asked says why it could not open.
    async discussAsk(askId) {
      const { data } = await portalHttp.post(
        `/api/enterprise/client-portal/asks/${encodeURIComponent(askId)}/discuss`,
        {},
        { headers: this.authHeader },
      )
      const ask = data?.ask
      if (ask && ask.id === askId) this.asks = this.asks.map((a) => (a.id === askId ? ask : a))
      return data
    },

    async fetchRoster({ quiet = false } = {}) {
      if (!quiet) {
        this.loading = true
        this.error = null
      }
      // #2163: re-enter loading ONLY when there is no data on screen. A retry
      // after a failed first load must show the stage's scanline rather than
      // the "No agents shared with you yet" copy it flashed before (p15:
      // loading is not empty); a refetch WITH a roster rendered keeps its
      // verdict, so the standard motion stays invisible on a background
      // refresh (p13). `loading` above is in-flight and is never the key.
      if (!this.agents.length && !quiet) this.rosterLoaded = false
      // Reset with `error`, not just alongside it: a 404 followed by a
      // successful retry would otherwise keep rendering "not available on this
      // instance" over a roster that loaded fine — and the retry button added
      // for that state makes the stale case one click away.
      if (!quiet) this.unavailable = false
      try {
        const { data } = await joinedGet('/api/enterprise/client-portal/my-agents', {
          headers: this.authHeader,
        })
        this.clientEmail = data.client_email || null
        this.accountHasNoEmail = false
        // #2163: the roster no longer CARRIES the briefing — every card
        // arrives `briefing_state: "pending"` and the description + hint
        // cards (#138 / ent#380) are hydrated by `GET /briefings` below. That
        // fan-out is what made the first paint wait for the slowest agent in
        // the fleet, for every user, on every sign-in.
        //
        // `mergeRosterBriefings` is what keeps a REFETCH invisible: a card
        // that is already hydrated keeps its fields instead of dropping back
        // to `pending` and re-entering the loading phase (p13).
        this.agents = mergeRosterBriefings(this.agents, data.agents || [])
        // #2128 — a SUCCESSFUL roster is the only thing that may RAISE this
        // flag, and strict `=== true` is what makes an older backend that omits
        // the field (or a proxy that returns the string "false", or an HTML
        // error body) read as absent rather than truthy.
        //
        // Deliberately NOT pre-reset at the top of this action, unlike the
        // sibling `unavailable` above. That one resets to the OPTIMISTIC value
        // so a stale 404 cannot paint over a roster that loaded fine; copying
        // its shape here would invert its meaning — pessimistic mid-flight, so
        // every background refetch would unmount a live room and flash a
        // refusal at an entitled client before taking it back.
        this.multiAgentChatAvailable = data.multi_agent_chat_available === true
        // ent#1201: same strictness, same reason.
        this.agentSetupPending = data.agent_setup_pending === true
        // trinity-enterprise#1226: same strictness, same reason.
        this.agentSetupStalled = data.agent_setup_stalled === true
        // ent#661: same strictness, same reason.
        this.projectsAvailable = data.projects_available === true
        // ent#534: same strictness — an older backend without the field reads
        // as "not available", never as truthy.
        this.realtimeVoice = {
          available: data.realtime_voice?.available === true,
          reason: typeof data.realtime_voice?.reason === 'string' ? data.realtime_voice.reason : null,
        }
        this.directVoice = {
          available: data.direct_voice?.available === true,
          reason: typeof data.direct_voice?.reason === 'string' ? data.direct_voice.reason : null,
          provider: typeof data.direct_voice?.provider === 'string' ? data.direct_voice.provider : null,
        }
        // ent#403: same strictness, same fail-closed direction — an older
        // backend without the field, or a shape that is not an array, reads as
        // "no options", which renders no control rather than a dead one.
        this.modelOptions = Array.isArray(data.model_options)
          ? data.model_options.filter((o) => o && o.id && o.tier)
          : []
        this.rosterLoaded = true
        this.termsRefusal = null
        // #2163: fired HERE and not from `Portal.vue::bootstrap()`, because
        // both "Try again" buttons call this action directly — a
        // failed-then-retried first load would otherwise leave every
        // non-active card pending for the whole session (design contract
        // principle 21: loading behaviour lives in the store). Not awaited:
        // the roster must not wait for it, which is the entire point.
        if (briefingHydrationPlan(this.agents).batch) void this.hydrateBriefings()
        // #4502: the read succeeded. Every failure path below resolves without
        // this, so a caller about to make a claim from the roster (the ask
        // card's "<agent> is picking this up.") can tell a roster it just read
        // from the one a failed quiet refresh left in place.
        return true
      } catch (err) {
        // ent#1201: a quiet refresh that fails changes nothing on screen — the
        // next tick reads again. A session that ended is still handled below.
        if (quiet && err.response?.status !== 401) return
        // Two DIFFERENT failures, kept distinct — neither may swallow the other.
        //
        // 401 (ent#375): the session ended. Say so and remember the page, so
        // re-authenticating returns the user to their thread. A bare signOut()
        // drops them at an empty sign-in form with no explanation, which is
        // indistinguishable from "you were never signed in".
        if (err.response?.status === 401 && this.portalToken) {
          this.endSession({
            expired: true,
            resumePath: typeof window !== 'undefined' ? window.location.pathname : null,
          })
        }
        // 404 (ent#357): NOT "you have no agents" — the module is absent (OSS
        // build) or unentitled. The empty roster used to swallow both, so an
        // operator whose entitlement had lapsed saw "No agents shared with you
        // yet" with no way to tell that from an actually-empty share list.
        this.unavailable = err.response?.status === 404
        // trinity-enterprise#1082: the terms gate's `detail` is an object; the
        // stage renders `error` as text, so keep its message, never the object.
        this.termsRefusal = isTermsRefusal(err) ? err.response.data.detail.code : null
        this.accountHasNoEmail = refusalCode(err) === 'account_has_no_email'
        this.error = this.unavailable
          ? 'The workspace is not available on this instance.'
          : this.termsRefusal
            ? (err.response.data.detail.message || 'Accept the current terms to continue.')
            : (err.response?.data?.detail || 'Failed to load your agents.')
        this.agents = []
        // #2128: the attempt reached a verdict — the room route may stop
        // showing its neutral placeholder and render the honest failure copy.
        // `multiAgentChatAvailable` is deliberately left ALONE: a failed
        // request is not evidence the capability went away.
        //
        // Assigned here rather than in `finally`, which runs AFTER this whole
        // block — and CONDITIONALLY, because the 401 branch above already
        // signed the session out. A bare `= true` in either place re-sets the
        // flag the sign-out just cleared, and the field stops meaning "a
        // verdict was reached for this session" and starts meaning "some
        // attempt finished at some point".
        this.rosterLoaded = this.isClientSignedIn
      } finally {
        if (!quiet) this.loading = false
      }
    },

    // ent#1201: re-read the roster without re-entering the loading phase (no
    // skeleton, no reset `error`/`unavailable`, and a failed read is silent) —
    // the set-up landing's poll, and the re-read when a member's progress flips.
    // Resolves `true` only when the roster was actually read (#4502).
    refreshRoster() {
      return this.fetchRoster({ quiet: true })
    },

    /**
     * Hydrate briefings (#2163). `names === null` briefs the whole roster (the
     * background batch that fills the picker and the composer's `/` typeahead);
     * a list briefs exactly those agents.
     *
     * Never throws and never leaves a card pending: a failure (network, 429, a
     * backend with no such route) marks the requested names `unavailable`,
     * which the zone renders as an honest "couldn't load" line rather than an
     * agent that looks like it has nothing to offer.
     */
    async hydrateBriefings(names = null) {
      // An EMPTY list is "brief nobody", never "brief everybody". Only an
      // omitted/null argument is the whole-roster batch. The two are opposite
      // answers to one call and the server separates them the same way
      // (`agents=` intersects the roster to nothing; no `agents=` fans out to
      // all of it), so letting `[]` fall through to the batch would make a
      // future caller that filtered its list down to nothing silently fan out
      // across the whole fleet — on the one path in this store that costs a
      // bounded agent request per rostered agent.
      if (Array.isArray(names) && names.length === 0) return
      const requested = Array.isArray(names) && names.length ? names : null
      // One batch at a time. Two "Try again" clicks in a row would otherwise
      // fire two whole-roster hydrations, each costing one bounded agent call
      // per rostered agent — and the unfiltered form's limiter budget is
      // deliberately small (10/min). A SINGLE is never coalesced into it: the
      // active agent's hints must not inherit the batch's floor.
      if (!requested) {
        if (briefingsBatchInFlight) return
        briefingsBatchInFlight = true
      }
      const url = '/api/enterprise/client-portal/briefings'
      try {
        const { data } = await portalHttp.get(url, {
          headers: this.authHeader,
          params: requested ? { agents: requested.join(',') } : undefined,
        })
        this.agents = applyBriefings(this.agents, data && data.briefings, requested)
      } catch {
        // Deliberately swallowed: a hydration failure is a degraded briefing,
        // never a failed Workspace. `store.error` belongs to the roster.
        this.agents = applyBriefings(this.agents, null, requested, { failed: true })
      } finally {
        if (requested) requested.forEach((n) => briefingsInFlight.delete(n))
        else briefingsBatchInFlight = false
        // #2703: an invalidation that arrived mid-flight re-runs ONCE, so the
        // listing the user sees is never the one fetched before the change.
        const redo = (requested || this.agents.map((a) => a && a.name)).filter((n) => briefingsDirty.has(n))
        redo.forEach((n) => briefingsDirty.delete(n))
        if (redo.length) void this.revalidateBriefing(redo)
      }
    },

    /**
     * Re-hydrate one agent's (or a few agents') briefing after its skill set
     * changed (#2703) — stale-while-revalidate: the card keeps its hint cards
     * and `/` entries until the new answer lands; `briefing_state` is NEVER
     * flipped back to `pending`, because that re-enters the loading skeleton
     * on a zone that has data (the p13 rule `mergeRosterBriefings` guards).
     *
     * Deliberately outside `shouldRequestBriefing`, whose job is the one-retry
     * rule for a card that never hydrated; this is a card that did.
     *
     * `maxAge` (ms) bounds the call for the surfaces with no `/ws` — an
     * external client's Workspace re-validates the active agent when the `/`
     * popup opens, at most once per minute per agent.
     */
    async revalidateBriefing(names, { maxAge = 0 } = {}) {
      const list = (Array.isArray(names) ? names : [names]).filter(Boolean)
      const wanted = []
      for (const name of list) {
        const card = this.agents.find((a) => a && a.name === name)
        if (!card) continue                               // not on this roster — nothing to show
        if (maxAge > 0 && typeof card.briefing_hydrated_at === 'number'
            && Date.now() - card.briefing_hydrated_at < maxAge) continue
        if (briefingsInFlight.has(name)) { briefingsDirty.add(name); continue }
        wanted.push(name)
      }
      if (!wanted.length) return
      wanted.forEach((n) => briefingsInFlight.add(n))
      await this.hydrateBriefings(wanted)
    },

    /**
     * Hydrate ONE agent's briefing — the active chat's, so its hints arrive at
     * its own speed instead of the background batch's slowest member.
     *
     * A single is NEVER coalesced into an in-flight batch: that would hand the
     * active agent exactly the floor this issue removed. The duplicate bounded
     * call for that one agent is the accepted cost.
     */
    async ensureBriefing(name) {
      if (!name || briefingsInFlight.has(name)) return
      const card = this.agents.find((a) => a && a.name === name)
      if (!card) return
      const attempts = briefingAttempts.get(name) || 0
      if (!shouldRequestBriefing(card, attempts)) return
      briefingsInFlight.add(name)
      briefingAttempts.set(name, attempts + 1)
      await this.hydrateBriefings([name])
    },
  },
})
