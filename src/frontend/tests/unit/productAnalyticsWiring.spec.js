/**
 * trinity-enterprise#1872 — main.js binds the product analytics store.
 *
 * A source pin on top of productAnalytics.spec.js, which executes `bind()`
 * and the router's `afterEach` for real: main.js mounts the whole app on
 * import, so the one line that joins the two is read, not run (the
 * platformSessionSync.spec.js convention for main.js wiring). Deleting the
 * line turns this red.
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const main = readFileSync(fileURLToPath(new URL('../../src/main.js', import.meta.url)), 'utf8')

describe('main.js', () => {
  it('calls bind() once, after the auth state is initialised', () => {
    const auth = main.indexOf('authStore.initializeAuth()')
    const bind = main.indexOf('useProductAnalyticsStore().bind()')
    expect(auth).toBeGreaterThan(-1)
    expect(bind).toBeGreaterThan(auth)
    expect(main.split('useProductAnalyticsStore().bind()').length).toBe(2)
  })
})
