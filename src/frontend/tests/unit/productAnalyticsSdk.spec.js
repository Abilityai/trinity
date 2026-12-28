// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — the SDK chunk: the pinned config, before_send,
 * and what the real pinned SDK actually requests.
 *
 * The last block runs the real posthog-js build the app bundles, in jsdom,
 * with fetch stubbed: it proves the SDK sends to the relay only, on the two
 * paths the private relay forwards (`e/`, `s/`), and asks the vendor for no
 * remote config, flags or anything else.
 */
import { describe, it, expect, vi, beforeAll } from 'vitest'

// The SDK takes `window.fetch` once, when its module is evaluated, so the
// recording stub is installed before any import below.
const requests = vi.hoisted(() => {
  const seen = []
  const fake = async (url, init) => {
    seen.push({ url: String(url), method: init?.method || 'GET', body: init?.body })
    return new Response('{"status":"Ok"}', { status: 200, headers: { 'content-type': 'application/json' } })
  }
  globalThis.fetch = fake
  if (typeof window !== 'undefined') window.fetch = fake
  return seen
})
import { gunzipSync, strFromU8 } from 'fflate'
import { PostHog } from 'posthog-js/dist/module.full.no-external'
import {
  BLOCK_SELECTOR, MASK, PLACEHOLDER_ORIGIN, RECORDING_TYPES, buildConfig, makeBeforeSend, pinnedRemoteConfig, rewriteUrl, start, _client,
} from '../../src/utils/productAnalyticsSdk'

const here = { origin: 'https://inst.example.org', template: '/agents/:name' }
const where = { active: () => true, now: () => here }

describe('the pinned config', () => {
  const cfg = buildConfig({ relay: 'https://inst.example.org/api/enterprise/assistant/analytics/relay/T', where })

  it('pins every capture option, so no project setting can switch one on', () => {
    const { before_send, get_current_url, session_recording, ...rest } = cfg
    expect(rest).toMatchInlineSnapshot(`
      {
        "advanced_disable_decide": true,
        "advanced_disable_feature_flags": true,
        "advanced_disable_feature_flags_on_first_load": true,
        "advanced_disable_flags": true,
        "advanced_disable_toolbar_metrics": true,
        "api_host": "https://inst.example.org/api/enterprise/assistant/analytics/relay/T",
        "api_transport": "fetch",
        "autocapture": {
          "capture_copied_text": false,
        },
        "capture_dead_clicks": false,
        "capture_exceptions": false,
        "capture_heatmaps": true,
        "capture_pageleave": false,
        "capture_pageview": false,
        "capture_performance": false,
        "capture_webmcp": false,
        "cross_subdomain_cookie": false,
        "custom_campaign_params": [],
        "debug": false,
        "disable_conversations": true,
        "disable_external_dependency_loading": true,
        "disable_product_tours": true,
        "disable_scroll_properties": true,
        "disable_session_recording": true,
        "disable_surveys": true,
        "disable_surveys_automatic_display": true,
        "disable_web_experiments": true,
        "enable_recording_console_log": false,
        "mask_all_element_attributes": true,
        "mask_all_text": true,
        "mask_personal_data_properties": true,
        "opt_in_site_apps": false,
        "persistence": "localStorage",
        "person_profiles": "identified_only",
        "property_denylist": [],
        "rageclick": true,
        "save_campaign_params": false,
      }
    `)
    expect(typeof before_send).toBe('function')
    expect(get_current_url()).toBe(`${PLACEHOLDER_ORIGIN}/agents/:name`)
  })

  it('masks every input and text node, blocks the sensitive subtrees, captures no canvas, network or fonts', () => {
    const r = cfg.session_recording
    expect(r.maskAllInputs).toBe(true)
    expect(r.maskTextSelector).toBe('*')
    expect(r.maskTextFn('Secret text of any length')).toBe(MASK)
    expect(r.maskInputFn('hunter2')).toBe(MASK)
    expect(r.maskAllElementAttributes).toBe(true)
    expect(r.blockSelector).toBe(BLOCK_SELECTOR)
    for (const s of ['[data-analytics-block]', 'img', 'canvas', 'video', 'iframe', 'embed', 'object', 'input[type=file]'])
      expect(BLOCK_SELECTOR).toContain(s)
    expect(r).toMatchObject({ recordHeaders: false, recordBody: false, captureCanvas: { recordCanvas: false },
      collectFonts: false, recordCrossOriginIframes: false })
  })

  it('preloads its own remote config: recording, heatmaps and autocapture on, everything else off, no flags', () => {
    const rc = pinnedRemoteConfig()
    expect(rc.sessionRecording.endpoint).toBe('/s/')
    expect(rc.sessionRecording.consoleLogRecordingEnabled).toBe(false)
    expect(rc.sessionRecording.canvasRecording).toEqual({ enabled: false })
    expect(rc).toMatchObject({ heatmaps: true, autocapture_opt_out: false, autocaptureExceptions: false, surveys: false, hasFeatureFlags: false, siteApps: [] })
  })
})

