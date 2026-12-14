import { test, expect } from '@playwright/test'
import { openOrb, growInspector } from './helpers/brain-orb.js'

/**
 * trinity-enterprise#1302 — Brain Orb ambient (watch-only) mode.
 *
 * Two harnesses, neither needs an agent:
 *   - STANDALONE page + FALLBACK graph (as the other orb specs): enter / leave,
 *     and that leaving puts the orb back exactly as it was.
 *   - EMBEDDED: a route-fulfilled host page plays AgentBrainOrb.vue's part (the
 *     `brain-orb:init` handshake) and every platform read is route-mocked, so the
 *     mode's words can be asserted against known signals — a running run, a
 *     stopped agent, an expired sign-in.
 *
 * What decides the words (classifier, redaction, mood ladder) is unit-tested in
 * tests/unit/brainOrbAmbientCore.spec.js; this file proves the wiring.
 * Skips without WebGL, like the other orb specs.
 */

const amb = (page) => page.evaluate(() => window.orbAmbient())

test.describe('brain orb — ambient mode, standalone (ent#1302)', () => {
  test('@smoke M enters, any key leaves, and the selection and camera come back as they were', async ({ page }) => {
    await openOrb(page)
    // pin a selection the way a person does: search, Enter
    await page.keyboard.press('/')
    await page.keyboard.type('note 12')
    await page.keyboard.press('Enter')
    await expect.poll(() => page.evaluate(() => window.orbHover().i)).toBeGreaterThanOrEqual(0)
    await page.evaluate(() => document.getElementById('scene').focus())
    await page.waitForFunction(() => !window.orbState().focusing)
    const before = await page.evaluate(() => ({ sel: window.orbHover().i, dist: window.orbState().camTargetDist }))
    await expect(page.locator('#inspector')).toBeVisible()

    await page.keyboard.press('m')
    await expect(page.locator('#ambientHud')).toBeVisible()
    await expect(page.locator('#inspector')).toBeHidden()
    await expect(page.locator('#controls')).toBeHidden()
    expect((await amb(page)).active).toBe(true)
    // no platform behind the standalone page: it says so instead of pretending
    await expect(page.locator('#amVerb')).toHaveText('not connected')
    await expect(page.locator('#amMoodWord')).toHaveText('unknown')
    await expect(page.locator('#amMissing')).toContainText('graph only')

    // moving the pointer is not a deliberate interaction
    await page.mouse.move(300, 300)
    await page.mouse.move(500, 400)
    expect((await amb(page)).active).toBe(true)

    await page.keyboard.press('Escape')   // would normally also clear the selection
    await expect(page.locator('#ambientHud')).toBeHidden()
    await expect(page.locator('#inspector')).toBeVisible()
    const after = await page.evaluate(() => ({ sel: window.orbHover().i, dist: window.orbState().camTargetDist }))
    expect(after).toEqual(before)
    const left = await amb(page)
    expect(left).toMatchObject({ active: false, arcs: 0, waves: 0, labels: 0, heated: 0 })
  })

  test('the control enters it and a click leaves it without selecting anything', async ({ page }) => {
    await openOrb(page)
    await page.locator('#ambientBtn').click()
    await expect(page.locator('#ambientHud')).toBeVisible()
    const vp = page.viewportSize()
    await page.mouse.click(vp.width / 2, vp.height / 2)   // dead centre of the orb
    await expect(page.locator('#ambientHud')).toBeHidden()
    expect(await page.evaluate(() => window.orbHover().i)).toBe(-1)
  })
})

