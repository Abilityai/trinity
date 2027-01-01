// @vitest-environment jsdom
/**
 * Brain Orb page — strings from the agent's export are shown as text.
 *
 * The briefing rail, the scope list, the tension box and the inspector's
 * connection list are built from the agent's `data.json` and its `/scopes`
 * answer. Whatever a title, label or token contains, the viewer sees those
 * characters; they are not read as markup, and a scope token comes back out
 * of the checkbox exactly as it went in.
 *
 * This runs the real `orb.js` against the real `index.html` body: the embed
 * handshake is answered the way `AgentBrainOrb.vue` answers it, `fetch` serves
 * the export, and only three.js and the canvas context are stand-ins (jsdom
 * has no WebGL). `index.html` is read to MOUNT the page, not to assert on its
 * text.
 */
import { describe, it, expect, vi, beforeAll } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const ORB_DIR = resolve(here, '../../public/brain-orb')

// WebGL stand-in: every property is callable, constructible and coerces to 0 / ''.
const { stub } = vi.hoisted(() => ({
  stub: function stub() {
    const fn = function () {}
    const own = new Map()
    return new Proxy(fn, {
      get(_t, k) {
        if (k === 'then') return undefined
        if (k === Symbol.toPrimitive) return (hint) => (hint === 'number' ? 0 : '000000')
        if (k === Symbol.iterator) return function* () {}
        if (typeof k === 'symbol') return undefined
        if (!own.has(k)) own.set(k, stub())
        return own.get(k)
      },
      set(_t, k, v) { own.set(k, v); return true },
      apply() { return stub() },
      construct() { return stub() },
    })
  },
}))
vi.mock('../../public/brain-orb/vendor/three.module.js', () => {
  const names = 'AdditiveBlending BackSide BufferAttribute BufferGeometry CanvasTexture Color FogExp2 Group Line LineBasicMaterial LineSegments Mesh PerspectiveCamera Points PointsMaterial QuadraticBezierCurve3 Quaternion Raycaster Scene ShaderMaterial SphereGeometry Sprite SpriteMaterial Vector2 Vector3 Vector4 WebGLRenderer'.split(' ')
  return Object.fromEntries(names.map((n) => [n, stub()]))
})

// A value carrying every character HTML gives a meaning to, around an inert
// element. Read as text it is these characters; read as markup it would leave
// an <i data-markup="<field>"> behind, which is what `markupFrom()` looks for.
const mark = (field) => `a&b 'c' "d"><i data-markup="${field}"></i>`

const MARKED = {
  meta: { total_nodes: 3, total_edges: 2, sampled_nodes: 3 },
  nodes: [
    { id: 'a', title: mark('nodes.title.a'), layer: 1, lifecycle: 'reflective', provenance: 'originated', heat: 0.5, degree: mark('nodes.degree'), content: 'body' },
    { id: 'b', title: mark('nodes.title.b'), layer: 2, lifecycle: 'generative', provenance: 'endorsed', heat: 0.2, degree: 1, content: 'body' },
    { id: 'c', title: 'plain', layer: 3, lifecycle: 'crystallizing', provenance: 'encountered', heat: 0.1, degree: 1 },
  ],
  edges: [
    { source: 'a', target: 'b', type: mark('edges.type'), weight: 1 },
    { source: 'a', target: 'c', type: 'associates', weight: 0.5 },
  ],
  tensions: [{ a: 'a', b: 'b', strength: 0.9 }],
  incubation: [{ topic: mark('incubation.topic'), confidence: 0.5, converged: true }],
  converged: [{ topic: mark('converged.topic'), question: 'q', conclusion: 'c', runs: 1 }],
  activity: [{ kind: mark('activity.kind'), label: mark('activity.label'), ago: mark('activity.ago'), state: mark('activity.state') }],
  recent: [],
  metrics: {
    phases: { reflective: '2; order: 7', crystallizing: mark('phases.crystallizing'), generative: mark('phases.generative') },
    cards: [{ value: mark('cards.value'), label: mark('cards.label') }],
    bottleneck: mark('metrics.bottleneck'),
    // an array, not a string: a value of any JSON type is shown as text
    learned_7d: [mark('metrics.learned_7d')],
  },
}
const MARKED_SCOPES = {
  available: [{ token: mark('scopes.token'), label: mark('scopes.label'), parent: mark('scopes.parent') }],
  active: [],
}

