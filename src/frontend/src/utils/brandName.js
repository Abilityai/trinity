/**
 * BRANDING-001 — the short product name the browser tab shows.
 *
 * A tiny module rather than a store getter because the router renders the tab
 * title outside any component and may run before the branding read returns:
 * the router subscribes here and re-renders the title when the name changes.
 */

export const STOCK_BRAND_NAME = 'Trinity'

let name = STOCK_BRAND_NAME
const listeners = new Set()

export function getBrandName() {
  return name
}

export function setBrandName(next) {
  const value = typeof next === 'string' && next.trim() ? next.trim() : STOCK_BRAND_NAME
  if (value === name) return
  name = value
  for (const fn of listeners) fn(name)
}

export function onBrandNameChange(fn) {
  listeners.add(fn)
  return () => listeners.delete(fn)
}