/* ------------------------------------------------------- phone width (#5071) */
// Glyph boxes of the HUD's words (one rect per line, from a Range over the text),
// their pairwise intersections, whether the name / mood word are cut, and the page's
// sideways overflow. Runs in the orb page.
const HUD_WORDS = () => {
  const SEL = { caption: '.am-id .am-cap', status: '#amStatus', agent: '#amAgent', verb: '#amVerb', mood: '#amMoodWord', why: '#amMoodWhy' }
  const boxes = {}
  for (const [k, s] of Object.entries(SEL)) {
    const el = document.querySelector(s); const r = document.createRange(); r.selectNodeContents(el)
    boxes[k] = [...r.getClientRects()].filter((b) => b.width > 0 && b.height > 0).map((b) => ({ x: b.left, y: b.top, r: b.right, b: b.bottom }))
  }
  const hit = (a, b) => Math.min(a.r, b.r) - Math.max(a.x, b.x) > 0.5 && Math.min(a.b, b.b) - Math.max(a.y, b.y) > 0.5
  const overlaps = []
  const keys = Object.keys(boxes)
  for (let i = 0; i < keys.length; i++) for (let j = i + 1; j < keys.length; j++) {
    if (boxes[keys[i]].some((a) => boxes[keys[j]].some((b) => hit(a, b)))) overlaps.push(`${keys[i]} × ${keys[j]}`)
  }
  const cut = (s) => { const el = document.querySelector(s); return el.scrollWidth > el.clientWidth && getComputedStyle(el).textOverflow !== 'ellipsis' }
  return { overlaps, cut: { agent: cut('#amAgent'), mood: cut('#amMoodWord') }, sideways: document.documentElement.scrollWidth > innerWidth }
}
// The sphere's diameter from the orb's own camera (membrane radius 124.8): `d` where the
// camera is now, `dTarget` where it is easing to.
const SPHERE = () => {
  const { fov, camDist, camTargetDist } = window.orbState()
  const at = (dist) => (2 * Math.tan(Math.asin(Math.min(0.999, 124.8 / dist))) / Math.tan((fov * Math.PI) / 360)) * (innerHeight / 2)
  return { fov, d: at(camDist), dTarget: at(camTargetDist), w: innerWidth }
}

test.describe('brain orb — ambient mode at phone width (#5071)', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true })

  test('@smoke the ambient control is a 44 px button, a tap enters, and no word of the HUD prints over another', async ({ page }) => {
    await openOrb(page)
    const btn = page.locator('#ambientBtn')
    await expect(btn).toBeVisible()
    const b = await btn.boundingBox()
    expect(b.width).toBeGreaterThanOrEqual(44)
    expect(b.height).toBeGreaterThanOrEqual(44)
    await btn.tap()
    await expect(page.locator('#ambientHud')).toBeVisible()
    expect((await amb(page)).active).toBe(true)
    let m = await page.evaluate(HUD_WORDS)
    expect(m.overlaps).toEqual([])
    expect(m.cut).toEqual({ agent: false, mood: false })
    expect(m.sideways).toBe(false)
    // a name far longer than the row ends in an ellipsis and still lands on nothing
    await page.evaluate(() => { document.getElementById('amAgent').textContent = 'a-very-long-agent-name-for-the-research-team-2026' })
    m = await page.evaluate(HUD_WORDS)
    expect(m.overlaps).toEqual([])
    expect(m.cut.agent).toBe(false)
    expect(m.sideways).toBe(false)
  })

  test('@smoke the whole sphere fits across the width with a margin, also zoomed in, in ambient mode and after a resize', async ({ page }) => {
    await openOrb(page)
    const fits = async () => { const s = await page.evaluate(SPHERE); return s.d <= s.w * 0.8 + 1 }
    expect(await fits()).toBe(true)
    // the drawn nodes stay inside that disc while the orb breathes (it used to swell by up to ~60 %)
    const s = await page.evaluate(SPHERE)
    for (let k = 0; k < 4; k++) {
      const far = await page.evaluate(() => {
        let m = 0
        for (let i = 0; i < 5000; i++) { let p; try { p = window.nodeScreen(i) } catch { break } if (!p) break; m = Math.max(m, Math.hypot(p.x - innerWidth / 2, p.y - innerHeight / 2)) }
        return m
      })
      expect(far).toBeLessThan(s.d / 2)
      await page.waitForTimeout(500)
    }
    // zoom all the way in, then enter ambient mode: the mode pulls the camera back until the sphere fits
    await page.mouse.move(195, 422)
    for (let k = 0; k < 8; k++) await page.mouse.wheel(0, -600)
    await expect.poll(() => page.evaluate(() => window.orbState().camTargetDist)).toBeLessThan(200)
    await page.locator('#ambientBtn').tap()
    await expect(page.locator('#ambientHud')).toBeVisible()
    // where the camera is going fits at once; the camera itself eases out to it
    await expect.poll(async () => { const x = await page.evaluate(SPHERE); return x.dTarget <= x.w * 0.8 + 1 }).toBe(true)
    await expect.poll(fits, { timeout: 20000 }).toBe(true)
    // a resize to a wide window and back refits the camera
    await page.setViewportSize({ width: 1440, height: 900 })
    await expect.poll(() => page.evaluate(() => window.orbState().fov)).toBe(52)
    await page.setViewportSize({ width: 390, height: 844 })
    await expect.poll(() => page.evaluate(() => window.orbState().fov)).toBeGreaterThan(52)
    await expect.poll(fits, { timeout: 20000 }).toBe(true)
  })
})