const ORDINARY = {
  meta: { total_nodes: 2, total_edges: 1, sampled_nodes: 2 },
  nodes: [
    { id: 'a', title: 'Cause & effect', layer: 1, lifecycle: 'reflective', provenance: 'originated', heat: 0.5, degree: 4, content: 'body' },
    { id: 'b', title: 'The "second" note', layer: 2, lifecycle: 'generative', provenance: 'endorsed', heat: 0.2, degree: 2, content: 'body' },
  ],
  edges: [{ source: 'a', target: 'b', type: 'supports', weight: 1 }],
  tensions: [{ a: 'a', b: 'b', strength: 0.9 }],
  incubation: [],
  converged: [{ topic: "What's next", question: 'q', conclusion: 'c', runs: 1 }],
  activity: [{ kind: 'reflect', label: 'weekly review', ago: '2m', state: 'reflecting' }],
  recent: [],
  metrics: {
    phases: { reflective: 3, crystallizing: 2, generative: 5 },
    cards: [{ value: 1500, label: 'notes' }],
    bottleneck: 12,
    learned_7d: 8,
  },
}
const ORDINARY_SCOPES = {
  available: [{ token: 'Books/Thinking, Fast & Slow', label: 'Thinking, Fast & Slow', parent: 'Books' }],
  active: [],
}

const BASE = '/api/agents/demo/brain-orb'
const scopePosts = []

/** Load the page the way the host view does: handshake, then the export over fetch. */
async function boot(data, scopes) {
  vi.resetModules()
  scopePosts.length = 0
  const html = readFileSync(resolve(ORB_DIR, 'index.html'), 'utf8')
  const page = new DOMParser().parseFromString(html, 'text/html')
  page.querySelectorAll('script').forEach((el) => el.remove())
  document.body.replaceChildren(...page.body.childNodes)
  HTMLCanvasElement.prototype.getContext = () => stub()
  window.requestAnimationFrame = () => 0

  globalThis.fetch = vi.fn(async (url, init = {}) => {
    const path = String(url)
    if (path === `${BASE}/data`) return { ok: true, status: 200, json: async () => data }
    if (path === `${BASE}/scopes`) return { ok: true, status: 200, json: async () => scopes }
    if (path === `${BASE}/scope` && init.method === 'POST') {
      scopePosts.push(JSON.parse(init.body))
      return { ok: true, status: 200, json: async () => ({ ok: false, error: 'not applied in this test' }) }
    }
    return { ok: false, status: 404, json: async () => ({}) }
  })

  // The host: answers `brain-orb:ready` with `brain-orb:init`, same origin.
  Object.defineProperty(window, 'parent', {
    configurable: true,
    value: {
      postMessage(msg) {
        if (!msg || msg.type !== 'brain-orb:ready') return
        setTimeout(() => window.dispatchEvent(new MessageEvent('message', {
          origin: window.location.origin,
          data: { type: 'brain-orb:init', agentName: 'demo', apiBase: '', authToken: '' },
        })), 0)
      },
    },
  })

  await import(resolve(ORB_DIR, 'orb.js'))
  await vi.waitFor(() => {
    expect(document.getElementById('loading').style.display).toBe('none')
    expect(document.querySelector('#scopeList input[data-token]')).not.toBeNull()
  })
}

/** Field names whose value was read as markup, under `root` (default: the whole page). */
const markupFrom = (root = document) =>
  [...new Set([...root.querySelectorAll('[data-markup]')].map((e) => e.getAttribute('data-markup')))].sort()

const text = (sel) => document.querySelector(sel)?.textContent
const texts = (sel) => [...document.querySelectorAll(sel)].map((e) => e.textContent)

