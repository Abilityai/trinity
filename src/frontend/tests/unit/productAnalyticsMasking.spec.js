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
 * snapshot was captured, so it cannot pass by recording nothing.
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

import { start } from '../../src/utils/productAnalyticsSdk'

const S = {
  text: 'SENTINELtextQ7', input: 'SENTINELinputQ7', textarea: 'SENTINELtextareaQ7', title: 'SENTINELtitleQ7',
  placeholder: 'SENTINELplaceholderQ7', aria: 'SENTINELariaQ7', alt: 'SENTINELaltQ7', href: 'SENTINELhrefQ7',
  doctitle: 'SENTINELdoctitleQ7', blocked: 'SENTINELblockedQ7', route: 'SENTINELrouteQ7', typed: 'SENTINELtypedQ7',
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

let everything = ''
let fullSnapshots = []
beforeAll(async () => {
  window.history.pushState({}, '', `/agents/${S.route}?tab=files`)
  document.title = S.doctitle
  document.body.innerHTML = `
    <main>
      <h1 title="${S.title}">${S.text}</h1>
      <a href="/agents/${S.href}/files" aria-label="${S.aria}">${S.text}</a>
      <img alt="${S.alt}" src="/x.png">
      <input id="i" value="${S.input}" placeholder="${S.placeholder}">
      <textarea id="t">${S.textarea}</textarea>
      <section data-analytics-block><p>${S.blocked}</p><input value="${S.blocked}"></section>
      <button id="b">${S.text}</button>
    </main>`
  const sdk = start(
    { key: 'test_key_1872', person: 'p-ref', instance: 'inst-1', relay: { path: '/api/enterprise/assistant/analytics/relay/1.2.abc' } },
    { active: () => true, now: () => ({ origin: window.location.origin, template: '/agents/:name' }) },
  )
  sdk.record(true)
  await new Promise((r) => setTimeout(r, 300))
  // Changes after the full snapshot: typed text, a new node, a click.
  const input = document.getElementById('i')
  input.value = S.typed
  input.dispatchEvent(new Event('input', { bubbles: true }))
  const added = document.createElement('p')
  added.textContent = `${S.text} later`
  added.setAttribute('title', S.title)
  document.querySelector('main').appendChild(added)
  document.getElementById('b').dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: 3, clientY: 4 }))
  sdk.capture('chat_sent', { surface: 'agent', note: S.text })
  await new Promise((r) => setTimeout(r, 4500))

  const parts = []
  for (const r of requests) {
    const text = bodyText(r.body)
    parts.push(r.url, text)
    let parsed
    try { parsed = JSON.parse(text) } catch { continue }
    const events = Array.isArray(parsed) ? parsed : (parsed.batch || [parsed])
    for (const e of events) {
      for (const s of e?.properties?.$snapshot_data || []) {
        const strings = opened(s)
        parts.push(...strings)
        if (s.type === 2) fullSnapshots.push(strings.join('\n'))
      }
    }
  }
  everything = parts.join('\n')
}, 20000)

describe('masked content never leaves', () => {
  it('a full snapshot was captured and opened (the test is not vacuous)', () => {
    expect(requests.length).toBeGreaterThan(0)
    expect(fullSnapshots.length).toBeGreaterThan(0)
    // The opened snapshot is the serialised DOM: it holds the page's tags.
    expect(fullSnapshots.join('\n')).toMatch(/"tagName":"main"/)
    expect(fullSnapshots.join('\n')).toMatch(/"tagName":"textarea"/)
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
