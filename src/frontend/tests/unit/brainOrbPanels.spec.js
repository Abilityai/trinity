// @vitest-environment jsdom
/**
 * Abilityai/trinity#5071 — the movable HUD panels and the phone's ambient button.
 *
 * Every Brain Orb panel can be dragged; its position is saved in localStorage
 * ('orbPanels') and pulled back on-screen on load and on every resize. Under 760 px the
 * key legend (#controls) is drawn as the ambient button, pinned to the bottom-right
 * corner by orb-trinity.css whatever its own left/top say. Clamping it there used to
 * write the button's corner into the legend's position, and the next drag of any other
 * panel saved it: back on a wide screen the legend sat where the button had been.
 *
 * Runs the REAL orb-panels.js over the REAL index.html markup. jsdom does no layout, so
 * each panel's box is given, and the window (size, media query, storage) is a stand-in.
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeAll, beforeEach, describe, expect, it } from 'vitest'
import { createPanels, PHONE } from '../../public/brain-orb/orb-panels.js'

const ORB = resolve(__dirname, '../../public/brain-orb')
const HTML = readFileSync(`${ORB}/index.html`, 'utf8')
const IDS = ['title', 'stateBox', 'legend', 'controls']

// the boxes the browser reports: at phone width the legend IS the pinned button
const BOX = {
  wide: { title: [28, 28, 300, 120], stateBox: [1100, 40, 220, 160], legend: [300, 600, 600, 90], controls: [1287, 640, 121, 210] },
  phone: { title: [28, 66, 300, 120], stateBox: [200, 40, 160, 120], legend: [20, 600, 340, 90], controls: [255, 784, 119, 44] },
}
function windowAt(size, storage) {
  const [innerWidth, innerHeight, phone] = size === 'phone' ? [390, 844, true] : [1440, 900, false]
  for (const id of IDS) {
    const el = document.getElementById(id)
    el.getBoundingClientRect = () => {
      // a panel with a left/top of its own sits there (unless it is the pinned button)
      const [x, y, w, h] = BOX[size][id]
      const own = el.style.left && !(phone && id === 'controls')
      const left = own ? parseFloat(el.style.left) : x, top = own ? parseFloat(el.style.top) : y
      return { left, top, width: w, height: h, x: left, y: top, right: left + w, bottom: top + h }
    }
  }
  return {
    document, innerWidth, innerHeight, localStorage: storage,
    matchMedia: (q) => ({ matches: q === PHONE ? phone : false, media: q }),
  }
}
function memoryStorage() {
  const m = new Map()
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k) }
}
// a page load: the panels as the markup ships them, then what orb.js does at boot
function fresh() {
  for (const id of IDS) { const el = document.getElementById(id); el.removeAttribute('style'); el.classList.remove('tile-hidden') }
}
function load(size, storage) {
  fresh()
  const win = windowAt(size, storage)
  const panels = createPanels({ win, ids: IDS })
  panels.restore()
  return { panels, win }
}
// what a finished drag leaves behind (orb.js makeDraggable), then its save
function dragTo(panels, id, left, top) {
  const el = document.getElementById(id)
  el.style.left = left + 'px'; el.style.top = top + 'px'; el.style.right = 'auto'; el.style.bottom = 'auto'; el.style.transform = 'none'
  panels.save()
}
const saved = (storage) => JSON.parse(storage.getItem('orbPanels') || '{}')
const $ = (id) => document.getElementById(id)

let storage
beforeAll(() => { document.documentElement.innerHTML = HTML.replace(/^<!DOCTYPE html>\s*<html[^>]*>/i, '').replace(/<\/html>\s*$/i, '') })
beforeEach(() => { storage = memoryStorage() })

describe('#5071 a legend dragged on a wide screen survives a visit at phone width', () => {
  it('drag the legend at 1440, load at 390, drag another panel, back at 1440: the legend is where it was left', () => {
    let { panels } = load('wide', storage)
    dragTo(panels, 'controls', 790, 363)
    expect(saved(storage).controls).toEqual({ l: '790px', t: '363px' })

    ;({ panels } = load('phone', storage))     // restore + clamp at load
    panels.clamp()                             // and a resize
    dragTo(panels, 'title', 28, 106)
    expect(saved(storage).controls).toEqual({ l: '790px', t: '363px' })
    expect(saved(storage).title).toEqual({ l: '28px', t: '106px' })

    load('wide', storage)
    expect($('controls').style.left).toBe('790px')
    expect($('controls').style.top).toBe('363px')
  })

  it('at phone width the button\'s own corner is never written into the legend\'s position', () => {
    storage.setItem('orbPanels', JSON.stringify({ controls: { l: '790px', t: '363px' } }))
    const { panels } = load('phone', storage)
    panels.clamp()
    expect($('controls').style.left).toBe('790px')
    expect($('controls').style.top).toBe('363px')
  })

  it('resized down to phone width in the same visit, the legend\'s stored position is passed through as stored', () => {
    // saved off-screen; the wide load pulls it back on-screen (not saved until a drag)
    storage.setItem('orbPanels', JSON.stringify({ controls: { l: '3000px', t: '60px' } }))
    load('wide', storage)
    expect($('controls').style.left).toBe('1396px')
    // the window narrows to a phone: same page, no reload
    const phone = createPanels({ win: windowAt('phone', storage), ids: IDS })
    phone.clamp()
    dragTo(phone, 'title', 28, 106)
    expect(saved(storage).controls).toEqual({ l: '3000px', t: '60px' })
  })

  it('a legend never dragged stays unsaved after a phone visit', () => {
    const { panels } = load('phone', storage)
    panels.clamp(); dragTo(panels, 'title', 28, 106)
    expect(saved(storage)).not.toHaveProperty('controls')
  })

  it('at phone width the button is pinned; nothing else is, and nothing is pinned on a wide screen', () => {
    let { panels } = load('phone', storage)
    expect(panels.pinned($('controls'))).toBe(true)
    for (const id of ['title', 'stateBox', 'legend']) expect(panels.pinned($(id))).toBe(false)
    ;({ panels } = load('wide', storage))
    for (const id of IDS) expect(panels.pinned($(id))).toBe(false)
  })
})

describe('the other panels keep their behaviour', () => {
  it('a saved position is restored and pulled back on-screen, at either width', () => {
    storage.setItem('orbPanels', JSON.stringify({ stateBox: { l: '1400px', t: '2px' } }))
    load('wide', storage)
    expect($('stateBox').style.left).toBe('1396px')          // innerWidth - 44
    expect($('stateBox').style.top).toBe('4px')
    expect($('stateBox').style.right).toBe('auto')
    expect($('stateBox').style.bottom).toBe('auto')
    expect($('stateBox').style.transform).toBe('none')
    load('phone', storage)
    expect($('stateBox').style.left).toBe('346px')           // 390 - 44
  })

  it('the bottom edge too: a panel below the window comes back 30 px above its foot', () => {
    storage.setItem('orbPanels', JSON.stringify({ legend: { l: '10px', t: '5000px' } }))
    load('wide', storage)
    expect($('legend').style.top).toBe('870px')              // innerHeight - 30
    expect($('legend').style.left).toBe('10px')
  })

  it('on a wide screen the legend is clamped like any panel', () => {
    storage.setItem('orbPanels', JSON.stringify({ controls: { l: '3000px', t: '363px' } }))
    load('wide', storage)
    expect($('controls').style.left).toBe('1396px')
  })

  it('a hidden panel (0 × 0 box) and a closed tile keep their saved position', () => {
    storage.setItem('orbPanels', JSON.stringify({ stateBox: { l: '3000px', t: '50px' }, legend: { l: '3000px', t: '60px' } }))
    fresh()
    const win = windowAt('wide', storage)
    $('stateBox').getBoundingClientRect = () => ({ left: 0, top: 0, width: 0, height: 0 })
    $('legend').classList.add('tile-hidden')
    createPanels({ win, ids: IDS }).restore()
    expect($('stateBox').style.left).toBe('3000px')
    expect($('legend').style.left).toBe('3000px')
  })

  it('a panel that was never moved is neither clamped nor saved', () => {
    const { panels } = load('wide', storage)
    panels.clamp(); panels.save()
    expect($('title').style.left).toBe('')
    expect(saved(storage)).toEqual({})
  })

  it('storage that cannot be read or written (a sandboxed frame) is not an error', () => {
    const broken = { getItem: () => { throw new Error('denied') }, setItem: () => { throw new Error('denied') } }
    const { panels } = load('wide', broken)
    expect(() => { dragTo(panels, 'title', 10, 10); panels.clamp() }).not.toThrow()
    storage.setItem('orbPanels', '{not json')
    expect(() => load('wide', storage)).not.toThrow()
    storage.setItem('orbPanels', '{"title":null}')
    expect(() => load('wide', storage)).not.toThrow()
  })
})

describe('the pinned width is the stylesheet\'s phone width', () => {
  it('orb-trinity.css pins #controls under exactly that media query', () => {
    const css = readFileSync(`${ORB}/orb-trinity.css`, 'utf8')
    const blocks = css.split('@media ' + PHONE).slice(1).map((b) => b.split('@media')[0])
    expect(blocks.some((b) => /#controls\s*\{[^}]*right:\s*16px !important/.test(b))).toBe(true)
  })
})
