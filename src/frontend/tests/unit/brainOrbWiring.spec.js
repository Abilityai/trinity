/**
 * Abilityai/trinity#5071 — call-site guard for public/brain-orb/orb.js.
 *
 * SOURCE-DERIVED, on purpose: orb.js cannot be loaded by vitest (it imports three.js
 * and creates a WebGL renderer at module top level), so what it DOES with the camera
 * is moved into orb-view.js `createView`, which brainOrbViewFit.spec.js executes with
 * a fake camera. What is left in orb.js is a handful of call sites; this spec pins
 * exactly those (and that nothing else in orb.js sets the camera's fov or the sphere's
 * scale), so removing one fails here. The behaviour itself is proven in
 * brainOrbViewFit.spec.js and, in a real browser, in e2e/brain-orb-ambient.spec.js.
 * (Not a Vue SFC, so the source-text ratchet does not count it.)
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const ORB = resolve(__dirname, '../../public/brain-orb')
const read = (f) => readFileSync(`${ORB}/${f}`, 'utf8')
const orb = read('orb.js')

// the text of a block that starts at `head` and ends at its matching closing brace
function block(src, head) {
  const at = src.indexOf(head)
  expect(at, `${head} not found`).toBeGreaterThanOrEqual(0)
  let i = src.indexOf('{', at), depth = 0
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') depth++
    else if (src[j] === '}' && --depth === 0) return src.slice(at, j + 1)
  }
  throw new Error('unbalanced ' + head)
}

describe('#5071 orb.js wires the camera through createView', () => {
  it('still parses (a duplicated or half-removed declaration would stop the whole page)', () => {
    const body = orb.replace(/^import .*;$/gm, '')
    expect(() => new Function(body)).not.toThrow()
  })

  it('creates the camera at the base fov and resting distance, then the view over it and the root, sized to the window', () => {
    expect(orb).toMatch(/import \{[^}]*\bcreateView\b[^}]*\} from '\.\/orb-view\.js\?v=[\d-]+';/)
    expect(orb).toContain('const camera = new THREE.PerspectiveCamera(VIEW.baseFov, innerWidth/innerHeight, 1, 4000);')
    expect(orb).toContain('let camDist = VIEW.distance, camTargetDist = VIEW.distance;')
    expect(orb).toContain('const view = createView({camera, root, width:innerWidth, height:innerHeight});')
  })

  it('refits the camera on every window resize', () => {
    expect(block(orb, "addEventListener('resize',")).toContain('view.resize(innerWidth, innerHeight);')
  })

  it('sizes the sphere and bounds the ambient camera distance every frame', () => {
    const anim = block(orb, 'function animate(now)')
    expect(anim).toContain('camTargetDist=view.frame(dt, {target:targetScale, breathe, distance:camTargetDist, ambient:!!(AMBIENT && AMBIENT.active)});')
  })

  it('nothing else sets the camera fov or the sphere scale', () => {
    expect(orb).not.toMatch(/camera\.fov\s*=[^=]/)
    expect(orb).not.toMatch(/camera\.aspect\s*=[^=]/)
    expect(orb).not.toMatch(/root\.scale\.set/)
  })

  it('reports the fov for the browser tests', () => {
    expect(block(orb, 'window.orbState=()=>(')).toContain('fov:+camera.fov.toFixed(3)')
  })

  it('names the agent in the title once the host says which agent it is, and the dock chip says "title"', () => {
    expect(block(orb, 'async function loadData()')).toContain('showAgentName(document, ctx.agentName);')
    expect(orb).toContain("const TILES=[['title','title'],")
    expect(orb).not.toMatch(/cornelius'/i)
  })

  it('enters ambient mode from the button with the button as the opener (focus returns to it)', () => {
    expect(block(orb, 'function initAmbient()')).toContain("b.addEventListener('click',()=>AMBIENT.enter(b))")
    expect(block(orb, 'function initAmbient()')).not.toContain('AMBIENT.enter())')
  })
})

describe('#5071 orb.js keeps the panel positions through createPanels', () => {
  it('builds them over the draggable panels and delegates save / restore / clamp to it', () => {
    expect(orb).toMatch(/import \{ createPanels \} from '\.\/orb-panels\.js\?v=[\d-]+';/)
    expect(orb).toContain('const panels=createPanels({win:window, ids:DRAGGABLE});')
    expect(orb).toContain('function savePanels(){ panels.save(); }')
    expect(orb).toContain('function restorePanels(){ panels.restore(); }')
    expect(orb).toContain('function clampPanels(){ panels.clamp(); }')
    // nothing else in orb.js writes the saved positions
    expect(orb).not.toMatch(/setItem\('orbPanels'/)
  })

  it('a pinned panel (the phone\'s ambient button) cannot be dragged', () => {
    const drag = block(orb, 'function makeDraggable(el)')
    expect(drag).toContain('if(panels.pinned(el)) return;')
    expect(drag.indexOf('if(panels.pinned(el)) return;')).toBeLessThan(drag.indexOf('el.style.left=r.left'))
  })

  it('clamps on load (inside restore) and on every resize', () => {
    expect(block(orb, "addEventListener('resize',")).toContain('clampPanels();')
    expect(orb).toMatch(/\nrestorePanels\(\);\n/)
  })
})

describe('#5071 the cache tokens move together', () => {
  it('index.html, orb.js and ambient-mode.js carry one ?v= date', () => {
    // index.html: 3 (styles.css, orb-trinity.css, orb.js); orb.js: 3 (ambient-mode, orb-view, orb-panels); ambient-mode.js: 1
    const tokens = [read('index.html'), orb, read('ambient-mode.js')]
      .flatMap((src) => [...src.matchAll(/\?v=([\d-]+)/g)].map((m) => m[1]))
    expect(tokens.length).toBe(7)
    expect(new Set(tokens).size).toBe(1)
  })
})
