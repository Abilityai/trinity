// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — masked content never leaves.
 *
 * The real pinned SDK, with the app's own config, records a page seeded with
 * sentinel strings in every place private content can sit: text nodes, input
 * and textarea values, `title`, `placeholder`, `aria-label`, `alt`, `href`,
 * `<title>`, a `data-analytics-block` subtree, and the visited path. Every
 * outgoing body is decoded (the recorder's compressed payloads included) and
 * searched. The test fails if any sentinel is found, and fails if no full
 * snapshot or no autocaptured click was sent, so it cannot pass by recording
 * nothing. It waits on what was sent (polling), never on a fixed sleep. The
 * clicks are also checked as the SDK hands them to `before_send`, so the
 * SDK's own text and attribute masking is proven apart from the app's strip.
 *
 * jsdom has no layout: widths and positions in the snapshot are zeros. It
 * does serialise the whole DOM, which is what masking acts on.
 */
import { describe, it, expect, vi, beforeAll } from 'vitest'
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

import { start, _client } from '../../src/utils/productAnalyticsSdk'

const S = {
  text: 'SENTINELtextQ7', input: 'SENTINELinputQ7', textarea: 'SENTINELtextareaQ7', title: 'SENTINELtitleQ7',
  placeholder: 'SENTINELplaceholderQ7', aria: 'SENTINELariaQ7', alt: 'SENTINELaltQ7', href: 'SENTINELhrefQ7',
  doctitle: 'SENTINELdoctitleQ7', blocked: 'SENTINELblockedQ7', route: 'SENTINELrouteQ7', typed: 'SENTINELtypedQ7',
  id: 'SENTINELidQ7', cls: 'SENTINELclassQ7', name: 'SENTINELnameQ7', button: 'SENTINELbuttonQ7',
}

function bytesOf(body) {
  if (body == null) return new Uint8Array()
  if (typeof body === 'string') return strToU8(body)
  return body instanceof Uint8Array ? body : new Uint8Array(body)
}

/** A body as text, ungzipped when it is gzip, `data=` form bodies unwrapped. */
function bodyText(body) {
  const bytes = bytesOf(body)
  let text
  try { text = strFromU8(gunzipSync(bytes)) } catch { text = strFromU8(bytes) }
  return text.startsWith('data=') ? decodeURIComponent(text.slice(5)) : text
}

/** Every string inside the recorder's events, its compressed fields opened. */
function opened(value, out = []) {
  if (typeof value === 'string') {
    out.push(value)
    if (value.charCodeAt(0) === 0x1f && value.charCodeAt(1) === 0x8b) {
      try { out.push(strFromU8(gunzipSync(strToU8(value, true)))) } catch { /* not gzip after all */ }
    }
  } else if (Array.isArray(value)) value.forEach((v) => opened(v, out))
  else if (value && typeof value === 'object') Object.values(value).forEach((v) => opened(v, out))
  return out
}

/** Every event in every outgoing body so far, with the strings to search. */
function collect() {
  const parts = []
  const events = []
  const fullSnapshots = []
  for (const r of requests) {
    const text = bodyText(r.body)
    parts.push(r.url, text)
    let parsed
    try { parsed = JSON.parse(text) } catch { continue }
    const batch = Array.isArray(parsed) ? parsed : (parsed.batch || [parsed])
    for (const e of batch) {
      if (e && typeof e === 'object') events.push(e)
      for (const s of e?.properties?.$snapshot_data || []) {
        const strings = opened(s)
        parts.push(...strings)
        if (s.type === 2) fullSnapshots.push(strings.join('\n'))
      }
    }
  }
  return { everything: parts.join('\n'), events, fullSnapshots }
}

const WAIT = { timeout: 30000, interval: 50 }
let everything = ''
let fullSnapshots = []
let autocaptured = []
const handed = []
beforeAll(async () => {
  window.history.pushState({}, '', `/agents/${S.route}?tab=files`)
  document.title = S.doctitle
  document.body.innerHTML = `
    <main>
      <h1 title="${S.title}">${S.text}</h1>
      <a id="l-${S.id}" class="${S.cls}" name="${S.name}" href="/agents/${S.href}/files" aria-label="${S.aria}">${S.text}</a>
      <img alt="${S.alt}" src="/x.png">
      <input id="i" value="${S.input}" placeholder="${S.placeholder}">
      <textarea id="t">${S.textarea}</textarea>
      <section data-analytics-block><p>${S.blocked}</p><input value="${S.blocked}"></section>
      <button id="${S.id}" class="${S.cls}" name="${S.name}" aria-label="${S.aria}" title="${S.title}">${S.button}</button>
    </main>`
  document.addEventListener('click', (e) => e.preventDefault())
  const sdk = start(
    { key: 'test_key_1872', person: 'p-ref', instance: 'inst-1', relay: { path: '/api/enterprise/assistant/analytics/relay/1.2.abc' } },
    { active: () => true, now: () => ({ origin: window.location.origin, template: '/agents/:name' }) },
  )
  // The SDK's own masking is a layer of its own: record what it hands the
  // app's `before_send`, which still runs on every event.
  const client = _client()
  const appHook = client.config.before_send
  expect(typeof appHook).toBe('function')
  client.set_config({ before_send: (event) => {
    if (event?.event === '$autocapture') handed.push(JSON.parse(JSON.stringify(event)))
    return appHook(event)
  } })
  sdk.record(true)
  // The recorder is running (its full snapshot is taken as it starts; it is
  // sent once there is activity to send) before anything changes.
  await vi.waitFor(() => expect(_client().sessionRecordingStarted()).toBe(true), WAIT)
  // Changes after the full snapshot: typed text, a new node, two clicks.
  const input = document.getElementById('i')
  input.value = S.typed
  input.dispatchEvent(new Event('input', { bubbles: true }))
  const added = document.createElement('p')
  added.textContent = `${S.text} later`
  added.setAttribute('title', S.title)
  document.querySelector('main').appendChild(added)
  for (const el of [document.getElementById(S.id), document.getElementById(`l-${S.id}`)]) {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 3, clientY: 4 }))
  }
  sdk.capture('chat_sent', { surface: 'agent', note: S.text })
  // Both clicks and the listed event have left, and the recorder has sent
  // what followed the full snapshot.
  await vi.waitFor(() => {
    const { events } = collect()
    expect(events.filter((e) => e.event === '$autocapture').length).toBeGreaterThanOrEqual(2)
    expect(events.some((e) => e.event === 'chat_sent')).toBe(true)
    const snapshotTypes = events.filter((e) => e.event === '$snapshot').flatMap((e) => (e.properties.$snapshot_data || []).map((d) => d.type))
    expect(snapshotTypes).toContain(2)
    expect(snapshotTypes).toContain(3)
  }, WAIT)

  const seen = collect()
  everything = seen.everything
  fullSnapshots = seen.fullSnapshots
  autocaptured = seen.events.filter((e) => e.event === '$autocapture')
}, 70000)

