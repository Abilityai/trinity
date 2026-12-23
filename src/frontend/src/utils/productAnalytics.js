/**
 * Product analytics: the facade the app calls (trinity-enterprise#1872).
 *
 * Inert by default. `start()` asks the private module whether analytics runs
 * on this instance for this person; only when the answer is `on` is the SDK
 * chunk imported. Anywhere it is not offered (a self-installed instance, an
 * instance with `DO_NOT_TRACK`, an OSS build with no private module, a fault)
 * the one config read is the only request, nothing is imported and `track()`
 * and `page()` do nothing.
 *
 * Who is measured: the signed-in operator app only. The setup and sign-in
 * pages, public chat links, shared canvases and a client's Workspace session
 * send nothing, and the recording is switched off while one is on screen.
 *
 * Staying current: while on, the relay ticket lives 15 minutes, so the
 * config is read again before it ends and on every return to the tab. A read
 * that answers off (or fails) stops everything: the SDK resets its identity,
 * stops recording and clears what it kept, and nothing reads the config again
 * until the next page load or sign-in (`renews()`). Sign-out stops it too.
 *
 * The page view of the screen on show when the SDK arrives was raised before
 * it existed; the latest one is kept and `start()` sends it once.
 *
 * The relay answers 200 `{}` with `x-analytics-relay: off` when it refuses
 * because analytics is off. The pinned SDK shows page code no response
 * header and no 2xx body, so the facade cannot see that answer through the
 * SDK's traffic; it learns of it from its own next config read, at most
 * `RENEW_MS` later. The relay forwards nothing in the meantime.
 */
import api from '../api'
import { clean, isListed } from './analyticsEvents'

export const CONFIG_PATH = '/api/enterprise/assistant/analytics'
export const OFF_HEADER = 'x-analytics-relay'
export const RENEW_MS = 10 * 60 * 1000

/** Route names the facade never reports or records, whoever is signed in. */
export const UNMEASURED_ROUTES = Object.freeze(['Setup', 'Login', 'PublicChat', 'shared-canvas', 'TermsAcceptance', 'MobileAdmin'])
const WORKSPACE_ROUTE = /^Workspace/

const deps = {
  readConfig: () => api.get(CONFIG_PATH),
  loadSdk: () => import('./productAnalyticsSdk.js'),
  win: typeof window !== 'undefined' ? window : null,
  setTimer: (fn, ms) => setTimeout(fn, ms),
  clearTimer: (t) => clearTimeout(t),
}

const state = {
  sdk: null,          // the chunk's handle, while running
  config: null,       // the last `on` answer
  view: { offered: false, on: false },
  starting: null,     // the in-flight start, so overlapping calls share one read
  timer: null,
  template: '/',      // the current route's template, never its real path
  measured: false,    // is the current screen one that may be reported and recorded
  generation: 0,      // bumped by stop(), so a start that loses the race does nothing
  pending: null,      // the page view raised before the SDK loaded (the latest only)
}

/** For tests only: swap the collaborators and forget every state. */
export function _configure(overrides = {}) {
  Object.assign(deps, overrides)
  stopNow()
  state.view = { offered: false, on: false }
  state.template = '/'
  state.measured = false
  state.pending = null
}

export function isRunning() {
  return !!state.sdk
}

/**
 * May the config be read again without a page load or sign-in (a return to
 * the tab)? Only while analytics is on: an off answer is not asked again.
 */
export function renews() {
  return state.view.on
}

/** What the private module last answered: `{offered, on}`. */
export function view() {
  return { ...state.view }
}

function where() {
  return {
    active: () => !!state.sdk && state.measured,
    now: () => ({ origin: deps.win?.location?.origin || '', template: state.template }),
  }
}

function readView(response) {
  const data = response?.data
  const off = String(response?.headers?.[OFF_HEADER] || '').toLowerCase() === 'off'
  if (off || !data || typeof data !== 'object') return { offered: false, on: false }
  const on = data.on === true && typeof data.key === 'string' && !!data.key
    && typeof data.relay?.path === 'string' && data.relay.path.startsWith('/api/')
    && typeof data.person === 'string' && typeof data.instance === 'string'
  return { offered: data.offered === true, on, data }
}

