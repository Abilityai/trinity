/**
 * The Vite dev server sends the production Content-Security-Policy.
 *
 * `./scripts/deploy/start.sh` without `--hosted` serves the frontend from the
 * Vite dev server (`docker/frontend/Dockerfile`, `npm run dev`), so the policy
 * a browser enforces on that install is the one `vite.config.js`'s
 * `trinity-security-headers` plugin sends, not `security-headers.conf`. Both
 * stacks must give the browser the same script policy: `script-src 'self'`,
 * with no `'unsafe-'` source. Vite 8's dev HTML loads its client and the app
 * as same-origin module scripts, so hot reload needs nothing more.
 *
 * Behaviour, not text. The spec resolves vite.config.js the way `vite` does,
 * registers the real plugin's middleware the way the dev server does, runs it
 * for the requests a page load makes and reads the header it set. No listener
 * is started. The production policy is read from the nginx include the
 * production image serves.
 *
 * The text-level parity table for both copies is cspMirrors.spec.js.
 */
import { describe, it, expect, beforeAll } from 'vitest'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { resolveConfig } from 'vite'

const here = dirname(fileURLToPath(import.meta.url))
const FRONTEND = resolve(here, '../..')

/** CSP string → { directive: [sources] }. */
function directives(csp) {
  const out = {}
  for (const part of csp.split(';')) {
    const [name, ...sources] = part.trim().split(/\s+/)
    if (name) out[name] = sources
  }
  return out
}

/** The production CSP: the quoted value of the nginx add_header line. */
function productionCsp() {
  const conf = readFileSync(resolve(FRONTEND, 'security-headers.conf'), 'utf8')
  const m = conf.match(/^add_header Content-Security-Policy "([^"]*)" always;/m)
  expect(m, 'security-headers.conf carries an add_header Content-Security-Policy line').toBeTruthy()
  return m[1]
}

/** Run the dev server's header middleware for one request; return the headers it set. */
function servedHeaders(middlewares, url) {
  const headers = {}
  let passedOn = false
  const res = { setHeader: (name, value) => { headers[name.toLowerCase()] = value } }
  for (const mw of middlewares) mw({ url, method: 'GET', headers: {} }, res, () => { passedOn = true })
  expect(passedOn, `the header middleware hands ${url} on to the rest of the dev server`).toBe(true)
  return headers
}

// What a page load through the dev server requests: the SPA's HTML, Vite's
// client, the app entry, a transformed component and a file from public/.
const PAGE_LOAD = ['/', '/login', '/@vite/client', '/src/main.js', '/src/App.vue', '/mic-capture.worklet.js']

describe('the Vite dev server sends the production script policy', () => {
  let middlewares
  let prod

  beforeAll(async () => {
    const config = await resolveConfig(
      { root: FRONTEND, configFile: resolve(FRONTEND, 'vite.config.js'), logLevel: 'error' },
      'serve',
    )
    const plugin = config.plugins.find((p) => p && p.name === 'trinity-security-headers')
    expect(plugin, 'vite.config.js registers the trinity-security-headers plugin').toBeTruthy()
    middlewares = []
    plugin.configureServer({ middlewares: { use: (fn) => middlewares.push(fn) } })
    expect(middlewares.length).toBeGreaterThan(0)
    prod = directives(productionCsp())
  })

  it("script-src is the production one, 'self' only, on every response of a page load", () => {
    expect(prod['script-src']).toEqual(["'self'"])
    for (const url of PAGE_LOAD) {
      const csp = servedHeaders(middlewares, url)['content-security-policy']
      expect(csp, `${url} carries a Content-Security-Policy`).toBeTruthy()
      const served = directives(csp)
      expect(served['script-src'], `script-src served for ${url}`).toEqual(prod['script-src'])
      expect(served['script-src'].filter((s) => s.startsWith("'unsafe-"))).toEqual([])
    }
  })

  it('every directive matches the production policy', () => {
    const served = directives(servedHeaders(middlewares, '/')['content-security-policy'])
    expect(served).toEqual(prod)
  })
})
