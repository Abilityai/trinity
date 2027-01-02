/**
 * #2791 — the store side: adopting a session, losing one to another tab, and
 * the source guards for the wiring a node-env spec cannot execute.
 *
 * `vitest.config.js` pins `environment: 'node'`: there is no `window`, so the
 * interceptors and the `storage` listener registered in `main.js` cannot be
 * driven here. What CAN be driven is everything they delegate to — and after
 * the merge-train review of this PR, that is the whole reaction, not just the
 * verdict: `reactToPlatformUnauthorized`, `reactToStorageEvent` and
 * `applyRequestCredential` take their collaborators as arguments and are
 * EXECUTED below with fakes. The first version pinned the wiring by regex, and
 * a mutation battery (restore the reported bug on the `stale` branch; invert
 * the storage listener) stayed fully green. `main.js` is now wiring only, and
 * the source guards at the bottom assert exactly that: that it calls these.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { readFileSync, readdirSync } from 'fs'
import { fileURLToPath } from 'url'
import { join, relative } from 'path'
import { stripComments } from './helpers/stripComments'

// node has no localStorage; the same hoisted shim `workspaceSignOut.spec.js`
// uses, because `auth.js` reads storage at import time.
vi.hoisted(() => {
  const store = new Map()
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
    clear: () => store.clear(),
  }
})

vi.mock('axios', () => {
  const mock = {
    get: vi.fn().mockResolvedValue({ data: { email: 'op@example.com', role: 'admin' } }),
    post: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    create: vi.fn(() => ({
      get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
      defaults: { headers: { common: {} } },
      interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    })),
  }
  return { default: mock }
})

const read = (rel) => stripComments(
  readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8'),
)
const MAIN = read('../../src/main.js')
const API = read('../../src/api.js')
const AUTH = read('../../src/stores/auth.js')
const PORTAL = read('../../src/stores/clientPortal.js')
const APP = read('../../src/App.vue')

// Every source file under src/frontend/src, comments stripped — for the guards
// that must walk the WHOLE tree. The first version of the defaults-writer guard
// walked `auth.js` only and stayed green over `App.vue:64`, the one writer that
// made the whole mechanism inert (review C2; Invariant #5's "a guard that walks
// only one of the two trees is not a guard").
const SRC_ROOT = fileURLToPath(new URL('../../src/', import.meta.url))
function walk(dir) {
  const out = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) out.push(...walk(full))
    else if (/\.(js|vue|ts)$/.test(entry.name)) out.push(full)
  }
  return out
}
const TREE = walk(SRC_ROOT).map((f) => ({
  file: relative(SRC_ROOT, f),
  src: stripComments(readFileSync(f, 'utf8')),
}))

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  vi.clearAllMocks()
})

describe('adopting the session the browser actually holds', () => {
  it('a superseded tab converges on the CURRENT token instead of destroying it', async () => {
    const { useAuthStore } = await import('@/stores/auth')
    const auth = useAuthStore()
    auth.token = 'old-jwt'
    auth.isAuthenticated = true
    localStorage.setItem('token', 'new-jwt')
    localStorage.setItem('auth0_user', JSON.stringify({ email: 'op@example.com' }))

    expect(auth.adoptStoredSession()).toBe(true)
    expect(auth.token).toBe('new-jwt')
    expect(auth.isAuthenticated).toBe(true)
    // The whole point: the new session's credential is still in storage.
    expect(localStorage.getItem('token')).toBe('new-jwt')
  })

  it('role-gated UI stays closed until the new token’s own profile lands (#2198)', async () => {
    const { useAuthStore } = await import('@/stores/auth')
    const auth = useAuthStore()
    auth.token = 'old-jwt'
    auth.profileVerified = true          // verified for the PREVIOUS principal
    localStorage.setItem('token', 'new-jwt')

    auth.adoptStoredSession()
    expect(auth.profileVerified).toBe(false)
  })

  it('adopting an identical token is a no-op, so a storm of 401s costs one fetch', async () => {
    const axios = (await import('axios')).default
    const { useAuthStore } = await import('@/stores/auth')
    const auth = useAuthStore()
    auth.token = 'jwt'
    localStorage.setItem('token', 'jwt')

    expect(auth.adoptStoredSession()).toBe(true)
    expect(axios.get).not.toHaveBeenCalled()
  })

  it('adopting when storage is empty ends the session locally', async () => {
    const { useAuthStore } = await import('@/stores/auth')
    const auth = useAuthStore()
    auth.token = 'jwt'
    auth.isAuthenticated = true

    expect(auth.adoptStoredSession()).toBe(false)
    expect(auth.isAuthenticated).toBe(false)
    expect(auth.token).toBeNull()
  })
})

describe('the Workspace drops one person\'s views when another account is adopted (trinity-enterprise#1621)', () => {
  async function adopt({ held, stored, portalToken = null }) {
    const { useAuthStore } = await import('@/stores/auth')
    const { useClientPortalStore } = await import('@/stores/clientPortal')
    const auth = useAuthStore()
    const portal = useClientPortalStore()
    auth.token = held
    portal.portalToken = portalToken
    portal.dropPersonViews = vi.fn()
    localStorage.setItem('token', stored)
    auth.adoptStoredSession()
    await vi.dynamicImportSettled()
    return portal.dropPersonViews
  }

  it('a sibling tab signed in as someone else: dropped, and read again', async () => {
    expect(await adopt({ held: 'A', stored: 'B' })).toHaveBeenCalledWith({ reload: true })
  })

  it('the same session: nothing is dropped', async () => {
    expect(await adopt({ held: 'A', stored: 'A' })).not.toHaveBeenCalled()
  })

  it('a client is signed in here with their own session: nothing of theirs is dropped', async () => {
    expect(await adopt({ held: 'A', stored: 'B', portalToken: 'client' })).not.toHaveBeenCalled()
  })
})

describe('a Workspace tab starts over when another tab signs in as someone else (trinity-enterprise#1621)', () => {
  const jwt = (sub, n = 1) => `h.${btoa(JSON.stringify({ sub, n, mode: 'email' }))}.s`

  /** Tab 1 as `person`, with the real store and the real reactions; `siblingTab`
   *  writes what another tab writes and delivers the event for it. */
  async function tab(person, { path = '/workspace/a/scout', portalToken = null, suppressed = false } = {}) {
    const { useAuthStore } = await import('@/stores/auth')
    const { useClientPortalStore } = await import('@/stores/clientPortal')
    const { reactToStorageEvent, startOverForNewPerson } = await import('@/utils/platformSession')
    const auth = useAuthStore()
    const portal = useClientPortalStore()
    auth.token = jwt(person)
    auth.isAuthenticated = true
    portal.portalToken = portalToken
    portal.platformFallbackSuppressed = suppressed
    const goTo = vi.fn()
    const refreshProfile = vi.fn(async () => { localStorage.setItem('auth0_user', '{"email":"fresh@example.com"}') })
    const deliver = async (key) => {
      reactToStorageEvent({ key, storageArea: localStorage }, {
        storage: localStorage,
        adoptStoredSession: () => auth.adoptStoredSession(),
        applySessionEndedElsewhere: () => auth.applySessionEndedElsewhere(),
      })
      await startOverForNewPerson({
        personReplaced: auth.personReplaced,
        clientSession: !!portal.portalToken || !!portal.platformFallbackSuppressed,
        path, refreshProfile, goTo,
      })
      await vi.dynamicImportSettled()
    }
    const siblingTab = {
      signOut: async () => { localStorage.clear(); await deliver('token') },
      signIn: async (token, user = { email: 'x@example.com' }) => {
        localStorage.setItem('token', token)
        if (user) localStorage.setItem('auth0_user', JSON.stringify(user))
        await deliver('token')
      },
    }
    return { auth, goTo, refreshProfile, siblingTab, deliver }
  }

  it('signed out there, then someone else: one full load of the Workspace root', async () => {
    const t = await tab('ana')
    await t.siblingTab.signOut()
    expect(t.goTo).not.toHaveBeenCalled()
    await t.siblingTab.signIn(jwt('ben'))
    expect(t.goTo).toHaveBeenCalledTimes(1)
    expect(t.goTo).toHaveBeenCalledWith('/workspace')
    expect(t.refreshProfile).not.toHaveBeenCalled()
  })

  it('replaced with no sign-out between: the same', async () => {
    const t = await tab('ana')
    await t.siblingTab.signIn(jwt('ben'))
    expect(t.goTo).toHaveBeenCalledWith('/workspace')
  })

  it("the same person's new token changes nothing on screen", async () => {
    const t = await tab('ana')
    await t.siblingTab.signIn(jwt('ana', 2))
    await t.siblingTab.signOut()
    await t.siblingTab.signIn(jwt('ana', 3))
    expect(t.auth.token).toBe(jwt('ana', 3))
    expect(t.goTo).not.toHaveBeenCalled()
  })

  it('a sign-in that stored no profile yet: reads it first, or the load would find no session', async () => {
    const t = await tab('ana')
    await t.siblingTab.signIn(jwt('ben'), null)
    expect(t.refreshProfile).toHaveBeenCalledTimes(1)
    expect(t.goTo).toHaveBeenCalledWith('/workspace')
  })

  it('and stays put while the profile cannot be read, until it arrives', async () => {
    const t = await tab('ana')
    t.refreshProfile.mockImplementation(async () => {})
    const axios = (await import('axios')).default
    axios.get.mockRejectedValueOnce(new Error('offline'))   // the adoption's own read
    await t.siblingTab.signIn(jwt('ben'), null)
    expect(t.goTo).not.toHaveBeenCalled()
    localStorage.setItem('auth0_user', '{"email":"ben@example.com"}')
    await t.deliver('auth0_user')
    expect(t.goTo).toHaveBeenCalledWith('/workspace')
  })

  it.each([['/'], ['/agents/scout'], ['/settings'], ['/m'], ['/login']])('a platform page (%s) is left as it was', async (path) => {
    const t = await tab('ana', { path })
    await t.siblingTab.signIn(jwt('ben'))
    expect(t.auth.token).toBe(jwt('ben'))
    expect(t.goTo).not.toHaveBeenCalled()
  })

  it.each([[{ portalToken: 'client' }], [{ suppressed: true }]])("a client's own tab is not the platform account's: %o", async (client) => {
    const t = await tab('ana', client)
    await t.siblingTab.signIn(jwt('ben'))
    expect(t.goTo).not.toHaveBeenCalled()
  })

  it('a sign-in made in this tab settles it: the next event starts nothing over', async () => {
    const t = await tab('ana', { path: '/login' })
    await t.siblingTab.signIn(jwt('ben'))
    expect(t.auth.personReplaced).toBe(true)
    await t.auth._finalizeLogin(jwt('cy'), { email: 'cy@example.com' })
    expect(t.auth.personReplaced).toBe(false)
  })

  it('main.js wires it', () => {
    expect(MAIN).toContain('startOverForNewPerson({')
    expect(MAIN).toContain('personReplaced: authStore.personReplaced,')
    expect(MAIN).toContain('clientSession: !!portalStore.portalToken || !!portalStore.platformFallbackSuppressed,')
    expect(MAIN).toContain('path: window.location.pathname,')
    expect(MAIN).toContain('goTo: (path) => window.location.replace(path),')
  })
})