describe('masked content never leaves', () => {
  it('a full snapshot was captured and opened (the test is not vacuous)', () => {
    expect(requests.length).toBeGreaterThan(0)
    expect(fullSnapshots.length).toBeGreaterThan(0)
    // The opened snapshot is the serialised DOM: it holds the page's tags.
    expect(fullSnapshots.join('\n')).toMatch(/"tagName":"main"/)
    expect(fullSnapshots.join('\n')).toMatch(/"tagName":"textarea"/)
  })

  it('two clicks were autocaptured, and they name no attribute, id, class, href or text', () => {
    expect(autocaptured.length).toBeGreaterThanOrEqual(2)
    const tags = autocaptured.map((e) => e.properties.$elements_chain.split(';')[0].split(':')[0])
    expect(tags).toEqual(expect.arrayContaining(['button', 'a']))
    for (const e of autocaptured) {
      const body = JSON.stringify(e)
      for (const sentinel of Object.values(S)) expect(body.includes(sentinel), `${sentinel} in ${e.properties.$elements_chain}`).toBe(false)
      for (const el of e.properties.$elements || []) expect(Object.keys(el).sort()).toEqual(['nth_child', 'nth_of_type', 'tag_name'])
      expect(e.properties.$elements_chain).not.toMatch(/attr_|href=|text=/)
    }
  })

  it('the SDK masks the clicks itself, before the app hook strips them: no text or attribute is handed over', () => {
    const clicks = handed.filter((e) => e?.event === '$autocapture')
    expect(clicks.length).toBeGreaterThanOrEqual(2)
    for (const e of clicks) {
      // The clicked elements only: the URL is the app hook's layer, not the SDK's.
      const { $elements, $elements_chain, $el_text } = e.properties
      const body = JSON.stringify({ $elements, $elements_chain, $el_text })
      expect($elements_chain).toMatch(/^(button|a):/)
      for (const sentinel of Object.values(S)) expect(body.includes(sentinel), `${sentinel} handed over in ${body}`).toBe(false)
    }
  })

  it.each(Object.entries(S))('no sentinel: %s', (_where, sentinel) => {
    expect(everything.includes(sentinel), `${sentinel} left the page`).toBe(false)
  })

  it('the blocked subtree is not serialised at all: the section is there, its children are not', () => {
    const find = (node, out = []) => {
      if (node && typeof node === 'object') {
        if (node.tagName === 'section') out.push(node)
        for (const v of Object.values(node)) find(v, out)
      }
      return out
    }
    const sections = fullSnapshots.flatMap((text) => text.split('\n').flatMap((line) => {
      try { return find(JSON.parse(line)) } catch { return [] }
    }))
    expect(sections.length).toBeGreaterThan(0)
    for (const section of sections) expect(section.childNodes || []).toEqual([])
  })
})
