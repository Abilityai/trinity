import { test, expect } from '@playwright/test'
import { LAYOUT_KEY, userScopedKey } from '../src/utils/gridStorageKeys.js'
import {
  E2E_PRINCIPAL,
  clearBrowserGridState,
  resetServerGridPrefs,
  readServerPref,
} from './helpers/grid-prefs.js'
import { isWidgetKey } from '../src/utils/gridWidgets.js'

/**
 * Dashboard Grid view e2e (trinity-enterprise#47).
 *
 * The Grid is a dashboard mode alongside Timeline and List (List consolidated
 * the retired Agents page in trinity-enterprise#260; the legacy Graph / Vue
 * Flow canvas was decommissioned in #1689): a magnetic tile canvas on an
 * unbounded pan/zoom lattice. These specs cover the mode toggle + persistence,
 * tile rendering, drag-to-cell with swap, tidy/reset, and that the Timeline
 * mode is untouched. Toggle clicks use exact-name selectors, so the third
 * mode button doesn't affect them; List-mode behaviour lives in
 * dashboard-list-view.spec.js.
 *
 * Runs against a live stack — every install has at least `trinity-system`,
 * so no fixtures are needed. Layout state is reset per test via
 * localStorage.
 */

// LAYOUT_KEY is imported from the store's own module (#2199) — a hand-copied
// literal here silently desynced on the #2042 v1->v2 bump and both read-back
// assertions below resolved `null`. Since ent#413 the browser copy is a
// PER-USER cache, so the read-backs address the e2e identity's key.
const MODE_KEY = 'trinity-dashboard-view'
const CACHE_KEY = userScopedKey(LAYOUT_KEY, E2E_PRINCIPAL)

async function gotoGrid(page) {
  await page.goto('/')
  // Server record too (ent#413), BEFORE Grid mode mounts the store.
  await resetServerGridPrefs(page)
  await page.getByRole('button', { name: 'grid', exact: true }).click()
  await expect(page.locator('.fleet-canvas')).toBeVisible()
}

