/*
 * Brain Orb — how big the sphere is drawn (Abilityai/trinity#5071).
 *
 * three.js's PerspectiveCamera takes a VERTICAL field of view, so at a fixed fov the
 * sphere is always the same fraction of the canvas HEIGHT (0.838 at fov 52) whatever
 * the width: on a phone in portrait it came out 1.7–1.8 × the screen width, cut off on
 * both sides. fitFov keeps the base fov wherever the whole sphere already fits across
 * the width with the margin, and otherwise widens the fov just enough that it does.
 * createView is the whole of the camera/size wiring orb.js runs (on load, on resize and
 * every frame); it takes the camera and the root group as plain objects, so it is
 * unit-tested with fakes (tests/unit/brainOrbViewFit.spec.js) — no WebGL needed.
 */

export const VIEW = {
  baseFov: 52,         // degrees, vertical — the orb's original camera
  radius: 124.8,       // the membrane, the sphere's outer edge (R 120 × 1.04 in orb.js)
  distance: 330,       // the camera's resting distance from the centre
  margin: 0.1,         // clear space each side, as a fraction of the width
}

const rad = (deg) => (deg * Math.PI) / 180

// tan of the angle the sphere's edge makes with the line of sight
function tanEdge(radius, distance) {
  return Math.tan(Math.asin(Math.min(0.999, radius / distance)))
}

/** The sphere's on-screen diameter in px for a vertical fov (degrees) and a canvas height. */
export function sphereDiameter(fov, height, { radius = VIEW.radius, distance = VIEW.distance } = {}) {
  return (tanEdge(radius, distance) / Math.tan(rad(fov) / 2)) * height
}

/** The vertical fov (degrees) for a width × height canvas. */
export function fitFov(width, height, { baseFov = VIEW.baseFov, radius = VIEW.radius, distance = VIEW.distance, margin = VIEW.margin } = {}) {
  if (!(width > 0 && height > 0)) return baseFov
  const room = width * (1 - 2 * margin)
  if (sphereDiameter(baseFov, height, { radius, distance }) <= room) return baseFov
  return (2 * Math.atan((tanEdge(radius, distance) * height) / room) * 180) / Math.PI
}

/**
 * One frame of the sphere's size. `base` eases toward the visual state's scale (hungry
 * contracts to 0.9) and the breath multiplies only the result. orb.js used to ease from
 * the previous frame's already-breathed scale, so each frame's breath was fed back in and
 * the "gentle breathing" (±0.9 %) compounded with the frame rate — to 0.72–1.59 × at
 * 60 fps (0.84–1.23 × at 30, 0.93–1.08 × at 12) — and the sphere outgrew any margin
 * fitFov leaves.
 */
export function sizeStep(base, target, breathe, dt) {
  const next = base + (target - base) * Math.min(1, dt * 1.4)
  return { base: next, scale: next * breathe }
}

/**
 * The nearest camera distance at which the whole sphere still fits across the width with
 * the margin, for the fov the camera has. Ambient mode never goes nearer: its note focus
 * (distance 250) and a zoom kept from before the mode would otherwise push the sphere past
 * the edges of a narrow screen. It is 330 (the resting distance) wherever fitFov had to
 * widen the fov (canvases under 1.05 : 1, phones and portrait tablets included), so there
 * the focus keeps the camera where it is. Between 1.05 : 1 and 1.48 : 1 (1024 × 768: 270,
 * 1280 × 1024: 285) the focus stops at it. Wider than 1.48 : 1 (1440 × 900: 236,
 * 1920 × 1080: 219) it is nearer than 250 and binds only after a deep manual zoom.
 */
export function fitDistance(width, height, fov, { radius = VIEW.radius, margin = VIEW.margin } = {}) {
  if (!(width > 0 && height > 0)) return 0
  const tanMax = (width * (1 - 2 * margin) * Math.tan(rad(fov) / 2)) / height
  return radius / Math.sin(Math.atan(tanMax))
}

/**
 * The camera and size wiring of the orb. `camera` needs aspect, fov and
 * updateProjectionMatrix(); `root` needs scale.setScalar(). orb.js calls resize() on load
 * and on every window resize, and frame() once per animation frame; frame() returns the
 * camera's target distance, raised in ambient mode so the whole sphere fits across the width.
 */
export function createView({ camera, root, width, height }) {
  let base = 1, w = width, h = height
  function resize(width, height) {
    w = width; h = height
    camera.aspect = h > 0 ? w / h : 1
    camera.fov = fitFov(w, h)
    camera.updateProjectionMatrix()
  }
  function frame(dt, { target = 1, breathe = 1, distance, ambient = false }) {
    const size = sizeStep(base, target, breathe, dt)
    base = size.base
    root.scale.setScalar(size.scale)
    return ambient ? Math.max(distance, fitDistance(w, h, camera.fov)) : distance
  }
  resize(width, height)
  return { resize, frame }
}

/**
 * The orb's on-page title names the agent whose graph it shows (it read "CORNELIUS" for
 * every agent). Only the agent page names one, and there the orb runs in a frame, whose
 * document title no browser tab shows, so the document title is left alone.
 */
export function showAgentName(doc, name) {
  if (!name) return
  const el = doc.getElementById('orbName')
  if (el) el.textContent = String(name).toUpperCase()
}