describe('a sibling tab ending the session', () => {
  it('drops the in-memory mirror without a second server revoke', async () => {
    const axios = (await import('axios')).default
    const { useAuthStore } = await import('@/stores/auth')
    const auth = useAuthStore()
    auth.token = 'jwt'
    auth.isAuthenticated = true
    auth.profileVerified = true

    auth.applySessionEndedElsewhere()

    expect(auth.isAuthenticated).toBe(false)
    expect(auth.profileVerified).toBe(false)
    // `logout()` would POST /api/auth/logout for a token another tab already
    // revoked, and would write to localStorage — so N background tabs reacting
    // to one `storage` event would each clear storage again.
    expect(axios.post).not.toHaveBeenCalled()
  })

  it('does not itself write to storage — the tab that logged out already did', async () => {
    const { useAuthStore } = await import('@/stores/auth')
    localStorage.setItem('auth0_user', JSON.stringify({ email: 'someone@example.com' }))
    const spy = vi.spyOn(localStorage, 'removeItem')
    useAuthStore().applySessionEndedElsewhere()
    expect(spy).not.toHaveBeenCalled()
    // …and the sibling's own key is untouched, so a tab that ended a PORTAL
    // session has not also wiped the platform user record.
    expect(localStorage.getItem('auth0_user')).not.toBeNull()
    spy.mockRestore()
  })
})