// Every word of the HUD, the stats rows and the ribbon: whether any of them lies outside
// the frame (a row pushed below the bottom edge is cut off, not scrolled to) and whether
// any two print over each other. The one-line note title ends in an ellipsis inside its
// own box, so its box is measured rather than its text. Runs in the orb page.
const HUD_FITS = () => {
  const SEL = { name: '#amAgent', caption: '.am-id .am-cap', clock: '#amClock', date: '#amDate', status: '#amStatus',
    rows: '.am-stats .am-row', moodcap: '.am-mood > .am-cap', mood: '#amMoodWord', why: '#amMoodWhy', verb: '#amVerb',
    src: '#amSrc', missing: '#amMissing', labL: '.am-lab-l', labR: '.am-lab-r' }
  const box = (b) => ({ x: b.left, y: b.top, r: b.right, b: b.bottom })
  const boxes = {}
  for (const [k, s] of Object.entries(SEL)) {
    boxes[k] = []
    for (const el of document.querySelectorAll(s)) {
      const r = document.createRange(); r.selectNodeContents(el)
      boxes[k].push(...[...r.getClientRects()].filter((b) => b.width > 0 && b.height > 0).map(box))
    }
  }
  boxes.what = [box(document.getElementById('amWhat').getBoundingClientRect())]
  boxes.track = [box(document.querySelector('.am-track').getBoundingClientRect())]
  const outside = Object.keys(boxes).filter((k) => boxes[k].some((b) => b.y < -0.5 || b.x < -0.5 || b.b > innerHeight + 0.5 || b.r > innerWidth + 0.5))
  const hit = (a, b) => Math.min(a.r, b.r) - Math.max(a.x, b.x) > 0.5 && Math.min(a.b, b.b) - Math.max(a.y, b.y) > 0.5
  const overlaps = []
  const keys = Object.keys(boxes).filter((k) => k !== 'track')
  for (let i = 0; i < keys.length; i++) for (let j = i + 1; j < keys.length; j++) {
    if (boxes[keys[i]].some((a) => boxes[keys[j]].some((b) => hit(a, b)))) overlaps.push(`${keys[i]} × ${keys[j]}`)
  }
  return { outside, overlaps }
}
// The longest words the mode writes: the longest verb (two lines on a phone), a mood
// word and reason, a note title, a source and a "not in this graph" line.
const LONG_WORDS = () => {
  const t = (id, v) => { document.getElementById(id).textContent = v }
  t('amAgent', 'rc2-vox-orb'); t('amVerb', 'talking to the platform'); t('amMoodWord', 'neglected')
  t('amMoodWhy', 'nothing new in 9 days and no run in 3 days'); t('amWhat', 'Aeroponics research — multi-system greenhouse tomato yield comparison')
  t('amSrc', 'playbook · daily-digest'); t('amMissing', 'this agent\'s runs are not visible to you — activity and used notes are hidden')
}

