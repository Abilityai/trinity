// @vitest-environment jsdom
/**
 * Abilityai/trinity#5071 — leaving ambient mode gives focus back to the control the
 * mode was entered from. The "ambient" control is now a real button a keyboard can
 * reach; before this, leaving always sent focus to the canvas (whose outline is off),
 * so a keyboard user lost their place.
 *
 * Runs the REAL ambient-mode.js over the REAL index.html markup. Its three.js and the
 * orb's own functions are handed in through `ctx`, so small stand-ins do here; the
 * standalone path (no platform behind the page) makes no network call.
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createAmbient } from '../../public/brain-orb/ambient-mode.js'

const HTML = readFileSync(resolve(__dirname, '../../public/brain-orb/index.html'), 'utf8')

let amb
beforeEach(() => {
  vi.useFakeTimers()
  document.documentElement.innerHTML = HTML.replace(/^<!DOCTYPE html>\s*<html[^>]*>/i, '').replace(/<\/html>\s*$/i, '')
  const canvas = document.getElementById('scene')
  amb = createAmbient({
    THREE: { Vector3: class { constructor() { this.x = this.y = this.z = 0 } } },
    root: {}, scene: {}, camera: {},
    nodes: () => [], data: () => ({ nodes: [], edges: [], meta: {} }), indexOf: () => undefined, heat: () => null,
    agentName: () => 'demo', agentBase: () => '', headers: () => ({}),
    setOrbState: () => {}, focus: () => {},
    snapshot: () => ({}),
    restore: () => canvas.focus(),            // what orb.js does: grabFocus() on the canvas
  })
})
afterEach(() => { amb && amb.active && amb.exit(); vi.useRealTimers() })

describe('#5071 focus after ambient mode', () => {
  it('entered from the ambient button: focus is back on that button when the mode ends', () => {
    const btn = document.getElementById('ambientBtn')
    btn.focus()
    amb.enter(btn)
    expect(document.body.classList.contains('ambient-on')).toBe(true)
    amb.exit()
    expect(document.body.classList.contains('ambient-on')).toBe(false)
    expect(document.activeElement).toBe(btn)
  })

  it('entered with the M key (no opener): focus goes to the orb canvas as before', () => {
    amb.enter()
    amb.exit()
    expect(document.activeElement).toBe(document.getElementById('scene'))
  })

  it('a value that cannot take focus (a click event handed straight in) is not kept as the opener', () => {
    const scene = document.getElementById('scene')
    amb.enter(new MouseEvent('click'))
    expect(() => amb.exit()).not.toThrow()
    expect(document.activeElement).toBe(scene)
    expect(document.body.classList.contains('ambient-on')).toBe(false)
  })

  it('the opener is used once: a later M-key round trip does not jump back to the button', () => {
    const btn = document.getElementById('ambientBtn')
    amb.enter(btn); amb.exit()
    amb.enter(); amb.exit()
    expect(document.activeElement).toBe(document.getElementById('scene'))
  })
})