describe('the reaction to a 401, executed (review C4 + the CI gap)', () => {
  // Fakes for the collaborators main.js supplies for real.
  function harness({ storedToken = 'NEW', portalTokenPresent = false, path = '/agents' } = {}) {
    const calls = { adopt: 0, logout: 0, login: 0 }
    const deps = {
      path,
      portalTokenPresent,
      readToken: () => storedToken,
      adoptStoredSession: () => { calls.adopt += 1 },
      logout: () => { calls.logout += 1 },
      goToLogin: () => { calls.login += 1; return Promise.resolve('navigated') },
    }
    return { calls, deps }
  }
  const failedWith = (token) => ({ config: { headers: { Authorization: `Bearer ${token}` } } })

  it('the reported bug: a superseded token ADOPTS the current session and never logs out', async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: 'NEW' })
    const { verdict } = reactToPlatformUnauthorized(failedWith('OLD'), deps)
    expect(verdict).toBe('stale')
    expect(calls).toEqual({ adopt: 1, logout: 0, login: 0 })
  })

  it('the stored token itself failing logs out and navigates, in that order, without awaiting', async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const order = []
    const { deps } = harness({ storedToken: 'CUR' })
    deps.logout = () => order.push('logout')
    deps.goToLogin = () => { order.push('login'); return Promise.resolve() }
    const { verdict, navigation } = reactToPlatformUnauthorized(failedWith('CUR'), deps)
    expect(verdict).toBe('logout')
    expect(order).toEqual(['logout', 'login'])
    // The navigation promise is RETURNED so notifyPlatformUnauthorized can
    // absorb a rejected redundant navigation (review C4).
    expect(typeof navigation?.then).toBe('function')
  })

  it("a client tab's dead operator JWT on the Workspace is ignored (AC #5)", async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: 'CUR', portalTokenPresent: true, path: '/workspace' })
    expect(reactToPlatformUnauthorized(failedWith('CUR'), deps).verdict).toBe('ignore')
    expect(calls).toEqual({ adopt: 0, logout: 0, login: 0 })
  })

  it('an auth route never bounces off itself', async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: 'CUR', path: '/login' })
    expect(reactToPlatformUnauthorized(failedWith('CUR'), deps).verdict).toBe('ignore')
    expect(calls.login).toBe(0)
  })

  // #3406 — the public token pages own their sign-in, so nothing there
  // navigates; the Bearer challenge decides whether the platform session ends.
  const challenged = (token) => ({
    ...failedWith(token),
    response: { status: 401, headers: { 'www-authenticate': 'Bearer' } },
  })
  const linkSession401 = (token) => ({
    ...failedWith(token),
    response: { status: 401, headers: { 'content-type': 'application/json' } },
  })

  it("#3406 — an expired link session on /chat/ leaves the operator's live session alone (AC1/AC2)", async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: 'CUR', path: '/chat/abc123' })
    const { verdict, navigation } = reactToPlatformUnauthorized(linkSession401('CUR'), deps)
    expect(verdict).toBe('ignore')
    expect(navigation).toBeUndefined()
    expect(calls).toEqual({ adopt: 0, logout: 0, login: 0 })
  })

  it('#3406 — a dead operator token on /chat/ is ended where it stands: logout, never /login', async () => {
    // The ws-ticket POST retries every 5 s while a token is stored; ending the
    // dead one is what stops that loop. The visitor's page stays put.
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: 'CUR', path: '/chat/abc123' })
    const { verdict, navigation } = reactToPlatformUnauthorized(challenged('CUR'), deps)
    expect(verdict).toBe('logout-in-place')
    expect(navigation).toBeUndefined()
    expect(calls).toEqual({ adopt: 0, logout: 1, login: 0 })
  })

  it('#3406 — a shared canvas 401 ends a dead session in place, so its own Sign in card stands', async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: 'CUR', path: '/canvas/s/tok_1' })
    const { verdict, navigation } = reactToPlatformUnauthorized(linkSession401('CUR'), deps)
    expect(verdict).toBe('logout-in-place')
    expect(navigation).toBeUndefined()
    expect(calls).toEqual({ adopt: 0, logout: 1, login: 0 })
  })

  it('#3406 — a dead token on /m (the PWA start page) is ended in place: its inline login shows', async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: 'CUR', path: '/m' })
    const { verdict, navigation } = reactToPlatformUnauthorized(challenged('CUR'), deps)
    expect(verdict).toBe('logout-in-place')
    expect(navigation).toBeUndefined()
    expect(calls).toEqual({ adopt: 0, logout: 1, login: 0 })
  })

  it("#3406 — logout's own revoke re-entering on the canvas ends nothing (no loop)", async () => {
    const { reactToPlatformUnauthorized } = await import('@/utils/platformSession')
    const { calls, deps } = harness({ storedToken: null, path: '/canvas/s/tok_1' })
    expect(reactToPlatformUnauthorized(challenged('DEAD'), deps).verdict).toBe('ignore')
    expect(calls).toEqual({ adopt: 0, logout: 0, login: 0 })
  })

  it('a rejected redundant navigation from the REAL handler shape is absorbed', async () => {
    const { reactToPlatformUnauthorized, setPlatformUnauthorizedHandler, notifyPlatformUnauthorized } =
      await import('@/utils/platformSession')
    const { deps } = harness({ storedToken: 'CUR' })
    deps.goToLogin = () => Promise.reject(new Error('Avoided redundant navigation to /login'))
    let escaped = null
    const onUnhandled = (e) => { escaped = e }
    process.on('unhandledRejection', onUnhandled)
    try {
      // The production handler RETURNS the reaction's navigation — the shape
      // review C4 found missing (it ended `router.push(...)` without `return`).
      setPlatformUnauthorizedHandler((error) => reactToPlatformUnauthorized(error, deps).navigation)
      notifyPlatformUnauthorized(failedWith('CUR'))
      await new Promise((r) => setTimeout(r, 10))
    } finally {
      process.off('unhandledRejection', onUnhandled)
      setPlatformUnauthorizedHandler(null)
    }
    expect(escaped).toBeNull()
  })
})

