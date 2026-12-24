/**
 * Product analytics: the SDK chunk (trinity-enterprise#1872).
 *
 * Imported only by `productAnalytics.js`, and only after the private module's
 * config read answered `on`. Everywhere else this chunk is never requested.
 *
 * Every capture option is written here, so nothing the vendor's project
 * settings say can switch a capture on: remote config is preloaded from this
 * file (never fetched), and flags, surveys, tours, conversations, web
 * experiments, console logs, network capture, performance, exceptions, dead
 * clicks and external scripts are all off. Recording and heatmaps are on, with
 * four layers of masking:
 *   1. every text node and every input is masked, with a fixed-length mask;
 *   2. element attributes are masked, for autocapture and for the recording;
 *   3. `[data-analytics-block]` subtrees, images, canvas, media and frames are
 *      not serialised at all;
 *   4. `before_send` drops anything not in `analyticsEvents.js`, rewrites
 *      every URL, path, referrer and recorded `href` to the route template
 *      under a fixed placeholder origin (the instance's own host never
 *      leaves), keeps only the listed recording event types, and cuts every
 *      clicked element down to its tag and position.
 *
 * The pinned SDK sends to two paths only, `e/` (events and heatmaps) and
 * `s/` (recordings), both through the instance's own relay. Its one worker
 * (canvas capture, from a `blob:` URL) is never started: canvas capture is off,
 * and the served CSP allows no `blob:` worker.
 */
import { PostHog } from 'posthog-js/dist/module.full.no-external'
import { admit } from './analyticsEvents'

export const BLOCK_SELECTOR =
  '[data-analytics-block], img, picture, svg image, canvas, video, audio, iframe, embed, object, input[type=file]'
export const MASK = '*****'
const URL_KEY = /(url|pathname|referrer|referring_domain|href)$/i
/**
 * What stands for this instance's origin in everything that leaves: a fixed
 * name under the reserved `.invalid` top-level domain, so `$current_url`, the
 * heatmap keys and recorded links never name the real host (review 4).
 */
export const PLACEHOLDER_ORIGIN = 'https://instance.trinity.invalid'
const PLACEHOLDER_HOST = new URL(PLACEHOLDER_ORIGIN).host

/** The remote config this chunk gives itself instead of fetching one. */
export function pinnedRemoteConfig() {
  return {
    sessionRecording: {
      endpoint: '/s/',
      consoleLogRecordingEnabled: false,
      networkPayloadCapture: null,
      canvasRecording: { enabled: false },
      sampleRate: null,
      minimumDurationMilliseconds: 0,
      linkedFlag: null,
      urlTriggers: [],
      urlBlocklist: [],
      eventTriggers: [],
    },
    heatmaps: true,
    // Without an answer here the SDK keeps autocapture off for good; it is on,
    // and what it sends is cut down by `rewriteElements` below.
    autocapture_opt_out: false,
    autocaptureExceptions: false,
    capturePerformance: false,
    captureDeadClicks: false,
    surveys: false,
    productTours: false,
    siteApps: [],
    hasFeatureFlags: false,
    supportedCompression: ['gzip', 'gzip-js'],
  }
}

/**
 * Rewrite one URL-ish value to what may leave: a same-origin URL becomes the
 * placeholder origin plus the route template, a path becomes the template,
 * this instance's bare host becomes the placeholder host, anything from
 * elsewhere keeps its origin only.
 */
export function rewriteUrl(value, here) {
  if (typeof value !== 'string' || !value) return value
  if (value === '$direct') return value
  if (value.startsWith('/')) return here.template
  try {
    const url = new URL(value)
    if (url.origin === here.origin) return PLACEHOLDER_ORIGIN + here.template
    return url.origin
  } catch {
    // A bare domain (`$referring_domain`) or something unparseable.
    let own = ''
    try { own = new URL(here.origin).host } catch { /* no origin known */ }
    if (own && value.toLowerCase() === own.toLowerCase()) return PLACEHOLDER_HOST
    return /^[A-Za-z0-9.-]+(:\d+)?$/.test(value) ? value : MASK
  }
}

function rewriteBag(bag, here) {
  if (!bag || typeof bag !== 'object') return bag
  for (const key of Object.keys(bag)) {
    if (URL_KEY.test(key)) bag[key] = rewriteUrl(bag[key], here)
    else if (key === '$title') delete bag[key]
  }
  return bag
}

/** Every `href` anywhere inside a recorded payload, rewritten in place. */
function rewriteHrefs(node, here, depth = 0) {
  if (!node || typeof node !== 'object' || depth > 200) return
  if (Array.isArray(node)) {
    for (const item of node) rewriteHrefs(item, here, depth + 1)
    return
  }
  for (const key of Object.keys(node)) {
    const value = node[key]
    if (key === 'href' && typeof value === 'string') node[key] = rewriteUrl(value, here)
    else if (value && typeof value === 'object') rewriteHrefs(value, here, depth + 1)
  }
}