describe('before_send', () => {
  const beforeSend = makeBeforeSend(where)

  it('rewrites every kept URL and path to the template; host, referrer and first-touch properties are dropped (ent#1872 allowlist)', () => {
    const out = beforeSend({
      event: '$pageview',
      properties: {
        screen: 'AgentDetail',
        $current_url: 'https://inst.example.org/agents/acme-secret?tab=files#x',
        $pathname: '/agents/acme-secret', $host: 'inst.example.org',
        $referrer: 'https://site.example.com/pricing?email=a@b.c', $referring_domain: 'site.example.com',
        $prev_pageview_pathname: '/agents/other-secret',
        $title: 'acme-secret — Trinity',
      },
      $set_once: { $initial_current_url: 'https://inst.example.org/agents/acme-secret', $initial_pathname: '/agents/acme-secret' },
    })
    expect(out.properties).toEqual({
      screen: 'AgentDetail',
      $current_url: `${PLACEHOLDER_ORIGIN}/agents/:name`, $pathname: '/agents/:name',
      $prev_pageview_pathname: '/agents/:name',
    })
    expect(out.$set_once).toEqual({})
  })

  it('a recording keeps no recorder custom event but the page view: the SDK config with the relay address never leaves (ent#1872)', () => {
    const snap = beforeSend({ event: '$snapshot', properties: { $snapshot_data: [
      { type: 5, data: { tag: '$posthog_config', payload: { config: { api_host: 'https://inst.example.org/relay/TICKETQ7' } } } },
      { type: 5, data: { tag: '$session_options', payload: { api_host: 'TICKETQ7' } } },
      { type: 5, data: { tag: '$pageview', payload: { href: 'https://inst.example.org/agents/acme-secret' } } },
      { type: 3, data: { source: 0 } },
    ] } })
    expect(snap.properties.$snapshot_data.map((d) => d.data.tag || d.type)).toEqual(['$pageview', 3])
    expect(JSON.stringify(snap)).not.toContain('TICKETQ7')
  })

  it('a recording keeps only the listed rrweb types: plugin events and any unlisted type are removed (review 5)', () => {
    expect([...RECORDING_TYPES].sort()).toEqual([2, 3, 4, 5])
    const snap = beforeSend({ event: '$snapshot', properties: { $snapshot_data: [
      { type: 0, data: {} }, { type: 1, data: {} },
      { type: 6, data: { plugin: 'rrweb/console@1', payload: { payload: ['LEAKQ1'] } } },
      { type: 99, data: { x: 'LEAKQ2' } }, { data: { x: 'LEAKQ3' } }, 'LEAKQ4', null,
      { type: 2, data: { node: {} } }, { type: 3, data: { source: 0 } }, { type: 4, data: { width: 1 } },
      { type: 5, data: { tag: '$pageview', payload: {} } },
    ] } })
    expect(snap.properties.$snapshot_data.map((d) => d.type)).toEqual([2, 3, 4, 5])
    expect(JSON.stringify(snap)).not.toMatch(/LEAKQ/)
    expect(beforeSend({ event: '$snapshot', properties: { $snapshot_data: 'LEAKQ5' } })).toBeNull()
  })

  it('rewrites every href inside a recording, at any depth, and the heatmap keys', () => {
    const snap = beforeSend({ event: '$snapshot', properties: { $snapshot_data: [
      { type: 4, data: { href: 'https://inst.example.org/agents/acme-secret', width: 1 } },
      { type: 2, data: { node: { childNodes: [{ attributes: { href: '/agents/acme-secret/files/plan.md' } }] } } },
      { type: 5, data: { tag: '$url_changed', payload: { href: 'https://inst.example.org/agents/acme-secret?x' } } },
    ] } })
    expect(JSON.stringify(snap)).not.toContain('acme-secret')
    const heat = beforeSend({ event: '$$heatmap', properties: { $heatmap_data: {
      'https://inst.example.org/agents/acme-secret': [{ x: 1 }], 'https://inst.example.org/agents/b': [{ x: 2 }] } } })
    expect(heat.properties.$heatmap_data).toEqual({ [`${PLACEHOLDER_ORIGIN}/agents/:name`]: [{ x: 1 }, { x: 2 }] })
    expect(JSON.stringify(snap)).not.toContain('inst.example.org')
  })

  it('keeps tag and position of a chain-only element and drops an unreadable chain', () => {
    const out = beforeSend({ event: '$autocapture', properties: {
      $elements_chain: 'a.c-acme:attr__aria-label="x;y\\"acme"attr_id="acme"href="/agents/acme"nth-child="2"nth-of-type="1"text="acme";div:nth-child="1"nth-of-type="1"',
    } })
    expect(out.properties.$elements_chain).toBe('a:nth-child="2"nth-of-type="1";div:nth-child="1"nth-of-type="1"')
    expect(beforeSend({ event: '$autocapture', properties: { $elements_chain: 'a:attr_id="open' } })).toBeNull()
  })

  it('drops everything while the screen is not measured, and drops on any error', () => {
    expect(makeBeforeSend({ active: () => false, now: () => here })({ event: '$snapshot', properties: {} })).toBeNull()
    expect(makeBeforeSend({ active: () => true, now: () => { throw new Error('x') } })({ event: '$pageview', properties: {} })).toBeNull()
    expect(beforeSend({ event: 'unlisted', properties: {} })).toBeNull()
  })

  it('rewriteUrl: a same-origin URL becomes the template, a foreign one its origin, junk the mask', () => {
    expect(rewriteUrl('https://inst.example.org/x/y?z', here)).toBe(`${PLACEHOLDER_ORIGIN}/agents/:name`)
    expect(rewriteUrl('inst.example.org', here)).toBe(new URL(PLACEHOLDER_ORIGIN).host)
    expect(PLACEHOLDER_ORIGIN).toMatch(/^https:\/\/[a-z.-]+\.invalid$/)
    expect(rewriteUrl('https://evil.example.net/p?q=1', here)).toBe('https://evil.example.net')
    expect(rewriteUrl('$direct', here)).toBe('$direct')
    expect(rewriteUrl('not a url at all', here)).toBe(MASK)
  })
})