describe('the storage listener, executed (AC #2)', () => {
  function harness(storedToken) {
    const calls = { adopt: 0, ended: 0 }
    const storage = {}
    const deps = {
      storage,
      readToken: () => storedToken,
      adoptStoredSession: () => { calls.adopt += 1 },
      applySessionEndedElsewhere: () => { calls.ended += 1 },
    }
    return { calls, deps, storage }
  }

  it('a sibling LOGIN adopts; a sibling LOGOUT ends — never the other way round', async () => {
    const { reactToStorageEvent, TOKEN_KEY } = await import('@/utils/platformSession')
    let h = harness('NEW')
    expect(reactToStorageEvent({ key: TOKEN_KEY, storageArea: h.storage }, h.deps)).toBe('adopt')
    expect(h.calls).toEqual({ adopt: 1, ended: 0 })
    h = harness(null)
    expect(reactToStorageEvent({ key: TOKEN_KEY, storageArea: h.storage }, h.deps)).toBe('ended')
    expect(h.calls).toEqual({ adopt: 0, ended: 1 })
  })

  it('a whole-storage clear ends the session too', async () => {
    const { reactToStorageEvent } = await import('@/utils/platformSession')
    const h = harness(null)
    expect(reactToStorageEvent({ key: null, storageArea: h.storage }, h.deps)).toBe('ended')
  })

  it('the user key is heard as well — a sibling login writes it a tick after the token (W6)', async () => {
    const { reactToStorageEvent, USER_KEY } = await import('@/utils/platformSession')
    const h = harness('NEW')
    expect(reactToStorageEvent({ key: USER_KEY, storageArea: h.storage }, h.deps)).toBe('adopt')
  })

  it('other keys and other storage areas are ignored', async () => {
    const { reactToStorageEvent, TOKEN_KEY } = await import('@/utils/platformSession')
    const h = harness('NEW')
    expect(reactToStorageEvent({ key: 'trinity-dashboard-view', storageArea: h.storage }, h.deps)).toBe('ignored')
    expect(reactToStorageEvent({ key: TOKEN_KEY, storageArea: {} }, h.deps)).toBe('ignored')
    expect(h.calls).toEqual({ adopt: 0, ended: 0 })
  })
})

