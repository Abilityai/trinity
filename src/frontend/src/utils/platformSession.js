/**
 * The platform session, in one place (#2791).
 *
 * One browser used to hold the platform JWT in two places that could disagree —
 * the in-memory `axios.defaults.headers.common['Authorization']` copy written by
 * `auth.js::setupAxiosAuth`, and `localStorage['token']` re-read per request by
 * `api.js` — with no cross-tab sync and three separate 401 handlers. The visible
 * cost was a stale Workspace tab logging a freshly re-established session out:
 * its poll went out on the OLD token, 401'd, and the handler called
 * `authStore.logout()`, which removed the NEW session's token from localStorage.
 * The handler never asked whether the token that failed was still the current one.
 *
 * This module owns three things, and nothing else in the app may re-derive them:
 *
 *   1. **where the credential lives** — `readStoredToken()` / `clearStoredSession()`;
 *   2. **what a 401 means** — `sessionLostVerdict()`, the one predicate;
 *   3. **what to DO about it** — `reactToPlatformUnauthorized()`, the one reaction;
 *   4. **how a request gets its credential** — `applyRequestCredential()`;
 *   5. **how other tabs find out** — `reactToStorageEvent()`, driven by the
 *      `storage` listener `main.js` installs.
 *
 * Everything decidable is a pure function of its arguments: a rule that lives
 * inside an interceptor closure in `main.js` is a rule no unit test can reach
 * (`main.js` mounts the app on import), and this file exists precisely because
 * three copies of one rule drifted. The
 * first version of this fix kept (3)–(5) inline in `main.js` and pinned them by
 * regex over the source; a mutation battery (restore the reported bug on the
 * `stale` branch, invert the storage listener) stayed fully green. The
 * reactions now take their collaborators as arguments — the store's two sync
 * actions, the router push, the storage reader — so a test can hand in fakes
 * and watch what is CALLED, and `main.js` is left with wiring only.
 */

import { safeRedirect } from './safeRedirect'

export const TOKEN_KEY = 'token'
export const USER_KEY = 'auth0_user'

const LOGIN_ROUTE = '/login'

/** Routes that are already the way out — bouncing from them is a loop. */
const AUTH_ROUTES = ['/login', '/setup', '/m']

/** The mobile admin: its own sign-in AND its app — the PWA opens here. */
const MOBILE_ADMIN_ROUTE = '/m'

/** Surfaces whose session may be a CLIENT's rather than the operator's. */
const WORKSPACE_PREFIXES = ['/workspace', '/portal']

/**
 * Public token pages (#3406). A stranger opens these with no account; each
 * carries its own access rule and its own sign-in, so a 401 there is never a
 * reason to leave the page. `tests/unit/publicSurfaceRoutes.spec.js` fails any
 * route reachable without `requiresAuth` that none of these predicates covers.
 */
const PUBLIC_CHAT_PREFIX = '/chat/'
const SHARED_CANVAS_PREFIX = '/canvas/s/'

export function isAuthRoute(path) {
  return AUTH_ROUTES.includes(path || '')
}

/**
 * The way to the login page, carrying the page to come back to (#3444).
 *
 * `Login.vue` has honoured `?redirect=` since #3406; the router guard and the
 * 401 reaction both sent a bare `/login`, so a deep link opened while signed
 * out, or a page whose session died under it, came back to the dashboard.
 * Both build the location here now. No `redirect` for the bare dashboard (that
 * is where a sign-in lands anyway — a dashboard link with a query, such as
 * `?view=` or `?tags=`, is a destination and keeps it), for the sign-in pages
 * themselves (a loop), or for anything `safeRedirect` would refuse on the way
 * back.
 *
 * @param {string} returnPath   the full path (path + query + hash) to return to
 * @returns {{ path: string, query?: { redirect: string } }}
 */
