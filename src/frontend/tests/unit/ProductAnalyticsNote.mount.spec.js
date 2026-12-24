// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — the Settings switch and note on product analytics.
 *
 * Every word is served (ruling S4/R-3): a person who needs consent sees a
 * switch whose label and on/off lines are the served strings, byte for byte
 * (ruling I3: no trim, no case or punctuation change, no HTML); everyone else
 * sees the served note; with nothing served, nothing renders. The texts below
 * are deliberately fake and carry edge bytes (spaces at both ends, markup,
 * odd punctuation) so any rewrite of them fails.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import ProductAnalyticsNote from '../../src/components/settings/ProductAnalyticsNote.vue'
import { useProductAnalyticsStore } from '../../src/stores/productAnalytics'
import * as facade from '../../src/utils/productAnalytics'

const TEXT = Object.freeze({
  switch: '  FAKE label: <b>measure</b> my use?! ',
  on: ' fake ON line — “quoted”  ',
  off: 'fake off line;\tend ',
  note: ' FAKE note <a href="x">not a link</a> ',
})
const SHA = 'a'.repeat(64)

function consent(over = {}) {
  return { required: true, state: 'none', version: 'fake-v1', current: true, sha256: SHA, text: { ...TEXT }, ...over }
}

beforeEach(() => setActivePinia(createPinia()))

function render(state) {
  Object.assign(useProductAnalyticsStore(), { offered: true, on: false, ...state })
  return mount(ProductAnalyticsNote)
}

const sw = (w) => w.find('[role="switch"]')
const exact = (w, id) => w.get(`[data-testid="${id}"]`).element.textContent

describe('ProductAnalyticsNote', () => {
  it('renders nothing where analytics is not offered, or no text is served', () => {
    for (const state of [{ offered: false, consent: consent() }, { consent: null }, { consent: consent({ text: {} }) },
      { consent: consent({ required: false, text: { switch: TEXT.switch } }) }]) {
      const w = render(state)
      expect(w.find('[data-testid="product-analytics-note"]').exists()).toBe(false)
      expect(w.text()).toBe('')
    }
  })

  it('a person who needs consent: the label and the off line are the served strings, byte for byte', () => {
    const w = render({ consent: consent() })
    expect(sw(w).exists()).toBe(true)
    expect(sw(w).attributes('aria-checked')).toBe('false')
    expect(exact(w, 'product-analytics-switch-label')).toBe(TEXT.switch)
    expect(exact(w, 'product-analytics-switch-line')).toBe(TEXT.off)
    expect(w.find('b').exists()).toBe(false)
    expect(w.text()).not.toContain(TEXT.note.trim())
  })

  it('agreed: the switch is on and the on line is the served string, byte for byte', () => {
    const w = render({ on: true, consent: consent({ state: 'agreed' }) })
    expect(sw(w).attributes('aria-checked')).toBe('true')
    expect(exact(w, 'product-analytics-switch-line')).toBe(TEXT.on)
  })

  it('a person who needs no consent sees the served note as text, and no control', () => {
    const w = render({ on: true, consent: consent({ required: false }) })
    expect(exact(w, 'product-analytics-note')).toBe(TEXT.note)
    expect(w.find('a').exists()).toBe(false)
    expect(w.findAll('input, button, select, a, [role="switch"]')).toHaveLength(0)
  })

  it('switching sends the person\'s choice with the served version and hash', async () => {
    const sent = []
    facade._configure({ sendConsent: async (body) => { sent.push(body); return { data: {} } }, readConfig: async () => ({ data: {} }) })
    const w = render({ consent: consent() })
    await sw(w).trigger('click')
    await flushPromises()
    expect(sent).toEqual([{ agreed: true, version: 'fake-v1', sha256: SHA }])
  })

  it('409: the text is read again and the switch shows the recorded state', async () => {
    const store = useProductAnalyticsStore()
    const w = render({ consent: consent() })
    store.decide = vi.fn(async () => {
      store.consent = consent({ version: 'fake-v2', text: { ...TEXT, switch: 'new fake label' } })
      return { ok: false, status: 409, code: 'consent_text_changed' }
    })
    await sw(w).trigger('click')
    await flushPromises()
    expect(sw(w).attributes('aria-checked')).toBe('false')
    expect(exact(w, 'product-analytics-switch-label')).toBe('new fake label')
    expect(w.find('[data-testid="product-analytics-error"]').exists()).toBe(false)
  })

  it('a withdrawal not recorded: the switch stays off here and says it was not saved', async () => {
    const store = useProductAnalyticsStore()
    const w = render({ on: true, consent: consent({ state: 'agreed' }) })
    store.decide = vi.fn(async () => ({ ok: false, status: 502, code: 'consent_not_recorded' }))
    await sw(w).trigger('click')
    await flushPromises()
    expect(store.decide).toHaveBeenCalledWith(false)
    expect(sw(w).attributes('aria-checked')).toBe('false')
    expect(w.get('[data-testid="product-analytics-error"]').text()).toBe('Could not save the setting.')
  })
})
