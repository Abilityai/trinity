/*
 * Brain Orb — where the movable HUD panels sit (Abilityai/trinity#5071).
 *
 * Every panel can be dragged. A panel that was moved keeps its position in localStorage
 * ('orbPanels'), and on load and on every resize it is pulled back on-screen.
 *
 * Under 760 px the key legend (#controls) is not a panel: orb-trinity.css pins it to the
 * bottom-right corner as the ambient button, whatever its own left/top say. At that
 * width it is "pinned": it is not clamped or dragged, and saving keeps the position
 * stored for it, so a place the user gave the legend on a wide screen is still there
 * when the layout is wide again. Tested in tests/unit/brainOrbPanels.spec.js.
 */

export const PHONE = '(max-width: 760px)'   // the phone block of orb-trinity.css

export function createPanels({ win, ids, key = 'orbPanels' }) {
  const doc = win.document
  const pinned = (el) => !!el && el.id === 'controls' && !!win.matchMedia && win.matchMedia(PHONE).matches
  const stored = () => { try { return JSON.parse(win.localStorage.getItem(key) || '{}') || {} } catch (e) { return {} } }

  function save() {
    try {
      const was = stored(), p = {}
      for (const id of ids) {
        const el = doc.getElementById(id)
        if (pinned(el)) { if (was[id]) p[id] = was[id]; continue }
        if (el && el.style.left) p[id] = { l: el.style.left, t: el.style.top }
      }
      win.localStorage.setItem(key, JSON.stringify(p))
    } catch (e) {}
  }

  function clamp() {
    for (const id of ids) {
      const el = doc.getElementById(id)
      if (!el || !el.style.left || el.classList.contains('tile-hidden') || pinned(el)) continue
      const r = el.getBoundingClientRect()
      // a hidden (display:none) panel reports a 0×0 box at 0,0: clamping it would pin it to the
      // corner and wipe the position just restored. It is clamped when it is shown.
      if (!r.width && !r.height) continue
      el.style.left = Math.max(4, Math.min(win.innerWidth - 44, r.left)) + 'px'
      el.style.top = Math.max(4, Math.min(win.innerHeight - 30, r.top)) + 'px'
    }
  }

  function restore() {
    try {
      const p = stored()
      for (const id in p) {
        const el = doc.getElementById(id); if (!el) continue
        el.style.left = p[id].l; el.style.top = p[id].t
        el.style.right = 'auto'; el.style.bottom = 'auto'; el.style.transform = 'none'
      }
      clamp()
    } catch (e) {}
  }

  return { save, clamp, restore, pinned }
}
