import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

// The Dashboard opens on All Agents. The reset must run in setup BEFORE the
// immediate `activeFilterTags` watcher is created: on an SPA re-entry the Pinia
// store still holds the previous visit's view, and a watcher that runs first
// copies that view's tags into the quick-tag chips, which a later reset to
// null does not clear (the null branch leaves the chips alone).

const here = path.dirname(fileURLToPath(import.meta.url))
const src = readFileSync(path.resolve(here, '../../src/views/Dashboard.vue'), 'utf8')
const script = src.slice(src.indexOf('<script setup>'))

describe('Dashboard resets the system view before watching it', () => {
  it('calls systemViewsStore.initialize() in setup, before watch(activeFilterTags', () => {
    const reset = script.indexOf('systemViewsStore.initialize()')
    const watcher = script.indexOf('watch(activeFilterTags')
    const mounted = script.indexOf('onMounted(')
    expect(reset).toBeGreaterThan(-1)
    expect(watcher).toBeGreaterThan(-1)
    expect(reset).toBeLessThan(watcher)
    expect(reset).toBeLessThan(mounted)
  })

  it('calls it exactly once', () => {
    expect(script.split('systemViewsStore.initialize()').length - 1).toBe(1)
  })
})
