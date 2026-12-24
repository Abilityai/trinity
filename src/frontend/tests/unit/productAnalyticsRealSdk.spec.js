// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — the `$` property allowlist, pinned against the real SDK.
 *
 * The pinned SDK build the app bundles runs here in jsdom with `fetch`
 * stubbed (nothing leaves the test process). A scenario drives what the app
 * turns on: identify, a page view, autocaptured clicks, a rage click, the
 * heatmap flush and a recording. Every `$` key the SDK hands to `before_send`
 * must be classified in `analyticsEvents.js`, kept (`SDK_PROPERTIES`) or
 * dropped (`SDK_DROPPED`): an unclassified key fails, so a version bump that
 * adds one forces a review. The bodies that were sent are then opened and
 * checked: only kept keys, none of the keys that carry a host, the relay
 * ticket only in the request path, and the two relay paths only.
 */
import { describe, it, expect, vi, beforeAll } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { gunzipSync, strFromU8, strToU8 } from 'fflate'

// The SDK takes `window.fetch` once, when its module is evaluated.
const requests = vi.hoisted(() => {
  const seen = []
  const fake = async (url, init) => {
    seen.push({ url: String(url), body: init?.body })
    return new Response('{"status":"Ok"}', { status: 200, headers: { 'content-type': 'application/json' } })
  }
  globalThis.fetch = fake
  if (typeof window !== 'undefined') window.fetch = fake
  return seen
})

import { start, _client, forget, PLACEHOLDER_ORIGIN } from '../../src/utils/productAnalyticsSdk'
import { SDK_PROPERTIES, SDK_DROPPED } from '../../src/utils/analyticsEvents'

// A recognisable fake ticket: `<user>.<expiry>.<64 hex>`.
const TICKET = `4242.9999999999.${'a'.repeat(64)}`
const RELAY = `/api/enterprise/assistant/analytics/relay/${TICKET}`
const HOST_KEYS = ['$host', '$session_entry_host', '$lib_custom_api_host', '$snapshot_host']
const BAGS = ['properties', '$set', '$set_once']
const WAIT = { timeout: 30000, interval: 50 }

function bodyText(body) {
  if (body == null) return ''
  const bytes = typeof body === 'string' ? strToU8(body) : body instanceof Uint8Array ? body : new Uint8Array(body)
  let text
  try { text = strFromU8(gunzipSync(bytes)) } catch { text = strFromU8(bytes) }
  return text.startsWith('data=') ? decodeURIComponent(text.slice(5)) : text
}

// A recording's compressed parts are gzip in latin-1 strings: open every one.
function opened(node, depth = 0) {
  if (depth > 60) return node
  if (typeof node === 'string' && node.length > 10 && node.charCodeAt(0) === 0x1f && node.charCodeAt(1) === 0x8b) {
    try { return opened(JSON.parse(strFromU8(gunzipSync(strToU8(node, true)))), depth + 1) } catch { return node }
  }
  if (Array.isArray(node)) return node.map((n) => opened(n, depth + 1))
  if (node && typeof node === 'object') return Object.fromEntries(Object.entries(node).map(([k, v]) => [k, opened(v, depth + 1)]))
  return node
}

function sentEvents() {
  const out = []
  for (const r of requests) {
    let parsed
    try { parsed = JSON.parse(bodyText(r.body)) } catch { continue }
    for (const e of Array.isArray(parsed) ? parsed : (parsed.batch || [parsed])) if (e && typeof e === 'object') out.push(opened(e))
  }
  return out
}

const dollarKeys = (events) => {
  const keys = new Set()
  for (const e of events) for (const bag of BAGS) for (const k of Object.keys(e[bag] || {})) if (k.startsWith('$')) keys.add(k)
  return keys
}