/**
 * What a recording may hold, as a list of what is KEPT (review 5): the rrweb
 * full snapshot (2), incremental snapshots (3), the meta event (4, its href
 * rewritten below) and, of the recorder's custom events (5), only the tags in
 * `RECORDING_TAGS`. Everything else is removed: plugin events (6, console and
 * network plugins), the load markers (0, 1), any type a later recorder adds,
 * and anything not shaped as an event. `$posthog_config` and
 * `$session_options` carry the SDK's whole config, the relay address with its
 * ticket among it (trinity-enterprise#1872).
 */
export const RECORDING_TYPES = Object.freeze([2, 3, 4, 5])
export const RECORDING_TAGS = Object.freeze(['$pageview'])
const CUSTOM_EVENT = 5

function keepRecorded(item) {
  if (!item || typeof item !== 'object' || !RECORDING_TYPES.includes(item.type)) return false
  return item.type !== CUSTOM_EVENT || RECORDING_TAGS.includes(item.data?.tag)
}

/** What may leave of one clicked element: its tag and its position, nothing else. */
function bareElement(el) {
  const tag = el && typeof el.tag_name === 'string' && /^[a-z][a-z0-9-]*$/i.test(el.tag_name)
    ? el.tag_name.toLowerCase() : ''
  const position = (n) => (Number.isInteger(n) && n >= 0 ? n : 0)
  return { tag_name: tag, nth_child: position(el?.nth_child), nth_of_type: position(el?.nth_of_type) }
}

function chainOf(elements) {
  return elements.map((el) => `${el.tag_name}:nth-child="${el.nth_child}"nth-of-type="${el.nth_of_type}"`).join(';')
}

/**
 * Read the SDK's chain string (`tag.class:key="value"…;…`) back to bare
 * elements. Quoted values may hold any character, so it is scanned, not split.
 * Anything it cannot read throws, and the event is dropped.
 */