// A phone held sideways is 320–375 px tall: the portrait rows (about 400 px of text) do
// not fit, and what they pushed below the bottom edge was simply cut off. 640 × 311 and
// 740 × 311 are the orb's frame on the agent page of a 640 / 740 × 360 phone (the app's
// 49 px header above it).
for (const [w, h] of [[667, 324], [568, 320], [740, 360], [640, 360], [667, 375], [640, 311], [740, 311], [390, 844], [390, 600], [360, 640]]) {
  test.describe(`brain orb — ambient mode on a ${w} × ${h} phone (#5071)`, () => {
    test.use({ viewport: { width: w, height: h }, hasTouch: true })

    test(`@smoke at ${w} × ${h} every line of the HUD is inside the frame and none prints over another`, async ({ page }) => {
      await openOrb(page)
      await page.locator('#ambientBtn').tap()
      await expect(page.locator('#ambientHud')).toBeVisible()
      expect(await page.evaluate(HUD_FITS)).toEqual({ outside: [], overlaps: [] })
      await page.evaluate(LONG_WORDS)
      expect(await page.evaluate(HUD_FITS)).toEqual({ outside: [], overlaps: [] })
    })
  })
}

// On a phone the ambient button sits in the bottom-right corner and a note's panel in the
// right gutter above it, its top floored at 224 px under the state box. On a short screen a
// long note reaches the corner: while a note is open the button gives way and the panel
// keeps its full height, min(82vh, 100vh − 250 px); closing the note brings the button back,
// tappable. 667 × 326, 667 × 275 and 568 × 271 are the orb's frame on the agent page of a
// 667 × 375, 667 × 324 and 568 × 320 phone (the app's 49 px header above it).
for (const [w, h] of [[390, 600], [360, 640], [390, 844], [667, 375], [640, 360], [740, 360], [568, 320], [667, 326], [667, 275], [568, 271]]) {
  test.describe(`brain orb — a note's panel on a ${w} × ${h} phone (#5071)`, () => {
    test.use({ viewport: { width: w, height: h }, hasTouch: true })

    test(`@smoke at ${w} × ${h} a long note keeps its panel's full height, and the ambient button is never under it`, async ({ page }) => {
      await openOrb(page)
      await page.keyboard.press('/')
      await page.keyboard.type('note 12')
      await page.keyboard.press('Enter')
      await expect(page.locator('#inspector')).toBeVisible()
      await growInspector(page)
      const open = await page.evaluate(() => {
        const a = document.getElementById('inspector').getBoundingClientRect()
        return { height: a.height, full: Math.min(0.82 * innerHeight, innerHeight - 250), bottom: a.bottom, frame: innerHeight }
      })
      expect(open.height).toBeGreaterThanOrEqual(open.full)      // the panel's own cap, as before this change
      expect(open.bottom).toBeLessThanOrEqual(open.frame)
      await expect(page.locator('#ambientBtn')).toBeHidden()
      // the note's ✕ brings the button back, uncovered and tappable
      await page.locator('#inspClose').tap()
      await expect(page.locator('#ambientBtn')).toBeVisible()
      const m = await page.evaluate(() => {
        const b = document.getElementById('ambientBtn').getBoundingClientRect()
        const top = document.elementFromPoint((b.left + b.right) / 2, (b.top + b.bottom) / 2)
        return { onTop: !!(top && top.closest('#ambientBtn')), inside: b.bottom <= innerHeight && b.right <= innerWidth, h: b.height }
      })
      expect(m).toEqual({ onTop: true, inside: true, h: 44 })
      await page.locator('#ambientBtn').tap()
      await expect(page.locator('#ambientHud')).toBeVisible()
    })
  })
}

