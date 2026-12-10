/*
 * Brain Orb — how big the sphere is drawn (Abilityai/trinity#5071).
 *
 * three.js's PerspectiveCamera takes a VERTICAL field of view, so at a fixed fov the
 * sphere is always the same fraction of the canvas HEIGHT (0.838 at fov 52) whatever
 * the width: on a phone in portrait it came out 1.7–1.8 × the screen width, cut off on
 * both sides. fitFov keeps the base fov wherever the whole sphere already fits across
 * the width with the margin, and otherwise widens the fov just enough that it does.
 * DOM-free and WebGL-free so it is unit-tested (tests/unit/brainOrbViewFit.spec.js).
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
 * the "gentle breathing" (±0.9 %) compounded with the frame rate — to about 0.7–1.7 × at
 * 60 fps — and the sphere outgrew any margin fitFov leaves.
 */
export function sizeStep(base, target, breathe, dt) {
  const next = base + (target - base) * Math.min(1, dt * 1.4)
  return { base: next, scale: next * breathe }
}