// ---------------------------------------------------------------------------
// The real pinned SDK, as the app bundles it.
export function decodeBody(init) {
  const body = init?.body
  if (body == null) return ''
  if (typeof body === 'string') {
    if (body.startsWith('data=')) return decodeURIComponent(body.slice(5))
    return body
  }
  const bytes = body instanceof Uint8Array ? body : new Uint8Array(body)
  try { return strFromU8(gunzipSync(bytes)) } catch { return strFromU8(bytes) }
}

describe('the real pinned SDK, in jsdom', () => {
  beforeAll(async () => {
    const config = { key: 'test_key_1872', person: 'p-ref', instance: 'inst-1',
      relay: { path: '/api/enterprise/assistant/analytics/relay/1.2.abc' } }
    const sdk = start(config, { active: () => true, now: () => ({ origin: window.location.origin, template: '/agents/:name' }) })
    sdk.record(true)
    sdk.capture('chat_sent', { surface: 'agent' })
    _client().capture('$exception', { $exception_message: 'nope' })
    await new Promise((r) => setTimeout(r, 50))
    // Flush the queue the way a page hide would.
    window.dispatchEvent(new Event('pagehide'))
    _client()._requestQueue?.unload?.()
    await new Promise((r) => setTimeout(r, 4000))
  }, 15000)

  it('sends only to the relay on this instance, on e/ or s/', () => {
    expect(requests.length).toBeGreaterThan(0)
    const prefix = `${window.location.origin}/api/enterprise/assistant/analytics/relay/1.2.abc/`
    for (const r of requests) {
      expect(r.url.startsWith(prefix), r.url).toBe(true)
      const path = r.url.slice(prefix.length).split('?')[0]
      expect(['e/', 's/', 'e', 's'], r.url).toContain(path)
      expect(r.method).toBe('POST')
    }
  })

  it('sends the listed event and not the unlisted one; recording reaches s/', () => {
    const sent = requests.flatMap((r) => {
      const body = JSON.parse(decodeBody(r))
      const events = Array.isArray(body) ? body : (body.batch || [body])
      return events.map((e) => ({ path: r.url.split('/relay/1.2.abc/')[1].split('?')[0], e }))
    })
    const names = sent.map((s) => s.e.event)
    expect(names).toContain('chat_sent')
    expect(names).not.toContain('$exception')
    expect(names.every((n) => n === '$snapshot' || n === '$identify' || n === 'chat_sent'), names.join()).toBe(true)
    const chat = sent.find((s) => s.e.event === 'chat_sent')
    expect(chat.path).toBe('e/')
    expect(chat.e.properties).toMatchObject({ surface: 'agent', instance_id: 'inst-1', distinct_id: 'p-ref' })
    expect(sent.find((s) => s.e.event === '$snapshot').path).toBe('s/')
  })
})