export function loginLocation(returnPath) {
  const target = safeRedirect(returnPath, null)
  const path = target ? target.split(/[?#]/)[0] : ''
  if (!target || target === '/' || isAuthRoute(path)) return { path: LOGIN_ROUTE }
  return { path: LOGIN_ROUTE, query: { redirect: target } }
}

export function isWorkspacePath(path) {
  const p = path || ''
  return WORKSPACE_PREFIXES.some((prefix) => p.startsWith(prefix))
}

// Lower-cased: the router matches paths case-insensitively, so `/Chat/x`
// opens the public chat too and must not be judged an operator page.
export function isPublicChatPath(path) {
  return (path || '').toLowerCase().startsWith(PUBLIC_CHAT_PREFIX)
}

export function isSharedCanvasPath(path) {
  return (path || '').toLowerCase().startsWith(SHARED_CANVAS_PREFIX)
}

/**
 * The stored platform credential, or null.
 *
 * `localStorage` is the durable source and the one other tabs mutate, so it is
 * the source of truth; the Pinia store mirrors it. Reads are wrapped because a
 * private window with site data blocked throws on access rather than returning
 * null — and a throw here would take down an interceptor on every request.
 */
export function readStoredToken() {
  try {
    return localStorage.getItem(TOKEN_KEY) || null
  } catch {
    return null
  }
}

export function readStoredUser() {
  try {
    const raw = localStorage.getItem(USER_KEY)
    return raw ? JSON.parse(raw) : null
  } catch {
    return null
  }
}

/**
 * Forget the platform session locally. ONE implementation (AC #6).
 *
 * `api.js`'s 401 path used to remove only `token` and hard-reload, leaving
 * `auth0_user` behind — so the next load restored a user object for a session
 * that no longer existed, and `initializeAuth` skipped its own cleanup branch
 * because the pair was no longer both-present.
 */
export function clearStoredSession() {
  try {
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem(USER_KEY)
  } catch {
    /* storage unavailable — there is nothing to clear */
  }
}

/**
 * The bearer token an axios request actually went out with, or null.
 *
 * Read from the request config rather than from anywhere current: the question
 * `sessionLostVerdict` asks is whether the credential that FAILED is still the
 * one we hold, and only the config knows what was sent.
 */
export function tokenOfRequest(config) {
  const headers = config?.headers || {}
  const raw = headers.Authorization || headers.authorization || ''
  const value = typeof raw === 'string' ? raw : ''
  return value.startsWith('Bearer ') ? value.slice(7) : null
}

/**
 * Did the server reject the PLATFORM credential? (#3406)
 *
 * Every rejection `get_current_user` makes carries `WWW-Authenticate: Bearer`
 * (its `credentials_exception`, and `OAuth2PasswordBearer`'s missing-token
 * 401); a public link's own session check answers a bare 401. On `/chat/:token`
 * the operator's JWT rides every request, so this header is the only thing
 * that tells "the link's 24 h session expired" from "the operator's token is
 * dead". The backend half is pinned by
 * `tests/unit/test_3406_bearer_challenge_contract.py`.
 *
 * Fails toward `false`: a header it cannot read (absent, a proxy that strips
 * it, an unexpected shape) leaves the session alone. The worst case is a dead
 * token lingering on a public page — never an operator signed out.
 */
export function isBearerChallenge(error) {
  const headers = error?.response?.headers
  if (!headers) return false
  const raw = typeof headers.get === 'function'
    ? headers.get('www-authenticate')
    : (headers['www-authenticate'] ?? headers['WWW-Authenticate'])
  return typeof raw === 'string' && /^\s*bearer\b/i.test(raw)
}

/**
 * What to do about a 401. The ONE predicate, replacing three copies.
 *
 * @returns {'ignore'|'stale'|'logout'|'logout-in-place'}
 *
 *   * `ignore` — this 401 is not the platform session's to act on;
 *   * `stale`  — the credential that failed has since been REPLACED, so the
 *                session it belonged to is already gone and the current one is
 *                innocent. Re-adopt what is stored; never destroy it;
 *   * `logout` — the stored platform credential is the one that failed;
 *   * `logout-in-place` — the same, on a public token page (#3406): end the
 *                dead session but stay, because the page shows its own sign-in.
 *
 * The `stale` arm is finding 1 of the issue, and it is the whole reason this
 * function takes `failedToken`. A Workspace tab left open across a logout and a
 * re-login holds the previous JWT in a closure; its next poll 401s; the old code
 * ran `logout()` and deleted the NEW session's token from under the tab that had
 * just created it. Comparing the two answers that in one line.
 *
 * Order is load-bearing:
 *   - auth routes first, so nothing can bounce off the page that fixes it;
 *   - `stale` before every session question, because a superseded credential
 *     says nothing about the session that replaced it;
 *   - the Workspace/portal veto (AC #5) before the final logout, so a CLIENT
 *     whose browser happens to hold a dead operator JWT is not thrown onto the
 *     operator login on page load. `initializeAuth` calls `fetchUserProfile`
 *     through bare axios on EVERY load, which is exactly how that fired.
 *
 * Note the veto is scoped by path as well as by portal token. Off the Workspace
 * the surface itself is an operator one, so an expired operator JWT bounces
 * there even if a portal token is lying around — that is today's behaviour and
 * this change does not widen it.
 *
 * The public token pages (#3406) never navigate. Before them, a returning
 * visitor's expired link session 401'd on `/chat/:token`, fell through to
 * `logout`, and landed on the operator /login — and an operator previewing
 * their own link was signed out of the platform, because their JWT rode the
 * request that failed.
 */
export function sessionLostVerdict({
  failedToken = null,
  storedToken = null,
  portalTokenPresent = false,
  path = '',
  bearerChallenged = false,
} = {}) {
  // The token that failed IS the stored one — the evidence every in-place
  // arm below requires. A request that carried nothing, answered after a
  // sibling tab wrote a fresh token, says nothing about that token.
  const ownTokenFailed = !!storedToken && failedToken === storedToken

  if (isAuthRoute(path)) {
    // `/m` shows its own sign-in whenever no session is held, and the PWA
    // opens there. A dead token left in storage would keep its panels failing
    // behind a signed-in-looking page and the ws-ticket retry 401ing every 5 s,
    // so a 401 the platform itself issued (a Bearer challenge) ends it here.
    // Not `/login`: a wrong password there carries the challenge too, and a
    // sibling tab's fresh token rides that request (#3406).
    if (path === MOBILE_ADMIN_ROUTE && ownTokenFailed && bearerChallenged) return 'logout-in-place'
    return 'ignore'
  }

  // Superseded: someone replaced the credential between the request and its
  // answer. Whatever went wrong belonged to a session that is already over.
  if (failedToken && storedToken && failedToken !== storedToken) return 'stale'

  const onSharedCanvas = isSharedCanvasPath(path)
  if (onSharedCanvas || isPublicChatPath(path)) {
    // End the platform session only on this page's own evidence: the token
    // that failed IS the stored one, and it was the platform credential that
    // failed. On the canvas every 401 is (a bad token reads as anonymous, and
    // the share then asks for a sign-in); on a chat link only a Bearer
    // challenge says so — a bare 401 is the visitor's own link session. Left
    // in storage, a dead token keeps the ws-ticket retry 401ing every 5 s and
    // bounces the canvas card's Sign in off the `/login -> /` guard.
    const platformRejected = onSharedCanvas || bearerChallenged
    return ownTokenFailed && platformRejected ? 'logout-in-place' : 'ignore'
  }

  const onWorkspace = isWorkspacePath(path)

  // No platform session to end. On the Workspace that is the ordinary state of
  // an external client; anywhere else it still means "go and sign in".
  if (!storedToken) return onWorkspace ? 'ignore' : 'logout'

  // AC #5 — a live client session owns this tab, and the platform credential
  // beside it is not what the person is using.
  if (onWorkspace && portalTokenPresent) return 'ignore'

  return 'logout'
}


// ---------------------------------------------------------------------------
// The one handler, reached from three transports (AC #3)
// ---------------------------------------------------------------------------
//
// Acting on the verdict needs the router and the auth store, and both of those
// import (transitively) the modules that need to CALL this — so the reaction is
// registered from `main.js`, where they already live, and the transports reach
// it through here. A direct import would be a cycle; this is the same shape
// `clientPortal.js::setPlatformSessionLostHandler` already uses, generalised so
// there is one of it instead of one per transport.

let _onPlatformUnauthorized = null

export function setPlatformUnauthorizedHandler(fn) {
  _onPlatformUnauthorized = fn
}

/**
 * Report a 401 to the single handler. Never throws and never returns a promise
 * the caller must await: an interceptor's job is to reject the original error,
 * not to wait on the logout it may have triggered.
 */
export function notifyPlatformUnauthorized(error) {
  try {
    const result = _onPlatformUnauthorized?.(error)
    // The reaction pushes a route, and Vue Router REJECTS a redundant or
    // aborted navigation. A sync try/catch cannot see that, so a second 401
    // arriving while /login is already loading would surface as an unhandled
    // rejection in every user's console — noise that looks like a real fault.
    if (result && typeof result.catch === 'function') result.catch(() => {})
  } catch {
    /* a failure to react must never replace the error being rejected */
  }
}


// ---------------------------------------------------------------------------
// The reactions, as functions of their collaborators (#2791 review C4 / CI gap)
// ---------------------------------------------------------------------------

/**
 * Give one outgoing request the CURRENT platform credential.
 *
 * Every bare-`axios` call site (~368 of them outside `api.js`) is served by
 * this, installed as a global request interceptor from `main.js`. An EXPLICIT
 * header on the config wins — the logout revoke must carry a token storage has
 * already dropped (#2258's ordering) — and everything else gets `readToken()`
 * per request, so there is exactly one place a credential can come from.
 *
 * `axios.defaults.headers.common['Authorization']` is deliberately NOT one of
 * the sources: axios merges it into `config.headers` BEFORE the interceptor
 * chain runs, so a value written there would arrive here looking explicit and
 * win over storage on every request for the life of the tab. Nothing may write
 * it — `platformSessionSync.spec.js` walks the whole source tree for a writer.
 *
 * @param {object} config  an axios request config (mutated and returned)
 * @param {() => string|null} readToken
 */
export function applyRequestCredential(config, readToken = readStoredToken) {
  const headers = config.headers || {}
  if (!headers.Authorization && !headers.authorization) {
    const token = readToken()
    if (token) headers.Authorization = `Bearer ${token}`
  }
  config.headers = headers
  return config
}

/**
 * The path a 401 is judged against (#3406).
 *
 * `router.currentRoute` is START_LOCATION — path `/` — until the FIRST
 * navigation completes, and the guard holds that navigation open across
 * `checkSetupStatus()`'s fetch. A dead token's `/api/users/me` or ws-ticket
 * 401 lands inside that window, so it was judged as if the person were on the
 * dashboard: a `/chat/` visitor was pushed to /login over the page they were
 * loading, and a Workspace client lost #2791's veto the same way. Until the
 * router has settled, the address bar is the truth.
 *
 * @param {object} router          the app router (its `currentRoute` ref is read)
 * @param {object} startLocation   vue-router's `START_LOCATION`
 * @param {string} locationPath    `window.location.pathname`
 */
export function pathForVerdict(router, startLocation, locationPath = '') {
  const current = router?.currentRoute?.value
  if (!current || current === startLocation || !current.path) return locationPath || ''
  return current.path
}

/**
 * The page a 401 happened on, query and hash included — the return path a
 * `logout` verdict sends to `/login` (#3444). The same rule as
 * `pathForVerdict`: until the first navigation settles, the address bar.
 *
 * @param {object} router          the app router
 * @param {object} startLocation   vue-router's `START_LOCATION`
 * @param {{pathname?: string, search?: string, hash?: string}} location  `window.location`
 */
export function fullPathForVerdict(router, startLocation, location = {}) {
  const current = router?.currentRoute?.value
  if (!current || current === startLocation || !current.path) {
    return `${location.pathname || ''}${location.search || ''}${location.hash || ''}`
  }
  return current.fullPath || current.path
}

/**
 * Act on a 401. The ONE reaction, behind the ONE verdict.
 *
 * @param {object} error         the axios error (only `config` is read)
 * @param {object} deps
 * @param {string} deps.path                  the current route path
 * @param {string} [deps.returnPath]          the full page to come back to after
 *                                            signing in (#3444); defaults to `path`
 * @param {boolean} deps.portalTokenPresent   does THIS TAB hold a client session
 * @param {() => string|null} [deps.readToken]
 * @param {() => void} deps.adoptStoredSession   authStore.adoptStoredSession
 * @param {() => unknown} deps.logout             authStore.logout — NOT awaited
 * @param {(location: object) => Promise|unknown} deps.goToLogin
 *                                            router.push — handed `loginLocation(returnPath)`
 * @returns {{ verdict: 'ignore'|'stale'|'logout'|'logout-in-place', navigation: unknown }}
 *   `navigation` is whatever `goToLogin` returned, so the caller can absorb a
 *   rejected (redundant) navigation — see `notifyPlatformUnauthorized`.
 */
export function reactToPlatformUnauthorized(error, {
  path = '',
  returnPath = path,
  portalTokenPresent = false,
  readToken = readStoredToken,
  adoptStoredSession,
  logout,
  goToLogin,
}) {
  const verdict = sessionLostVerdict({
    failedToken: tokenOfRequest(error?.config),
    storedToken: readToken(),
    portalTokenPresent,
    path,
    bearerChallenged: isBearerChallenge(error),
  })

  if (verdict === 'ignore') return { verdict, navigation: undefined }

  if (verdict === 'stale') {
    // The credential that failed has already been replaced — by a re-login in
    // this browser, in this tab or another. Destroying the session now would
    // delete the NEW token, which is the reported bug: a Workspace tab left open
    // across a logout/login killed the fresh session within one poll.
    adoptStoredSession()
    return { verdict, navigation: undefined }
  }

  // NOT awaited, deliberately. `logout()` clears local state synchronously
  // before its first `await` (#2258's ordering), so the `/login → /` router
  // guard — which keys on `isAuthenticated` — is already satisfied when the push
  // runs. Awaiting would hold the user on a dead page for the length of the
  // server revoke, and a hung revoke would hold them there indefinitely.
  logout()
  // #3406 — a public token page shows its own sign-in; leaving it would take
  // the visitor away from the link they opened.
  if (verdict === 'logout-in-place') return { verdict, navigation: undefined }
  // #3444 — on an operator page and on the Workspace alike (#3466), the page
  // the session died on rides along, so signing in comes back to it.
  return { verdict, navigation: goToLogin(loginLocation(returnPath)) }
}

/**
 * A sibling tab changed `localStorage`. Converge on what it holds now.
 *
 * The `storage` event does NOT fire in the tab that made the change, so this is
 * purely "somebody else did something". Neither branch navigates (an open
 * Workspace that changed hands does: `startOverForNewPerson`): a background
 * tab pushing `/login` is the noise this issue reports; the visible tab converges
 * through the router guard and its next request, both of which read the state
 * the store actions set.
 *
 * Keys: the token, the user (a sibling login writes `token` first and
 * `auth0_user` a tick later — reacting to both closes that gap), and `null`,
 * which is a whole-storage clear and ends the session too.
 *
 * @returns {'adopt'|'ended'|'ignored'}
 */
export function reactToStorageEvent(event, {
  storage,
  readToken = readStoredToken,
  adoptStoredSession,
  applySessionEndedElsewhere,
}) {
  if (storage !== undefined && event?.storageArea !== storage) return 'ignored'
  const key = event?.key
  if (key !== null && key !== TOKEN_KEY && key !== USER_KEY) return 'ignored'
  if (readToken()) {
    adoptStoredSession()
    return 'adopt'
  }
  applySessionEndedElsewhere()
  return 'ended'
}

/**
 * Another tab signed in as SOMEONE ELSE while this one had the Workspace open
 * (trinity-enterprise#1621). Its chat list, the open chat and the name in the
 * footer are the first person's and live in the shell, so the tab starts over
 * with a full load. At the Workspace root, as after a sign-out: the address may
 * name a chat of the first person's. Their unsent drafts are stored under their
 * own address and stay for them.
 *
 * Workspace pages only; a platform page keeps converging in place. Never in a
 * client's own tab, which does not run on the platform session. A load needs
 * the stored profile beside the token (`initializeAuth`), and a sign-in can
 * store it later, so it is read first when it is missing.
 *
 * @returns {Promise<boolean>} whether the tab starts over
 */
export async function startOverForNewPerson({
  personReplaced = false,
  clientSession = false,
  path = '',
  readUser = readStoredUser,
  refreshProfile,
  goTo,
}) {
  if (!personReplaced || clientSession || !isWorkspacePath(path)) return false
  if (!readUser()) await refreshProfile()
  if (!readUser()) return false
  goTo('/workspace')
  return true
}