describe('brain orb — a value with markup characters is shown as those characters', () => {
  beforeAll(() => boot(MARKED, MARKED_SCOPES))

  it('adds no element to the page on load', () => {
    expect(markupFrom()).toEqual([])
  })

  it('live pulse shows the activity fields verbatim', () => {
    expect(text('#brief1 .pmain')).toBe(mark('activity.kind'))
    expect(text('#brief1 .psub')).toBe('last activity · ' + mark('activity.ago'))
    expect(text('#brief1 .frow .fk')).toBe(mark('activity.kind'))
    expect(text('#brief1 .frow .fl')).toBe(mark('activity.label'))
    expect(text('#brief1 .frow .fa')).toBe(mark('activity.ago'))
    // the state stays inside the row's class attribute
    expect(document.querySelector('#brief1 .frow .fk').getAttribute('class')).toBe('fk fk-' + mark('activity.state'))
  })

  it('health shows the card and metric fields verbatim', () => {
    expect(text('#brief2 .mchip .mv')).toBe(mark('cards.value'))
    expect(text('#brief2 .mchip .ml')).toBe(mark('cards.label'))
    expect(text('#brief2 .lclegend')).toContain('gen ' + mark('phases.generative'))
    expect(text('#brief2 .lclegend')).toContain('(' + mark('metrics.bottleneck') + ')')
    expect(text('#brief2 .callout')).toContain(mark('metrics.bottleneck') + ' to synthesize')
    expect(text('#brief2 .callout')).toContain(mark('metrics.learned_7d') + ' new/7d')
  })

  it('a lifecycle bar segment takes a number or the default, nothing else', () => {
    const [refl, cryst] = document.querySelectorAll('#brief2 .lcbar .lc')
    expect(refl.getAttribute('style')).toBe('flex:1')
    expect(refl.style.order).toBe('')
    expect(cryst.getAttribute('style')).toBe('flex:1')
    expect(document.querySelectorAll('#brief2 .lcbar .lc')).toHaveLength(3)
  })

  it('converged, tension and hub rows show topics, titles and degree verbatim', () => {
    expect(text('#convList .lit')).toBe(mark('converged.topic'))
    expect(text('#brief3 [data-tension] .lit')).toBe(`${mark('nodes.title.a')} ⟷ ${mark('nodes.title.b')}`)
    expect(texts('#brief3 [data-sec="hubs"] .lit')).toContain(mark('nodes.title.a'))
    expect(texts('#brief3 [data-sec="hubs"] .lideg')).toContain(mark('nodes.degree'))
  })

  it('the scope list shows the label and keeps token and parent intact', () => {
    const box = document.querySelector('#scopeList input[data-token]')
    expect(box.dataset.token).toBe(mark('scopes.token'))
    expect(box.dataset.parent).toBe(mark('scopes.parent'))
    expect(box.closest('label').textContent).toContain(mark('scopes.label'))
  })

  it('checking a scope sends the token it was given', async () => {
    const box = document.querySelector('#scopeList input[data-token]')
    box.checked = true
    box.dispatchEvent(new Event('change'))
    await vi.waitFor(() => expect(scopePosts).toHaveLength(1))
    expect(scopePosts[0]).toEqual({ tokens: [mark('scopes.token')] })
  })

  it('opening a tension shows both titles verbatim', () => {
    document.querySelector('#brief3 [data-tension]').click()
    expect(document.getElementById('tensionBox').classList.contains('show')).toBe(true)
    expect(texts('#tenPair .tn')).toEqual([mark('nodes.title.a'), mark('nodes.title.b')])
    expect(markupFrom(document.getElementById('tenPair'))).toEqual([])
  })

  it('opening a note lists its connections verbatim', () => {
    const hub = [...document.querySelectorAll('#brief3 [data-sec="hubs"] [data-node]')]
      .find((li) => li.querySelector('.lit').textContent === mark('nodes.title.a'))
    hub.click()
    expect(document.getElementById('inspector').classList.contains('show')).toBe(true)
    expect(texts('#inspConns .conn .et')).toContain(mark('edges.type'))
    expect(texts('#inspConns .conn span:last-child')).toContain(mark('nodes.title.b'))
    expect(markupFrom(document.getElementById('inspConns'))).toEqual([])
    expect(markupFrom()).toEqual([])
  })
})

describe('brain orb — ordinary values render as they always did', () => {
  beforeAll(() => boot(ORDINARY, ORDINARY_SCOPES))

  it('live pulse', () => {
    expect(text('#brief1 .pmain')).toBe('reflect')
    expect(text('#brief1 .psub')).toBe('last activity · 2m')
    expect(document.querySelector('#brief1 .frow .fk').className).toBe('fk fk-reflecting')
    expect(text('#brief1 .frow .fl')).toBe('weekly review')
  })

  it('health: formatted numbers and proportional bar segments', () => {
    expect(text('#brief2 .mchip .mv')).toBe('1.5k')
    expect(text('#brief2 .mchip .ml')).toBe('notes')
    const flex = [...document.querySelectorAll('#brief2 .lcbar .lc')].map((e) => e.getAttribute('style'))
    expect(flex).toEqual(['flex:3', 'flex:2', 'flex:5'])
    expect(text('#brief2 .lclegend')).toContain('refl 30%')
    expect(text('#brief2 .lclegend')).toContain('gen 5')
    expect(text('#brief2 .callout')).toContain('12 to synthesize')
    expect(text('#brief2 .callout')).toContain('8 new/7d')
  })

  it('punctuation in a title is shown once, as typed', () => {
    expect(text('#convList .lit')).toBe("What's next")
    expect(text('#brief3 [data-tension] .lit')).toBe('Cause & effect ⟷ The "second" note')
    expect(texts('#brief3 [data-sec="hubs"] .lit')).toEqual(['Cause & effect', 'The "second" note'])
    expect(texts('#brief3 [data-sec="hubs"] .lideg')).toEqual(['4', '2'])
  })

  it('a scope with punctuation in its token toggles with that token', async () => {
    const box = document.querySelector('#scopeList input[data-token]')
    expect(box.closest('label').textContent).toContain('Thinking, Fast & Slow')
    box.checked = true
    box.dispatchEvent(new Event('change'))
    await vi.waitFor(() => expect(scopePosts).toHaveLength(1))
    expect(scopePosts[0]).toEqual({ tokens: ['Books/Thinking, Fast & Slow'] })
  })

  it('tension box and connection list', () => {
    document.querySelector('#brief3 [data-tension]').click()
    expect(texts('#tenPair .tn')).toEqual(['Cause & effect', 'The "second" note'])
    document.querySelector('#brief3 [data-sec="hubs"] [data-node]').click()
    expect(texts('#inspConns .conn .et')).toEqual(['supports'])
    expect(texts('#inspConns .conn span:last-child')).toEqual(['The "second" note'])
  })
})