// ---------------------------------------------------------------------------
// What the real pinned SDK hands `before_send` for a click, with a name in
// every attribute of the clicked element and its parent: the shape is the
// SDK's own, recorded before our hook sees it, never written by hand.
describe('autocapture: the shape the real SDK produces leaves with tag and position only', () => {
  const NAME = 'zorkagent'
  // `elements` and `chain` run the app's config as it is; `unmasked` runs it
  // with the SDK's own attribute and text masking off, the one shape in which
  // the SDK writes `attr__*`, `href` and text, so the strip is what is tested.
  const raw = { elements: [], chain: [], unmasked: [] }

  /** A second client with the app's config whose hook records and sends nothing. */
  function recorder(token, into, remote, options = {}) {
    window._POSTHOG_REMOTE_CONFIG = { ...(window._POSTHOG_REMOTE_CONFIG || {}), [token]: { config: { ...pinnedRemoteConfig(), ...remote } } }
    const client = new PostHog()
    client.init(token, {
      ...buildConfig({ relay: `${window.location.origin}/api/enterprise/assistant/analytics/relay/1.2.abc`, where }),
      ...options,
      before_send: (event) => {
        if (event?.event === '$autocapture') into.push(structuredClone(event))
        return null
      },
    }, token)
    return client
  }

  beforeAll(async () => {
    document.body.innerHTML = `
      <div id="wrap-${NAME}" class="panel-${NAME}" aria-label="Panel ${NAME}">
        <a id="link-${NAME}" class="c-${NAME}" name="n-${NAME}" aria-label="Let ${NAME} run" title="t-${NAME}"
           href="/agents/${NAME}/files">Open ${NAME}</a>
        <button id="btn-${NAME}" class="b-${NAME}" name="nm-${NAME}" aria-label="Edit ${NAME}"
                data-ph-capture-attribute-who="${NAME}">Edit ${NAME}</button>
      </div>`
    document.addEventListener('click', (e) => e.preventDefault())
    recorder('raw_elements_1872', raw.elements, {})
    recorder('raw_chain_1872', raw.chain, { elementsChainAsString: true })
    recorder('raw_unmasked_1872', raw.unmasked, {}, { mask_all_element_attributes: false, mask_all_text: false })
    for (const id of [`btn-${NAME}`, `link-${NAME}`]) {
      document.getElementById(id).dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 3, clientY: 4 }))
    }
    await vi.waitFor(() => {
      expect(raw.elements.length).toBeGreaterThanOrEqual(2)
      expect(raw.chain.length).toBeGreaterThanOrEqual(2)
      expect(raw.unmasked.length).toBeGreaterThanOrEqual(2)
    }, { timeout: 10000, interval: 20 })
  }, 15000)

  it('the recorded events are the real shape and carry the names (the test is not vacuous)', () => {
    // Masked, the SDK already leaves attributes out; the button's
    // `data-ph-capture-attribute-*` value still rides along as a property.
    for (const list of [raw.elements, raw.chain]) expect(list.some((e) => JSON.stringify(e.properties).includes(NAME))).toBe(true)
    for (const e of raw.unmasked) expect(JSON.stringify(e.properties)).toContain(NAME)
    for (const e of raw.chain) {
      expect(e.properties.$elements).toBeUndefined()
      expect(typeof e.properties.$elements_chain).toBe('string')
    }
    // Unmasked, the SDK writes every attribute as a flat `attr__<name>` key, the
    // link's href as `attr__href`, and the text; each carries the name.
    const els = raw.unmasked.flatMap((e) => e.properties.$elements)
    for (const attr of ['attr__id', 'attr__class', 'attr__name', 'attr__aria-label', 'attr__href']) {
      expect(els.some((el) => String(el[attr] ?? '').includes(NAME)), attr).toBe(true)
    }
    expect(els.some((el) => String(el.$el_text ?? '').includes(NAME))).toBe(true)
    for (const token of ['attr__id=', 'attr__aria-label=', 'href=', 'text=']) {
      expect(raw.unmasked.some((e) => e.properties.$elements_chain.includes(token)), token).toBe(true)
    }
  })

  it.each([['$elements', 'elements'], ['$elements_chain only', 'chain'], ['unmasked by the SDK', 'unmasked']])('%s: no attribute, id, class, name, href or text survives', (_label, which) => {
    const beforeSend = makeBeforeSend(where)
    for (const event of raw[which]) {
      const out = beforeSend(structuredClone(event))
      expect(out, 'the event is kept').not.toBeNull()
      expect(JSON.stringify(out).includes(NAME), JSON.stringify(out.properties)).toBe(false)
      for (const el of out.properties.$elements || []) {
        expect(Object.keys(el).sort()).toEqual(['nth_child', 'nth_of_type', 'tag_name'])
      }
      expect(out.properties.$elements_chain).toMatch(/^[a-z][a-z0-9-]*:nth-child="\d+"nth-of-type="\d+"(;[a-z][a-z0-9-]*:nth-child="\d+"nth-of-type="\d+")*$/)
      expect(out.properties.$el_text).toBeUndefined()
    }
  })
})
