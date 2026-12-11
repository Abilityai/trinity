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
 * - The anchor colour (top bar, sign-in background, department headers) is
 *   three variables, the ground and the two inks the server picked for AA
 *   contrast on it, plus a `data-brand-anchor` marker on the root for CSS
 *   outside Tailwind. They are written all together or not at all, so no
 *   anchor means no variable and no marker: the stock page, untouched.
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

export const ANCHOR_ATTR = 'data-brand-anchor'
export const ANCHOR_VARS = Object.freeze({
  bg: '--brand-anchor',
  ink: '--brand-anchor-ink',
  ink_muted: '--brand-anchor-ink-muted',
})

/** The anchor tokens if every one is well-formed, else null (never half an anchor). */
export function validAnchor(anchor) {
  if (!anchor || typeof anchor !== 'object') return null
  for (const key of Object.keys(ANCHOR_VARS)) {
    const v = typeof anchor[key] === 'string' ? anchor[key].trim() : ''
    if (!CHANNELS.test(v)) return null
  }
  return anchor
}

export function applyAnchor(root, anchor) {
  if (!root?.style) return
  const ok = validAnchor(anchor)
  for (const [key, name] of Object.entries(ANCHOR_VARS)) {
    if (ok) root.style.setProperty(name, ok[key].trim())
    else root.style.removeProperty(name)
  }
  if (ok) root.setAttribute?.(ANCHOR_ATTR, '')
  else root.removeAttribute?.(ANCHOR_ATTR)
}

// The Settings form previews a colour before it is saved. Same rule as the
// server (utils/brand_color.py::anchor_tokens), which stays authoritative:
// white or the stock dark ink (gray-900), whichever contrasts more, else pure
// black or white — one of which always clears AA.
const HEX = /^#[0-9a-fA-F]{6}$/
const WHITE = [255, 255, 255]
const BLACK = [0, 0, 0]
const STOCK_DARK_INK = [17, 24, 39]
const AA_TEXT = 4.5

function luminance([r, g, b]) {
  const lin = (c) => {
    const v = c / 255
    return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4
  }
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)
}

function contrastRatio(a, b) {
  const la = luminance(a)
  const lb = luminance(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

export function anchorPreview(hex) {
  if (typeof hex !== 'string' || !HEX.test(hex.trim())) return null
  const v = hex.trim()
  const bg = [1, 3, 5].map((i) => parseInt(v.slice(i, i + 2), 16))
  const pick = (a, b) => (contrastRatio(a, bg) >= contrastRatio(b, bg) ? a : b)
  let ink = pick(WHITE, STOCK_DARK_INK)
  if (contrastRatio(ink, bg) < AA_TEXT) ink = pick(WHITE, BLACK)
  return {
    bg: bg.join(' '),
    ink: ink.join(' '),
    contrast: Math.round(contrastRatio(ink, bg) * 100) / 100,
    inkIsLight: luminance(ink) > luminance(bg),
  }
}