describe('the request credential, executed', () => {
  it('a bare request gets the CURRENT stored token', async () => {
    const { applyRequestCredential } = await import('@/utils/platformSession')
    const cfg = applyRequestCredential({ url: '/api/x' }, () => 'CUR')
    expect(cfg.headers.Authorization).toBe('Bearer CUR')
  })

  it('an explicit header wins — the logout revoke depends on it (#2258)', async () => {
    const { applyRequestCredential } = await import('@/utils/platformSession')
    const cfg = applyRequestCredential({ headers: { Authorization: 'Bearer REVOKING' } }, () => 'CUR')
    expect(cfg.headers.Authorization).toBe('Bearer REVOKING')
    const lower = applyRequestCredential({ headers: { authorization: 'Bearer x' } }, () => 'CUR')
    expect(lower.headers.Authorization).toBeUndefined()
  })

  it('no stored token means no header, not a "Bearer null"', async () => {
    const { applyRequestCredential } = await import('@/utils/platformSession')
    const cfg = applyRequestCredential({}, () => null)
    expect(cfg.headers.Authorization).toBeUndefined()
  })
})

describe('adopting the browser session drops any in-memory credential copy (W2)', () => {
  it('adoptStoredSession and applySessionEndedElsewhere both delete the axios default', async () => {
    const axios = (await import('axios')).default
    const { useAuthStore } = await import('@/stores/auth')
    const auth = useAuthStore()
    axios.defaults.headers.common['Authorization'] = 'Bearer STALE-FROM-A-PREVIOUS-BUILD'
    localStorage.setItem('token', 'NEW')
    auth.adoptStoredSession()
    expect(axios.defaults.headers.common['Authorization']).toBeUndefined()
    axios.defaults.headers.common['Authorization'] = 'Bearer STALE-AGAIN'
    auth.applySessionEndedElsewhere()
    expect(axios.defaults.headers.common['Authorization']).toBeUndefined()
  })
})