function schedule() {
  if (state.timer) deps.clearTimer(state.timer)
  state.timer = deps.setTimer(() => { state.timer = null; start() }, RENEW_MS)
}

/**
 * Read the config and act on it: start, re-point, or stop. Safe to call
 * often; overlapping calls share one read. Never throws.
 */
export function start() {
  if (state.starting) return state.starting
  const generation = state.generation
  state.starting = (async () => {
    let answer
    try {
      answer = readView(await deps.readConfig())
    } catch {
      answer = { offered: false, on: false }
    }
    if (generation !== state.generation) return false
    state.view = { offered: answer.offered, on: answer.on }
    if (!answer.on) {
      stopNow()
      return false
    }
    try {
      if (state.sdk && state.config?.key === answer.data.key && state.config?.person === answer.data.person) {
        state.sdk.repoint(answer.data.relay.path)
      } else {
        if (state.sdk) stopNow()
        const chunk = await deps.loadSdk()
        if (generation !== state.generation) return false
        state.sdk = chunk.start(answer.data, where())
        state.sdk.record(state.measured)
      }
      state.config = answer.data
      schedule()
      const pending = state.pending
      state.pending = null
      if (pending && state.measured) track('$pageview', pending)
      return true
    } catch {
      // A chunk that will not load (a stale deploy, a blocker) leaves the page as it was.
      stopNow()
      state.view = { offered: answer.offered, on: false }
      return false
    }
  })().finally(() => { state.starting = null })
  return state.starting
}

function stopNow() {
  state.generation += 1
  if (state.timer) deps.clearTimer(state.timer)
  state.timer = null
  const sdk = state.sdk
  state.sdk = null
  state.config = null
  if (sdk) {
    try { sdk.stop() } catch { /* already stopped */ }
  }
}

/** Sign-out, or anything else that ends this person's measuring. */
export function stop() {
  stopNow()
  state.view = { offered: state.view.offered, on: false }
}

/**
 * Report one listed action. Unlisted names, properties and values are dropped
 * by the registry; nothing happens unless analytics runs and the current
 * screen is measured.
 */
export function track(name, props = {}) {
  if (!state.sdk || !state.measured || !isListed(name)) return false
  const cleaned = clean(name, props)
  if (!cleaned) return false
  try {
    state.sdk.capture(name, cleaned)
    return true
  } catch {
    return false
  }
}

/** Is this route one the facade may report and record? */
export function isMeasured(route, { platformSession = false } = {}) {
  const name = typeof route?.name === 'string' ? route.name : ''
  if (!name || UNMEASURED_ROUTES.includes(name)) return false
  if (WORKSPACE_ROUTE.test(name)) return !!platformSession
  return route?.meta?.requiresAuth === true
}

/** The route's template (`/agents/:name`), never the path that was visited. */
export function templateOf(route) {
  const matched = Array.isArray(route?.matched) ? route.matched : []
  const last = matched[matched.length - 1]
  return typeof last?.path === 'string' && last.path.startsWith('/') ? last.path : '/'
}

/**
 * One completed navigation: remember the template, switch recording to match
 * the screen, and send the page view when the screen is measured.
 */
export function page(route, options = {}) {
  state.template = templateOf(route)
  const measured = isMeasured(route, options)
  const changed = measured !== state.measured
  state.measured = measured
  const tab = typeof route?.query?.tab === 'string' ? route.query.tab : undefined
  const view = measured ? { screen: route.name, tab } : null
  if (!state.sdk) {
    // Kept for start(): the latest screen only, sent once when the SDK arrives.
    state.pending = view
    return false
  }
  state.pending = null
  if (changed) {
    try { state.sdk.record(measured) } catch { /* recording is best effort */ }
  }
  if (!view) return false
  return track('$pageview', view)
}

/** A file's kind for `file_opened`, from its MIME type only: never its name. */
export function fileKind(mime) {
  const type = typeof mime === 'string' ? mime.toLowerCase().split(';')[0].trim() : ''
  if (type.startsWith('image/')) return 'image'
  if (type === 'application/pdf') return 'pdf'
  if (type.startsWith('text/') || /^application\/(json|x?yaml|xml|javascript|x-sh)$/.test(type)) return 'text'
  return 'other'
}