const handed = []
let sent = []
beforeAll(async () => {
  window.history.pushState({}, '', '/agents/x?tab=files')
  document.body.innerHTML = '<main><button id="b" title="SECRET_TITLE" aria-label="SECRET_ARIA" alt="SECRET_ALT">x</button>' +
    '<input id="i" placeholder="SECRET_PLACEHOLDER"><a id="l" href="/agents/y">y</a>' +
    '<a id="far" href="https://elsewhere.example/p?q=1">z</a></main>'
  document.addEventListener('click', (e) => e.preventDefault())
  const sdk = start(
    { key: 'test_key_1872', person: 'a-0123456789abcdef0123456789abcdef', instance: 'inst-1', relay: { path: RELAY } },
    { active: () => true, now: () => ({ origin: window.location.origin, template: '/agents/:name' }) },
  )
  const client = _client()
  const appHook = client.config.before_send
  client.set_config({ before_send: (event) => {
    handed.push(JSON.parse(JSON.stringify(event)))
    return appHook(event)
  } })
  // A second identify after a reset, so the `$identify` event and its person bags are handed over too.
  client.reset()
  client.identify('a-fedcba9876543210fedcba9876543210')
  sdk.capture('$pageview', { screen: 'AgentDetail' })
  sdk.record(true)
  await vi.waitFor(() => expect(client.sessionRecordingStarted()).toBe(true), WAIT)
  const button = document.getElementById('b')
  for (let i = 0; i < 4; i++) button.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 3, clientY: 4 }))
  document.getElementById('l').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 5, clientY: 6 }))
  sdk.capture('chat_sent', { surface: 'agent' })
  await vi.waitFor(() => {
    const names = new Set(sentEvents().map((e) => e.event))
    for (const name of ['$identify', '$pageview', '$autocapture', '$rageclick', 'chat_sent', '$snapshot', '$$heatmap']) expect(names, name).toContain(name)
  }, WAIT)
  sent = sentEvents()
}, 70000)

describe('the real SDK against the `$` allowlist', () => {
  it('the instance host leaves nowhere: $current_url, heatmap keys and recorded links carry the placeholder origin', () => {
    const host = window.location.host
    const all = JSON.stringify(sent)
    expect(all.includes(host), `the instance host ${host} was sent`).toBe(false)
    const urls = sent.map((e) => e.properties?.$current_url).filter(Boolean)
    expect(urls.length, 'no $current_url sent: the test would prove nothing').toBeGreaterThan(0)
    for (const u of urls) expect(u).toBe(`${PLACEHOLDER_ORIGIN}/agents/:name`)
    const heat = sent.filter((e) => e.event === '$$heatmap').flatMap((e) => Object.keys(e.properties?.$heatmap_data || {}))
    expect(heat.length, 'no heatmap key sent').toBeGreaterThan(0)
    for (const k of heat) expect(k).toBe(`${PLACEHOLDER_ORIGIN}/agents/:name`)
    const hrefs = []
    const walk = (n) => {
      if (Array.isArray(n)) n.forEach(walk)
      else if (n && typeof n === 'object') for (const [k, v] of Object.entries(n)) (k === 'href' && typeof v === 'string') ? hrefs.push(v) : walk(v)
    }
    walk(sent.filter((e) => e.event === '$snapshot'))
    expect(hrefs.length, 'no recorded href: the test would prove nothing').toBeGreaterThan(0)
    for (const h of hrefs.filter((x) => !/^\*+$/.test(x))) expect([`${PLACEHOLDER_ORIGIN}/agents/:name`, '/agents/:name', 'https://elsewhere.example']).toContain(h)
    expect(hrefs.some((h) => h.startsWith(PLACEHOLDER_ORIGIN)), 'the meta event href was not rewritten').toBe(true)
  })

  it('attribute masking on the pinned library covers title, aria-label, alt and placeholder', () => {
    const snaps = JSON.stringify(sent.filter((e) => e.event === '$snapshot'))
    expect(snaps.includes('"tagName":"button"'), 'the button was not recorded: the test would prove nothing').toBe(true)
    const all = JSON.stringify(sent)
    for (const secret of ['SECRET_TITLE', 'SECRET_ARIA', 'SECRET_ALT', 'SECRET_PLACEHOLDER']) expect(all.includes(secret), secret).toBe(false)
  })

  it('a recording carries only the listed rrweb types: no plugin event, no unlisted custom tag', () => {
    const types = new Set()
    for (const e of sent.filter((x) => x.event === '$snapshot')) {
      for (const item of e.properties.$snapshot_data || []) {
        types.add(item.type)
        if (item.type === 5) expect(['$pageview']).toContain(item.data?.tag)
      }
    }
    expect(types.size).toBeGreaterThan(0)
    for (const t of types) expect([2, 3, 4, 5]).toContain(t)
  })

  it('the installed SDK is the exact version package.json pins', () => {
    // vitest runs from src/frontend (the config's root).
    const pkg = JSON.parse(readFileSync(resolve(process.cwd(), 'package.json'), 'utf8'))
    const installed = JSON.parse(readFileSync(resolve(process.cwd(), 'node_modules/posthog-js/package.json'), 'utf8')).version
    expect(pkg.dependencies['posthog-js']).toMatch(/^\d+\.\d+\.\d+$/)
    expect(installed).toBe(pkg.dependencies['posthog-js'])
  })

  it('every `$` key the SDK hands to before_send is classified, kept or dropped', () => {
    const keys = dollarKeys(handed)
    expect(keys.size).toBeGreaterThan(20)
    const unclassified = [...keys].filter((k) => !SDK_PROPERTIES.includes(k) && !SDK_DROPPED.includes(k)).sort()
    expect(unclassified, 'classify each in analyticsEvents.js').toEqual([])
  })

  it('what was sent carries kept `$` keys only, and every bag of person properties is empty', () => {
    expect(sent.length).toBeGreaterThan(0)
    const leaked = [...dollarKeys(sent)].filter((k) => !SDK_PROPERTIES.includes(k)).sort()
    expect(leaked).toEqual([])
    for (const e of sent) for (const bag of ['$set', '$set_once']) expect(Object.keys(e[bag] || {}), `${e.event}.${bag}`).toEqual([])
  })

  it('the four keys that carry a host were handed over and none was sent', () => {
    const handedKeys = dollarKeys(handed)
    for (const key of HOST_KEYS) expect(handedKeys, `${key} not seen: the test would prove nothing`).toContain(key)
    const sentKeys = dollarKeys(sent)
    for (const key of HOST_KEYS) expect(sentKeys.has(key), key).toBe(false)
  })

  it('the ticket appears only in the request path: no body, no query, no browser storage', () => {
    for (const r of requests) {
      const url = new URL(r.url)
      expect(url.search.includes(TICKET), r.url).toBe(false)
      const text = bodyText(r.body)
      const at = text.indexOf(TICKET)
      expect(at, `body of ${url.pathname}: ${text.slice(Math.max(0, at - 300), at + 100)}`).toBe(-1)
    }
    for (const store of [window.localStorage, window.sessionStorage]) {
      for (let i = 0; i < store.length; i++) {
        const key = store.key(i)
        expect(`${key}=${store.getItem(key)}`.includes(TICKET), key).toBe(false)
      }
    }
    expect(document.cookie.includes(TICKET)).toBe(false)
  })

  it('every request goes to this origin, through the relay, on `e/` or `s/` only', () => {
    expect(requests.length).toBeGreaterThan(0)
    const paths = new Set()
    for (const r of requests) {
      const url = new URL(r.url)
      expect(url.origin).toBe(window.location.origin)
      expect(url.pathname.startsWith(`${RELAY}/`), url.pathname).toBe(true)
      paths.add(url.pathname.slice(RELAY.length + 1))
    }
    expect([...paths].sort()).toEqual(['e/', 's/'])
  })
})