// The "M" on the button names a key; a touch screen has no keyboard to press it on.
test.describe('brain orb — the ambient button\'s key hint (#5071)', () => {
  test.describe('on a touch phone', () => {
    test.use({ viewport: { width: 390, height: 844 }, hasTouch: true })
    test('@smoke the button reads "ambient", without the key', async ({ page }) => {
      await openOrb(page)
      await expect(page.locator('#ambientBtn .k')).toBeHidden()
      await expect(page.locator('#ambientBtn')).toHaveText('ambient', { useInnerText: true })
      await expect(page.locator('#ambientBtn')).toHaveAccessibleName('Ambient mode')
    })
  })
  test.describe('in a narrow window with a mouse', () => {
    test.use({ viewport: { width: 390, height: 844 } })
    test('the key hint stays, since the keyboard is there', async ({ page }) => {
      await openOrb(page)
      await expect(page.locator('#ambientBtn .k')).toBeVisible()
    })
  })
})

test.describe('brain orb — wide screen keeps its view (#5071)', () => {
  test.use({ viewport: { width: 1440, height: 900 } })

  test('@smoke the camera is unchanged, and a keyboard enters from the control and comes back to it with a visible ring', async ({ page }) => {
    await openOrb(page)
    expect((await page.evaluate(SPHERE)).fov).toBe(52)
    await page.locator('#ambientBtn').focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('#ambientHud')).toBeVisible()
    expect(await page.evaluate(HUD_WORDS)).toMatchObject({ overlaps: [], sideways: false })
    await page.keyboard.press('Escape')
    await expect(page.locator('#ambientHud')).toBeHidden()
    const f = await page.evaluate(() => { const a = document.activeElement; return { id: a.id, ring: a.matches(':focus-visible'), outline: getComputedStyle(a).outlineStyle } })
    expect(f).toEqual({ id: 'ambientBtn', ring: true, outline: 'solid' })
  })
})

/* ------------------------------------------------------------------ embedded */
const HOST = '/__e2e-orb-host'
const GRAPH = {
  meta: { total_nodes: 3, total_edges: 1 },
  nodes: [
    { id: 'Books/risk/Ambiguity Aversion.md', title: 'Ambiguity Aversion', layer: 2, degree: 2, heat: 0.2, age_days: 0 },
    { id: '02-Permanent/Dopamine.md', title: 'Dopamine', layer: 3, degree: 2, heat: 0.1, age_days: 40 },
    { id: '02-Permanent/Flow.md', title: 'Flow', layer: 3, degree: 1, heat: 0.1, age_days: 40 },
  ],
  edges: [{ source: '02-Permanent/Dopamine.md', target: '02-Permanent/Flow.md', type: 'associates', weight: 0.5 }],
}
const sse = (entries) => entries.map((e) => `data: ${JSON.stringify(e)}\n\n`).join('') + 'data: {"type":"stream_end"}\n\n'
const STREAM = [
  { type: 'user', message: { content: 'PROMPT-SECRET what is my salary' } },
  { type: 'assistant', message: { content: [{ type: 'thinking', thinking: 'REASONING-SECRET' }] } },
  { type: 'assistant', message: { content: [{ type: 'tool_use', id: 't1', name: 'Bash', input: { command: 'curl COMMAND-SECRET', description: 'Fetch the feed' } }] } },
  { type: 'assistant', message: { content: [{ type: 'tool_use', id: 't2', name: 'Read', input: { file_path: '/home/developer/Brain/02-Permanent/Dopamine.md' } }] } },
  { type: 'assistant', message: { content: [{ type: 'tool_use', id: 't3', name: 'Read', input: { file_path: '/home/developer/FILENAME-SECRET.env' } }] } },
  { type: 'assistant', message: { content: [{ type: 'tool_use', id: 't4', name: 'Edit', input: { file_path: '/home/developer/Brain/Books/risk/Ambiguity Aversion.md' } }] } },
]