function elementsOfChain(chain) {
  const out = []
  const head = /([A-Za-z][A-Za-z0-9-]*)?[^:;"]*/y
  const pair = /([^=";]*)="((?:[^"\\]|\\.)*)"/y
  let i = 0
  while (i < chain.length) {
    head.lastIndex = i
    const h = head.exec(chain)
    i = head.lastIndex
    const el = { tag_name: h[1] || '' }
    if (chain[i] === ':') {
      i += 1
      pair.lastIndex = i
      for (let p = pair.exec(chain); p && p[0]; p = pair.exec(chain)) {
        if (p[1] === 'nth-child') el.nth_child = Number(p[2])
        else if (p[1] === 'nth-of-type') el.nth_of_type = Number(p[2])
        i = pair.lastIndex
      }
    }
    out.push(bareElement(el))
    if (chain[i] === ';') i += 1
    else if (i < chain.length) throw new Error('unreadable element chain')
  }
  return out
}

/**
 * Autocapture and rage clicks: every clicked element keeps its tag and
 * position only. No attribute (`attr__*`, id, class, aria-label, name), no
 * href and no text survives, in `$elements` or in `$elements_chain`.
 */
function rewriteElements(props) {
  let bare = null
  if (Array.isArray(props.$elements)) {
    bare = props.$elements.map(bareElement)
    props.$elements = bare
  }
  if (typeof props.$elements_chain === 'string') {
    props.$elements_chain = chainOf(bare || elementsOfChain(props.$elements_chain))
  }
  delete props.$el_text
  // CSS selectors of matched elements name ids and classes too.
  delete props.$element_selectors
}

/**
 * The `before_send` hook: the registry gate, then the URL rewrite. Any error
 * drops the event; nothing half-cleaned is sent.
 */
export function makeBeforeSend(where) {
  return function beforeSend(event) {
    try {
      if (!where.active()) return null
      const out = admit(event)
      if (!out) return null
      const here = where.now()
      rewriteBag(out.properties, here)
      rewriteBag(out.$set, here)
      rewriteBag(out.$set_once, here)
      rewriteElements(out.properties)
      if (out.properties.$heatmap_data && typeof out.properties.$heatmap_data === 'object') {
        const data = {}
        for (const [url, points] of Object.entries(out.properties.$heatmap_data)) {
          const key = rewriteUrl(url, here)
          data[key] = (data[key] || []).concat(points)
        }
        out.properties.$heatmap_data = data
      }
      if (out.event === '$snapshot') {
        // A recording body in any other shape cannot be filtered: drop it.
        if (!Array.isArray(out.properties.$snapshot_data)) return null
        out.properties.$snapshot_data = out.properties.$snapshot_data.filter(keepRecorded)
        rewriteHrefs(out.properties.$snapshot_data, here)
      }
      return out
    } catch {
      return null
    }
  }
}

/** The whole SDK config. `relay` is an absolute URL on this instance. */
export function buildConfig({ relay, where }) {
  return {
    api_host: relay,
    api_transport: 'fetch',
    persistence: 'localStorage',
    cross_subdomain_cookie: false,
    person_profiles: 'identified_only',
    debug: false,

    // Nothing loaded from elsewhere and nothing asked of the vendor at start.
    disable_external_dependency_loading: true,
    opt_in_site_apps: false,
    advanced_disable_flags: true,
    advanced_disable_decide: true,
    advanced_disable_feature_flags: true,
    advanced_disable_feature_flags_on_first_load: true,
    advanced_disable_toolbar_metrics: true,
    disable_surveys: true,
    disable_surveys_automatic_display: true,
    disable_product_tours: true,
    disable_conversations: true,
    disable_web_experiments: true,

    // What is captured.
    capture_pageview: false,
    capture_pageleave: false,
    autocapture: { capture_copied_text: false },
    rageclick: true,
    capture_heatmaps: true,
    capture_dead_clicks: false,
    capture_exceptions: false,
    capture_performance: false,
    capture_webmcp: false,
    enable_recording_console_log: false,
    save_campaign_params: false,
    custom_campaign_params: [],
    disable_scroll_properties: true,
    mask_all_text: true,
    mask_all_element_attributes: true,
    mask_personal_data_properties: true,
    property_denylist: [],

    // Recording starts off; the facade switches it on for operator screens only.
    disable_session_recording: true,
    session_recording: {
      maskAllInputs: true,
      maskInputOptions: { password: true, email: true, text: true, textarea: true, search: true, tel: true, url: true, number: true, select: true },
      maskInputFn: () => MASK,
      maskTextSelector: '*',
      maskTextFn: () => MASK,
      maskAllElementAttributes: true,
      blockSelector: BLOCK_SELECTOR,
      recordHeaders: false,
      recordBody: false,
      captureCanvas: { recordCanvas: false },
      collectFonts: false,
      recordCrossOriginIframes: false,
      captureJsonLd: false,
      compress_events: true,
    },

    get_current_url: () => PLACEHOLDER_ORIGIN + where.now().template,
    before_send: makeBeforeSend(where),
  }
}

let client = null

/**
 * Start (or re-point) the SDK. `config` is the private module's answer;
 * `where` gives the current route template and whether this screen may be
 * recorded. Returns the handle the facade drives.
 */
export function start(config, where, win = window) {
  const relay = win.location.origin + config.relay.path
  win._POSTHOG_REMOTE_CONFIG = { ...(win._POSTHOG_REMOTE_CONFIG || {}), [config.key]: { config: pinnedRemoteConfig() } }
  const options = buildConfig({ relay, where })
  if (!client) {
    client = new PostHog()
    client.init(config.key, options)
  } else {
    client.set_config({ api_host: relay })
  }
  client.identify(config.person)
  client.register({ instance_id: config.instance })
  return handle
}

const handle = {
  /** A new ticket: the relay address changes, nothing else. */
  repoint(relayPath, win = window) {
    client?.set_config({ api_host: win.location.origin + relayPath })
  },
  capture(name, props) {
    client?.capture(name, props)
  },
  /** Recording follows the screen: on for operator screens, off elsewhere. */
  record(on) {
    if (!client) return
    if (on) client.startSessionRecording()
    else client.stopSessionRecording()
  },
  stop() {
    if (!client) return
    try {
      client.stopSessionRecording()
      client.reset(true)
    } finally {
      client.set_config({ disable_session_recording: true })
    }
  },
}

// What the pinned SDK keeps in this browser, by name: its persistence
// (`ph_<key>_posthog`), its opt-in/out flag (`__ph_opt_in_out_<key>`), the
// window and session ids and the recording buffer all start with one of these.
const STORAGE_PREFIXES = Object.freeze(['ph_', '__ph'])

/**
 * The person withdrew (trinity-enterprise#1872): stop the SDK, opt it out,
 * drop its identity, and delete what it kept in this browser — both
 * storages, its cookies and the pinned remote config. Never throws.
 */
export function forget(key, win = window) {
  try {
    if (client) {
      // The opt-out is kept in the SDK's own storage, which is deleted
      // below, so the stopped instance (its page listeners stay attached)
      // must also drop everything itself.
      client.set_config({
        before_send: () => null, autocapture: false, capture_pageview: false,
        capture_pageleave: false, rageclick: false, capture_dead_clicks: false,
        capture_heatmaps: false, disable_session_recording: true,
      })
      client.stopSessionRecording()
      client.opt_out_capturing()
      client.reset(true)
    }
  } catch { /* already stopped */ }
  client = null
  for (const store of [win.localStorage, win.sessionStorage]) {
    try {
      const names = []
      for (let i = 0; i < store.length; i++) names.push(store.key(i))
      for (const name of names) if (name && STORAGE_PREFIXES.some((p) => name.startsWith(p))) store.removeItem(name)
    } catch { /* storage unavailable */ }
  }
  try {
    for (const part of (win.document?.cookie || '').split(';')) {
      const name = part.split('=')[0].trim()
      if (name && STORAGE_PREFIXES.some((p) => name.startsWith(p))) {
        win.document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`
      }
    }
  } catch { /* no cookies */ }
  try { if (win._POSTHOG_REMOTE_CONFIG && key) delete win._POSTHOG_REMOTE_CONFIG[key] } catch { /* none */ }
}

export function _client() {
  return client
}

export function _forgetClient() {
  client = null
}
