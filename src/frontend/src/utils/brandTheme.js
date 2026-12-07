/**
 * BRANDING-001 — the DOM side of instance branding.
 *
 * Pure helpers the branding store calls; kept out of the store so they can be
 * tested without Pinia and reused by anything that renders before the app.
 *
 * - The accent is written as CSS variables on the root element, one per step of
 *   the `action-primary` family. `tailwind.config.js` reads them with the stock
 *   indigo value as the fallback, so removing them IS the stock accent.
 * - The favicon swap rewrites the existing `<link rel~="icon">` elements and
 *   remembers their stock href/type, so clearing restores index.html exactly.
 * - Only same-origin `/api/branding/assets/...` URLs are ever applied: the
 *   server builds them, and refusing anything else means a bad payload cannot
 *   point the page's images at another origin.
 */

export const ACCENT_STEPS = ['50', '100', '200', '300', '400', '500', '600', '700', '800', '900', '950']
export const accentVar = (step) => `--brand-action-primary-${step}`

const CHANNELS = /^\d{1,3} \d{1,3} \d{1,3}$/
const ASSET_PREFIX = '/api/branding/assets/'

export function isBrandAssetUrl(url) {
  return typeof url === 'string' && url.startsWith(ASSET_PREFIX)
}

export function applyAccentScale(root, scale) {
  if (!root?.style) return
  for (const step of ACCENT_STEPS) {
    const value = scale && typeof scale[step] === 'string' ? scale[step].trim() : ''
    if (CHANNELS.test(value)) root.style.setProperty(accentVar(step), value)
    else root.style.removeProperty(accentVar(step))
  }
}

export function applyFavicon(doc, url) {
  if (!doc?.querySelectorAll) return
  const branded = isBrandAssetUrl(url) ? url : null
  for (const link of doc.querySelectorAll('link[rel~="icon"]')) {
    if (link.dataset.stockHref === undefined) {
      link.dataset.stockHref = link.getAttribute('href') || ''
      link.dataset.stockType = link.getAttribute('type') || ''
    }
    if (branded) {
      link.setAttribute('href', branded)
      link.removeAttribute('type')
    } else {
      link.setAttribute('href', link.dataset.stockHref)
      if (link.dataset.stockType) link.setAttribute('type', link.dataset.stockType)
    }
  }
}
