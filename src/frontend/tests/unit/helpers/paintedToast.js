/**
 * What a mounted element is painted with, read from the stylesheet rather than
 * from its class names (#5578).
 *
 * The element's own HTML is compiled with the app's Tailwind config, the sheet
 * goes into the document, and the browser-side answer (`getComputedStyle`) is
 * returned for one theme. So a colour spelled another way, or moved into a
 * shared component, still measures the same.
 */
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import postcss from 'postcss'
import tailwindcss from 'tailwindcss'
import loadConfig from 'tailwindcss/loadConfig.js'
import { ratio } from './contrast.js'

const CONFIG = resolve(dirname(fileURLToPath(import.meta.url)), '../../../tailwind.config.js')

/** One computed colour → { hex, alpha }. jsdom leaves Tailwind's
 *  `var(--tw-bg-opacity, 1)` in place, so it is read off the element here.
 *  Throws on anything else: an unread colour must not pass for an opaque one. */
function painted(style, property) {
  const value = style[property].replace(/var\((--[\w-]+), ([\d.]+)\)/g,
    (_, name, fallback) => style.getPropertyValue(name).trim() || fallback)
  const m = value.match(/^rgba?\((\d+)[ ,]+(\d+)[ ,]+(\d+)(?:[ ,/]+([\d.]+))?\)$/)
  if (!m) throw new Error(`${property} is not a painted colour: "${value}"`)
  const hex = `#${m.slice(1, 4).map((n) => Number(n).toString(16).padStart(2, '0')).join('')}`
  return { hex, alpha: m[4] === undefined ? 1 : Number(m[4]) }
}

/** @returns {{ alpha: number, contrast: number }} how much of the page the
 *  ground hides (1 = all of it), and the text's contrast on that ground. */
export async function paintedToast(element, theme) {
  const { css } = await postcss([
    tailwindcss({ ...loadConfig(CONFIG), content: [{ raw: element.outerHTML }], corePlugins: { preflight: false } }),
  ]).process('@tailwind utilities;', { from: undefined })
  const sheet = document.head.appendChild(Object.assign(document.createElement('style'), { textContent: css }))
  // In the document, so the theme class on <html> reaches it.
  const copy = document.body.appendChild(element.cloneNode(true))
  document.documentElement.classList.toggle('dark', theme === 'dark')
  try {
    const style = getComputedStyle(copy)
    const ground = painted(style, 'backgroundColor')
    return {
      alpha: ground.alpha * Number(style.opacity || 1),
      contrast: ratio(painted(style, 'color').hex, ground.hex),
    }
  } finally {
    document.documentElement.classList.remove('dark')
    copy.remove()
    sheet.remove()
  }
}
