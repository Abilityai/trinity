// @vitest-environment jsdom
/**
 * BRANDING-001 — the favicon swap. The stock links in index.html are kept and
 * restored when the branding is cleared.
 */
import { beforeEach, describe, expect, it } from 'vitest'
import { applyFavicon } from '@/utils/brandTheme'

beforeEach(() => {
  document.head.innerHTML =
    '<link rel="icon" type="image/svg+xml" href="/icons/trinity-mobile.svg">' +
    '<link rel="alternate icon" href="/icons/trinity-mobile-192.png" type="image/png">'
})

describe('applyFavicon', () => {
  it('points every icon link at the branded favicon', () => {
    applyFavicon(document, '/api/branding/assets/favicon?v=1')
    const links = [...document.querySelectorAll('link[rel~="icon"]')]
    expect(links.map((l) => l.getAttribute('href'))).toEqual([
      '/api/branding/assets/favicon?v=1', '/api/branding/assets/favicon?v=1',
    ])
    expect(links.every((l) => !l.hasAttribute('type'))).toBe(true)
  })

  it('restores the stock links when cleared', () => {
    applyFavicon(document, '/api/branding/assets/favicon?v=1')
    applyFavicon(document, null)
    const links = [...document.querySelectorAll('link[rel~="icon"]')]
    expect(links[0].getAttribute('href')).toBe('/icons/trinity-mobile.svg')
    expect(links[0].getAttribute('type')).toBe('image/svg+xml')
    expect(links[1].getAttribute('href')).toBe('/icons/trinity-mobile-192.png')
  })

  it('refuses a URL that is not a branding asset', () => {
    applyFavicon(document, 'https://evil.example/f.ico')
    expect(document.querySelector('link[rel~="icon"]').getAttribute('href')).toBe('/icons/trinity-mobile.svg')
  })
})