// Last in the file: it ends the SDK the scenario above started (C7).
describe('forget() after a withdrawal, on the real SDK', () => {
  const kept = () => {
    const names = []
    for (const store of [window.localStorage, window.sessionStorage]) {
      for (let i = 0; i < store.length; i++) names.push(store.key(i))
    }
    return names.filter((n) => n.startsWith('ph_') || n.startsWith('__ph'))
  }

  it('leaves no SDK key in either storage, no SDK cookie and no pinned remote config', async () => {
    expect(kept().length, 'the SDK kept something: the test would prove nothing').toBeGreaterThan(0)
    document.cookie = 'ph_test_key_1872_posthog=x; path=/'
    forget('test_key_1872')
    expect(_client()).toBeNull()
    // Two flush intervals: no timer of the stopped SDK writes its storage back.
    await new Promise((r) => setTimeout(r, 7000))
    expect(kept()).toEqual([])
    expect(document.cookie.includes('ph_')).toBe(false)
    expect(window._POSTHOG_REMOTE_CONFIG?.test_key_1872).toBeUndefined()
  }, 20000)

  it('sends nothing after forget()', async () => {
    const before = requests.length
    document.getElementById('b').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    await new Promise((r) => setTimeout(r, 4000))
    expect(requests.slice(before).map((r) => `${new URL(r.url).pathname.slice(-3)} ${bodyText(r.body).slice(0, 300)}`)).toEqual([])
  }, 15000)
})
