// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — the Settings note on product analytics.
 *
 * Read-only (operator ruling 7): no switch, no control. Shown only where the
 * private module says analytics is offered; the words follow `on`.
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import ProductAnalyticsNote from '../../src/components/settings/ProductAnalyticsNote.vue'
import { useProductAnalyticsStore } from '../../src/stores/productAnalytics'

beforeEach(() => setActivePinia(createPinia()))

function render(state) {
  Object.assign(useProductAnalyticsStore(), state)
  return mount(ProductAnalyticsNote)
}

describe('ProductAnalyticsNote', () => {
  it('renders nothing where analytics is not offered (self-installed, DO_NOT_TRACK, OSS)', () => {
    const w = render({ offered: false, on: false })
    expect(w.find('[data-testid="product-analytics-note"]').exists()).toBe(false)
    expect(w.text()).toBe('')
  })

  it('says it is on, where it goes and that private content is hidden', () => {
    const w = render({ offered: true, on: true })
    expect(w.get('[data-testid="product-analytics-note"]').text())
      .toBe('Product analytics is on: screens and actions go to PostHog in the EU; private content is hidden.')
  })

  it('says it is off when offered but not running', () => {
    expect(render({ offered: true, on: false }).text()).toBe('Product analytics is off on this instance just now.')
  })

  it('has no control: nothing to switch, nothing to click', async () => {
    const w = render({ offered: true, on: true })
    expect(w.findAll('input, button, select, a, [role="switch"]')).toHaveLength(0)
    useProductAnalyticsStore().on = false
    await w.vm.$nextTick()
    expect(w.text()).toContain('off')
  })
})