test.describe('dashboard grid view (trinity-enterprise#47)', () => {
  test.beforeEach(async ({ page }) => {
    // Fresh layout + default mode for deterministic assertions: the per-user
    // cache AND every legacy generation (the adopt path reads those — a stale
    // v1 blob would be adopted straight back in, #2199). The server record is
    // cleared in `gotoGrid`, once the page has its token (ent#413).
    await clearBrowserGridState(page)
  })

  test('@smoke mode toggle shows Grid and renders agent tiles', async ({ page }) => {
    await gotoGrid(page)

    // At least the system agent tile renders, with tile chrome + zones.
    const sysTile = page.locator('.gv-tile[data-agent="trinity-system"]')
    await expect(sysTile).toBeVisible({ timeout: 15000 })
    await expect(sysTile).toContainText('SYSTEM')
    await expect(sysTile).toContainText('Activity · 14d')
    await expect(sysTile).toContainText('Context · 7d')
    await expect(sysTile).toContainText('System Dashboard')

    // Grid-mode-only controls + board furniture.
    await expect(page.getByRole('button', { name: 'Tidy up' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Reset', exact: true })).toBeVisible()
    await expect(page.locator('.gv-legend')).toContainText('Scheduled')
    await expect(page.locator('.gv-zoomlvl')).toContainText('%')
  })

  test('scanline loading settles: chart content visible, no lingering clip-path (ent#245)', async ({ page }) => {
    await gotoGrid(page)
    const sysTile = page.locator('.gv-tile[data-agent="trinity-system"]')
    await expect(sysTile).toBeVisible({ timeout: 15000 })

    // The primitive actually renders (guards against the trivially-green
    // case where the wrapper is absent and every count below is vacuous).
    await expect(sysTile.locator('.scan-content')).toHaveCount(2)

    // Once analytics land, both chart zones must be fully revealed: the
    // loading track gone and NO wrapper stuck mid-wipe. A retained non-none
    // clip-path is the signature of the entire stuck-`revealing` bug class
    // (lost animationend, scoped-keyframe rename) — assert it never survives.
    await expect(sysTile.locator('.scan-track')).toHaveCount(0, { timeout: 20000 })
    await expect
      .poll(
        () =>
          page.evaluate(() =>
            [...document.querySelectorAll('.scan-content')].filter(
              (el) => getComputedStyle(el).clipPath !== 'none'
            ).length
          ),
        { timeout: 10000 }
      )
      .toBe(0)
    // Headline flipped off the em-dash placeholder state (value or 0, not a
    // stuck loading dash on the Activity zone whose data always exists).
    await expect(sysTile.locator('.t-charts')).toBeVisible()
  })

  test('reduced motion: charts render instantly with no beam (ent#245)', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await gotoGrid(page)
    const sysTile = page.locator('.gv-tile[data-agent="trinity-system"]')
    await expect(sysTile).toBeVisible({ timeout: 15000 })
    await expect(sysTile.locator('.scan-content')).toHaveCount(2)
    await expect(sysTile.locator('.scan-track')).toHaveCount(0, { timeout: 20000 })
    // The reveal phase is skipped entirely under reduced motion — nothing
    // may ever hold a clip-path.
    expect(
      await page.evaluate(() =>
        [...document.querySelectorAll('.scan-content')].filter(
          (el) => getComputedStyle(el).clipPath !== 'none'
        ).length
      )
    ).toBe(0)
  })

  test('mode choice persists across reload', async ({ page }) => {
    await gotoGrid(page)
    expect(await page.evaluate((k) => localStorage.getItem(k), MODE_KEY)).toBe('grid')

    await page.reload()
    // Lands straight back in grid mode without touching the toggle.
    await expect(page.locator('.fleet-canvas')).toBeVisible({ timeout: 15000 })
  })

  test('drag moves a tile to a free cell and persists the layout', async ({ page }) => {
    await gotoGrid(page)
    const tile = page.locator('.gv-tile[data-agent="trinity-system"]')
    await expect(tile).toBeVisible({ timeout: 15000 })

    const before = await page.evaluate((k) => localStorage.getItem(k), CACHE_KEY)

    // Drag by two cell-heights straight down (mouse-level, exercises the
    // pointer capture + socket path).
    const box = await tile.boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.down()
    for (let i = 1; i <= 10; i++) {
      await page.mouse.move(
        box.x + box.width / 2,
        box.y + box.height / 2 + (i / 10) * box.height * 2.2,
        { steps: 2 }
      )
    }
    // Socket preview is visible mid-drag.
    await expect(page.locator('.gv-socket.show')).toBeVisible()
    await page.mouse.up()

    await expect
      .poll(async () => page.evaluate((k) => localStorage.getItem(k), CACHE_KEY))
      .not.toBe(before)
  })

  test('tidy up compacts and reset restores the default layout', async ({ page }) => {
    await gotoGrid(page)
    await expect(page.locator('.gv-tile').first()).toBeVisible({ timeout: 15000 })

    await page.getByRole('button', { name: 'Tidy up' }).click()
    const tidied = await page.evaluate((k) => localStorage.getItem(k), CACHE_KEY)
    expect(tidied).toBeTruthy()

    await page.getByRole('button', { name: 'Reset', exact: true }).click()
    const reset = await page.evaluate((k) => localStorage.getItem(k), CACHE_KEY)
    expect(reset).toBeTruthy()
    // Reset yields the deterministic default. Layout v2 holds TWO occupant
    // kinds (#2042 / ent#325), so the shape differs by kind and asserting
    // `r >= 0` across the whole map is a stale v1-era assumption — v1 held
    // agent keys only. Agents land in non-negative reading-order cells;
    // info tiles are seeded into the band ABOVE the fleet (negative rows,
    // `seedWidgetCells` band [-3, -1] — "spill upward, never into the
    // agents"). `isWidgetKey` is imported rather than matching a hand-copied
    // 'widget:' literal, for the same reason the layout key is (#2199).
    const entries = Object.entries(JSON.parse(reset))
    expect(entries.length).toBeGreaterThan(0)
    for (const [key, p] of entries) {
      expect(Number.isInteger(p.c)).toBe(true)
      expect(Number.isInteger(p.r)).toBe(true)
      expect(p.c).toBeGreaterThanOrEqual(0)
      if (isWidgetKey(key)) {
        expect(p.r).toBeLessThan(0)
      } else {
        expect(p.r).toBeGreaterThanOrEqual(0)
      }
    }
  })

  test('a dragged layout is the user\'s server record and survives a wiped browser (ent#413)', async ({
    page,
  }) => {
    await gotoGrid(page)
    const tile = page.locator('.gv-tile[data-agent="trinity-system"]')
    await expect(tile).toBeVisible({ timeout: 15000 })
    const before = await page.evaluate((k) => localStorage.getItem(k), CACHE_KEY)

    const box = await tile.boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.down()
    for (let i = 1; i <= 10; i++) {
      await page.mouse.move(
        box.x + box.width / 2,
        box.y + box.height / 2 + (i / 10) * box.height * 2.2,
        { steps: 2 }
      )
    }
    await page.mouse.up()
    await expect
      .poll(async () => page.evaluate((k) => localStorage.getItem(k), CACHE_KEY))
      .not.toBe(before)
    const dragged = JSON.parse(await page.evaluate((k) => localStorage.getItem(k), CACHE_KEY))
    const cell = dragged['trinity-system']

    // The write is debounced (800 ms) and then conditional — poll the SERVER
    // for the same cell rather than asserting on the first paint.
    await expect
      .poll(async () => (await readServerPref(page, 'grid_layout'))?.value?.['trinity-system'], {
        timeout: 10000,
      })
      .toEqual(cell)

    // Wipe this browser's copy (every key, as a new device would have) and
    // come back: the record is the user's, not the browser's. The first paint
    // is the default; the server record re-syncs asynchronously, so poll.
    await page.evaluate((keys) => keys.forEach((k) => localStorage.removeItem(k)), [CACHE_KEY])
    await page.reload()
    await expect(page.locator('.fleet-canvas')).toBeVisible({ timeout: 15000 })
    await expect
      .poll(async () => {
        const raw = await page.evaluate((k) => localStorage.getItem(k), CACHE_KEY)
        return raw ? JSON.parse(raw)['trinity-system'] : null
      }, { timeout: 10000 })
      .toEqual(cell)
  })

  test('@smoke timeline mode still works alongside grid', async ({ page }) => {
    await gotoGrid(page)

    // Timeline: replay timeline mounts, grid tears down.
    // (the Graph / Vue Flow mode was decommissioned in #1689)
    await page.getByRole('button', { name: 'timeline', exact: true }).click()
    await expect(page.locator('.fleet-canvas')).toHaveCount(0)

    // Back to grid: the fleet canvas remounts.
    await page.getByRole('button', { name: 'grid', exact: true }).click()
    await expect(page.locator('.fleet-canvas')).toBeVisible({ timeout: 15000 })
  })
})

// Imported here rather than beside the file's other imports so this whole
// block is append-only: ES module imports are hoisted, and keeping the edit at
// the end of the file makes a rebase against a concurrent change trivial.
import { FIXTURE_LABEL, pickLabelFixture, readLabel, writeLabel } from './helpers/agent-label.js'

/**
 * Tile identity — the slug the label hides (#2358).
 *
 * Same defect as the List row, and the reason it is fixed on both at once: the
 * fleet must not show one agent under two naming conventions depending on which
 * Dashboard mode is open (§1.3.1 FR-3 names dashboard cards and grid tiles
 * together). The slug rides `.t-repo`, the meta line the tile already always
 * renders, so a labelled tile gains no third line inside its fixed 384x216
 * cell.
 *
 * ⚠️ This test LABELS a live agent. ⚠️ It reads the prior label first and
 * restores it in `test.afterEach` (a `finally` in a body that times out is not
 * reliably run), and runs serially because `playwright.config` is
 * `fullyParallel: true`. `AgentHeader.vue` hides the label pencil for system
 * agents, so a stranded label on `trinity-system` has no UI undo — API only.
 * `serial` only orders tests within this file, and `dashboard-list-view.spec.js`
 * borrows the same agent: run the two together with `--workers=1`. The sentinel
 * `FIXTURE_LABEL` makes a collision loud rather than permanent — see
 * `helpers/agent-label.js`.
 *
 * The drag specs above grab the tile CENTRE, so `.nodrag` on the slug does not
 * interfere with them.
 */
test.describe('grid tile identity (#2358)', () => {
  test.describe.configure({ mode: 'serial' })

  let fixtureAgent = null
  let priorLabel = null
  let labelBorrowed = false

  test.afterEach(async ({ baseURL }) => {
    if (!labelBorrowed) return
    labelBorrowed = false
    await writeLabel(baseURL, fixtureAgent, priorLabel)
  })

  test('a labelled tile shows the slug beside the repo, and an unlabelled one does not', async ({
    page,
    baseURL,
  }) => {
    fixtureAgent = await pickLabelFixture(baseURL)
    priorLabel = await readLabel(baseURL, fixtureAgent)

    await gotoGrid(page)
    const tile = page.locator(`.gv-tile[data-agent="${fixtureAgent}"]`)
    await expect(tile).toBeVisible({ timeout: 15000 })

    // Unlabelled: the primary name IS the slug, so there is nothing to repeat.
    labelBorrowed = true
    await writeLabel(baseURL, fixtureAgent, null)
    await page.reload()
    await expect(tile).toBeVisible({ timeout: 15000 })
    await expect(tile.locator('[data-testid="agent-slug-tile"]')).toHaveCount(0)

    await writeLabel(baseURL, fixtureAgent, FIXTURE_LABEL)
    await page.reload()
    await expect(tile).toBeVisible({ timeout: 15000 })
    await expect(tile.locator('.t-name')).toHaveText(FIXTURE_LABEL)

    const slug = tile.locator('[data-testid="agent-slug-tile"]')
    await expect(slug).toBeVisible()
    await expect(slug).toHaveText(fixtureAgent)
    // Copyable against `.gtile { user-select: none }`, and `nodrag` so a click
    // selects the identity instead of starting a tile drag.
    expect(await slug.evaluate((el) => getComputedStyle(el).userSelect)).toBe('all')
    expect(await slug.evaluate((el) => Boolean(el.closest('.nodrag')))).toBe(true)
  })
})

// #5126: at phone width the app's corner element (the assistant's button, or
// the help button's neighbour, the getting-started card) has the bottom-left of
// the screen. The zoom buttons sat under it there ("Zoom out" and "Fit view"
// could not be pressed) and the legend ran off the left edge. Below 768 px the
// zoom buttons are top-left with the percentage under them and the legend has
// a row of its own; from 768 px up nothing moved. Every assertion is relative
// to the canvas of the SAME render (a pixel count would pin the runner's
// scrollbar, not the layout).
// @smoke: CI runs only that tier, and these need no fixture beyond the system
// agent every install has.
test.describe('the Grid\'s controls at phone width (#5126)', () => {
  test.beforeEach(async ({ page }) => {
    await clearBrowserGridState(page)
  })

  const measure = (page) => page.evaluate(() => {
    const box = (el) => {
      const r = el.getBoundingClientRect()
      return { left: r.left, right: r.right, top: r.top, bottom: r.bottom }
    }
    // Whether the element is what a tap at its own centre reaches.
    const pressable = (el) => {
      const r = el.getBoundingClientRect()
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)
      return Boolean(hit && (hit === el || el.contains(hit)))
    }
    const q = (s) => document.querySelector(s)
    return {
      canvas: box(q('.fleet-canvas')),
      zoom: box(q('.gv-zoomctl')),
      readout: box(q('.gv-zoomlvl')),
      legend: box(q('.gv-legend')),
      pressable: Object.fromEntries(['Zoom in', 'Zoom out', 'Fit view'].map((name) =>
        [name, pressable(q(`.gv-zoomctl button[aria-label="${name}"]`))])),
      legendEntries: [...document.querySelectorAll('.gv-legend > span')].map(pressable),
    }
  })

  test('@smoke every zoom button can be pressed and the whole legend is inside the canvas', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 })
    await gotoGrid(page)
    await expect(page.locator('.gv-tile[data-agent="trinity-system"]')).toBeVisible({ timeout: 15000 })
    await expect(page.locator('.fleet-canvas')).toHaveClass(/gv-phone/)

    const m = await measure(page)
    expect(m.pressable).toEqual({ 'Zoom in': true, 'Zoom out': true, 'Fit view': true })
    // top-left, the percentage under the buttons
    expect(m.zoom.bottom).toBeLessThan((m.canvas.top + m.canvas.bottom) / 2)
    expect(m.zoom.right).toBeLessThan((m.canvas.left + m.canvas.right) / 2)
    expect(m.readout.top).toBeGreaterThanOrEqual(m.zoom.bottom)
    expect(m.readout.left).toBe(m.zoom.left)
    // the legend: nothing cut off, every entry readable, below the controls
    expect(m.legend.left).toBeGreaterThanOrEqual(m.canvas.left)
    expect(m.legend.right).toBeLessThanOrEqual(m.canvas.right)
    expect(m.legend.bottom).toBeLessThanOrEqual(m.canvas.bottom)
    expect(m.legend.top).toBeGreaterThan(m.readout.bottom)
    expect(m.legendEntries.length).toBeGreaterThan(0)
    expect(m.legendEntries.every(Boolean)).toBe(true)
  })

  test('@smoke from 768 px up they are where they were, and the Grid follows the window across the breakpoint', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 })
    await gotoGrid(page)
    await expect(page.locator('.gv-tile[data-agent="trinity-system"]')).toBeVisible({ timeout: 15000 })
    await expect(page.locator('.fleet-canvas')).toHaveClass(/gv-phone/)

    await page.setViewportSize({ width: 1280, height: 800 })
    await expect(page.locator('.fleet-canvas')).not.toHaveClass(/gv-phone/)
    const m = await measure(page)
    expect(m.pressable).toEqual({ 'Zoom in': true, 'Zoom out': true, 'Fit view': true })
    // bottom-left, the percentage beside the buttons; the legend bottom-right
    expect(m.zoom.top).toBeGreaterThan((m.canvas.top + m.canvas.bottom) / 2)
    expect(m.zoom.right).toBeLessThan((m.canvas.left + m.canvas.right) / 2)
    expect(m.readout.left).toBeGreaterThanOrEqual(m.zoom.right)
    expect(m.legend.left).toBeGreaterThan((m.canvas.left + m.canvas.right) / 2)
    expect(m.legend.top).toBeGreaterThan((m.canvas.top + m.canvas.bottom) / 2)
  })
})