async function openEmbedded(page, { agent = { status: 'running' }, runs = [], status = 200 } = {}) {
  const calls = []
  await page.route(`**${HOST}`, (r) => r.fulfill({
    contentType: 'text/html',
    body: `<!doctype html><body style="margin:0"><iframe id="orb" src="/brain-orb/index.html" style="position:fixed;inset:0;width:100%;height:100%;border:0"></iframe>
<script>addEventListener('message', e => { if (e.data && e.data.type === 'brain-orb:ready')
  document.getElementById('orb').contentWindow.postMessage({ type: 'brain-orb:init', agentName: 'demo', apiBase: '', authToken: 'e2e' }, location.origin) })</script></body>`,
  }))
  await page.route('**/api/agents/demo**', (route) => {
    const req = route.request(), path = new URL(req.url()).pathname.replace('/api/agents/demo', '')
    calls.push(req.method() + ' ' + path)
    const json = (body, code = 200) => route.fulfill({ status: code, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/brain-orb/data') return json(GRAPH)
    if (path.startsWith('/brain-orb/')) return json({ detail: 'not found' }, 404)
    if (status !== 200) return json({ detail: 'nope' }, status)
    if (path === '') return json({ name: 'demo', ...agent })
    if (path === '/executions') return json(runs)
    if (path === '/queue') return json({ queue_length: 0 })
    if (path === '/schedules') return json([])
    if (path === '/executions/r1/stream') return route.fulfill({ contentType: 'text/event-stream', body: sse(STREAM) })
    return json({ detail: 'not found' }, 404)
  })
  await page.goto(HOST)
  const hasWebGL = await page.evaluate(() => { const c = document.createElement('canvas'); return !!(c.getContext('webgl2') || c.getContext('webgl')) })
  test.skip(!hasWebGL, 'no WebGL in this Chromium')
  const orb = page.frameLocator('#orb')
  await expect(orb.locator('#loading')).toBeHidden({ timeout: 20000 })
  await orb.locator('#ambientBtn').click()
  await expect(orb.locator('#ambientHud')).toBeVisible()
  return { orb, calls }
}

test.describe('brain orb — ambient mode, embedded against mocked platform reads (ent#1302)', () => {
  const now = () => new Date().toISOString()

  test('a running run: names the playbook, lists the notes it used, and withholds everything else', async ({ page }) => {
    const { orb, calls } = await openEmbedded(page, {
      runs: [{ id: 'r1', status: 'running', started_at: now(), completed_at: null, message: '/daily-digest ARGS-SECRET', triggered_by: 'manual', context_used: 30, context_max: 100 }],
    })
    await expect(orb.locator('#amStatus')).toHaveText('running a task')
    await expect(orb.locator('#amRun')).toContainText('/daily-digest')
    await expect(orb.locator('#amUsed')).toContainText('Ambiguity Aversion')
    await expect(orb.locator('#amUsed')).toContainText('Dopamine')
    await expect(orb.locator('#amVerb')).toHaveText('writing a note')
    await expect(orb.locator('#amWhat')).toHaveText('Ambiguity Aversion')
    await expect(orb.locator('#amMoodWord')).toHaveText('working')   // a run in progress outranks "digesting" in the ladder
    await expect(orb.locator('#amCtx')).toHaveText('30%')
    const text = await orb.locator('#ambientHud').innerText()
    expect(text).not.toMatch(/SECRET/)
    // read-only: the mode never issues anything but GETs
    expect(calls.filter((c) => !c.startsWith('GET '))).toEqual([])
  })

  test('a stopped agent says so in words and reads asleep', async ({ page }) => {
    const { orb } = await openEmbedded(page, { agent: { status: 'stopped' } })
    await expect(orb.locator('#amVerb')).toHaveText('stopped')
    await expect(orb.locator('#amWhat')).toHaveText('the agent is not running')
    await expect(orb.locator('#amMoodWord')).toHaveText('asleep')
  })

  test('an expired sign-in is named, not animated over', async ({ page }) => {
    const { orb } = await openEmbedded(page, { status: 401 })
    await expect(orb.locator('#amVerb')).toHaveText('signed out')
    await expect(orb.locator('#amMoodWord')).toHaveText('unknown')
  })
})