describe('one credential source, one handler (source guards — wiring only)', () => {
  it('NOTHING in src/frontend/src writes the axios defaults Authorization copy', () => {
    // Walks the whole tree. Axios merges this default into every request BEFORE
    // the interceptor chain runs, so one writer anywhere makes
    // applyRequestCredential inert for the life of the tab — which is exactly
    // what App.vue:64 did while the previous version of this guard read
    // auth.js alone.
    const writers = TREE
      .filter(({ src }) => /axios\.defaults\.headers\.common\[['"]Authorization['"]\]\s*=/.test(src))
      .map(({ file }) => file)
    expect(writers).toEqual([])
    // Only deletes remain, and they are the belt in the two sync actions + logout.
    expect(AUTH.match(/delete axios\.defaults\.headers\.common\['Authorization'\]/g)?.length).toBeGreaterThanOrEqual(3)
    expect(APP).not.toContain('axios.defaults')
  })

  it('one reader: nothing outside platformSession.js reads the token key from storage directly', () => {
    const readers = TREE
      .filter(({ file }) => file !== 'utils/platformSession.js')
      .filter(({ src }) => /localStorage\.getItem\(['"]token['"]\)/.test(src))
      .map(({ file }) => file)
    expect(readers).toEqual([])
  })

  it('main.js wires the executed reactions and nothing else', () => {
    expect(MAIN).toContain('axios.interceptors.request.use((config) => applyRequestCredential(config))')
    expect(MAIN).toContain('reactToPlatformUnauthorized(error, {')
    expect(MAIN).toContain('reactToStorageEvent(event, {')
    expect(MAIN).toContain('setPlatformUnauthorizedHandler(handlePlatformUnauthorized)')
    // The handler RETURNS the navigation (review C4).
    expect(MAIN).toContain('return navigation')
    // No private copy of the verdict or the reaction survives in main.js.
    expect(MAIN).not.toContain('sessionLostVerdict(')
    expect(MAIN).not.toContain("router.push('/login')\n}")
  })

  it('#3444 — main.js hands the reaction the full page and pushes the location it builds', () => {
    // Executed against the real router in loginReturnPath.spec.js; this pins
    // the two lines that feed it.
    expect(MAIN).toContain('returnPath: fullPathForVerdict(router, START_LOCATION, window.location),')
    expect(MAIN).toContain('goToLogin: (location) => router.push(location),')
    expect(MAIN).not.toContain("router.push('/login')")
  })

  it('trinity-enterprise#837 — main.js and api.js wire the workspace_only reaction', () => {
    // The reaction itself is executed in workspaceOnly.spec.js; these pin the
    // hand-offs, which a node-env spec cannot drive (deleting one left the
    // suite green, review item 15).
    expect(MAIN).toContain('setWorkspaceOnlyHandler(() => reactToWorkspaceOnly({')
    expect(MAIN).toContain('currentRole: () => useAuthStore().user?.role,')
    expect(MAIN).toContain('rescope: () => reconnectWebSocket(),')
    expect(MAIN).toContain('else notifyWorkspaceOnly(error)')
    expect(read('../../src/api.js')).toContain('else notifyWorkspaceOnly(error)')
  })

  it('trinity-enterprise#1054 — main.js, api.js and portalHttp wire the terms reaction', () => {
    // The reaction and the api.js / portalHttp interceptors are executed in
    // apiTermsRequiredInterceptor.spec.js; these pin the main.js hand-offs a
    // node-env spec cannot drive.
    expect(MAIN).toContain('setTermsRefusalHandler((error) => reactToTermsRefusal(error, {')
    expect(MAIN).toContain('currentPath: () => fullPathForVerdict(router, START_LOCATION, window.location),')
    expect(MAIN).toContain('push: (location) => router.push(location),')
    expect(MAIN).toContain('    notifyTermsRefusal(error)\n')
  })

  it('#3406 — a 401 is judged against the address being loaded, not START_LOCATION', () => {
    // `router.currentRoute.value.path` is "/" until the first navigation
    // completes, so `currentRoute.value?.path || window.location.pathname`
    // never reached its fallback. The behaviour is executed against a real
    // router in platformSessionVerdict.spec.js; this pins the one line that
    // hands it the router.
    expect(MAIN).toContain('path: pathForVerdict(router, START_LOCATION, window.location.pathname),')
    expect(MAIN).toMatch(/import \{[^}]*\bSTART_LOCATION\b[^}]*\} from 'vue-router'/)
    expect(MAIN).not.toContain('router.currentRoute.value?.path')
  })

  it('the Workspace veto reads the per-tab store, not shared storage (W1)', () => {
    expect(MAIN).toContain('const portalStore = useClientPortalStore()')
    expect(MAIN).toContain('portalTokenPresent = !!portalStore.portalToken || !!portalStore.platformFallbackSuppressed')
    expect(MAIN).not.toContain('localStorage.getItem(PORTAL_TOKEN_KEY)')
  })

  it('all three 401 sites report to the single handler', () => {
    expect(API).toContain('notifyPlatformUnauthorized(error)')
    expect(MAIN).toContain('notifyPlatformUnauthorized(error)')
    expect(PORTAL).toContain('notifyPlatformUnauthorized(error)')
  })

  it('none of them carries a private copy of the bounce predicate', () => {
    for (const src of [API, MAIN]) {
      expect(src).not.toContain('const internalSession =')
      expect(src).not.toMatch(/!onWorkspace \|\| internalSession/)
    }
  })

  it('the api.js 401 path no longer hard-reloads or half-clears', () => {
    expect(API).not.toContain("window.location.href = '/login'")
    expect(API).not.toContain("localStorage.removeItem('token')")
    expect(API).toContain('readStoredToken()')
  })

  it('the reaction does not hold the user on a dead page for the revoke', () => {
    expect(MAIN).not.toContain('await authStore.logout()')
    expect(AUTH).toContain('headers: { Authorization: `Bearer ${revoking}` }')
  })

  it('a throwing reaction never replaces the error being rejected', async () => {
    const { setPlatformUnauthorizedHandler, notifyPlatformUnauthorized } =
      await import('@/utils/platformSession')
    setPlatformUnauthorizedHandler(() => { throw new Error('boom') })
    expect(() => notifyPlatformUnauthorized({})).not.toThrow()
    setPlatformUnauthorizedHandler(null)
  })
})
