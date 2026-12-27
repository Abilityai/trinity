/**
 * ADDON-001 — the pure helpers behind the add-on settings form and nav links.
 */
import { describe, expect, it } from 'vitest'
import {
  addonNavLinks,
  changedValues,
  coerce,
  fieldError,
  formFields,
  initialDraft,
  renderablePanelBlocks,
} from '@/utils/addons'
import { buildNavLinks } from '@/utils/navLinks'

const SCHEMA = {
  type: 'object',
  properties: {
    mode: { type: 'string', enum: ['enforce', 'observe'], title: 'Egress mode' },
    interval: { type: 'integer', minimum: 5, maximum: 1440, default: 60 },
    ratio: { type: 'number', minimum: 0, maximum: 1 },
    enabled: { type: 'boolean' },
    label: { type: 'string', maxLength: 5 },
    host: { type: 'string', readOnly: true },
  },
  required: ['mode'],
}

describe('formFields', () => {
  it('maps each property to a control in declaration order', () => {
    const f = formFields(SCHEMA)
    expect(f.map((x) => [x.key, x.control])).toEqual([
      ['mode', 'select'], ['interval', 'number'], ['ratio', 'number'],
      ['enabled', 'toggle'], ['label', 'text'], ['host', 'text'],
    ])
    expect(f[0].label).toBe('Egress mode')
    expect(f[1].label).toBe('Interval')
    expect(f[0].required).toBe(true)
    expect(f[5].readOnly).toBe(true)
  })
  it('is empty for a missing schema', () => {
    expect(formFields(undefined)).toEqual([])
  })
})

describe('initialDraft', () => {
  it('opens on the reported values, then the declared default', () => {
    const d = initialDraft(formFields(SCHEMA), { mode: 'observe' })
    expect(d.mode).toBe('observe')
    expect(d.interval).toBe(60)
    expect(d.enabled).toBe(false)
  })
})

describe('coerce + fieldError', () => {
  const fields = Object.fromEntries(formFields(SCHEMA).map((f) => [f.key, f]))
  it('turns a number input string into a number', () => {
    expect(coerce(fields.interval, '90')).toBe(90)
    expect(coerce(fields.interval, '')).toBe('')
  })
  it.each([
    ['interval', 1, 'At least 5.'],
    ['interval', 2000, 'At most 1440.'],
    ['interval', 1.5, 'whole number'],
    ['interval', '', 'whole number'],
    ['ratio', 'x', 'number'],
    ['label', 'toolong', 'At most 5 characters.'],
    ['mode', 'chaos', 'Choose one of'],
  ])('names the problem for %s=%s', (key, value, msg) => {
    expect(fieldError(fields[key], value)).toContain(msg)
  })
  it('accepts valid values and never flags a read-only field', () => {
    expect(fieldError(fields.interval, 60)).toBe('')
    expect(fieldError(fields.ratio, 0.5)).toBe('')
    expect(fieldError(fields.host, 12)).toBe('')
  })
})

describe('changedValues', () => {
  it('returns only writable keys that differ', () => {
    const f = formFields(SCHEMA)
    const out = changedValues(f, { mode: 'enforce', host: 'a', interval: 60 }, { mode: 'observe', host: 'b', interval: 60 })
    expect(out).toEqual({ mode: 'observe' })
  })
})

describe('renderablePanelBlocks', () => {
  it('drops kinds an add-on may not use, defensively', () => {
    const out = renderablePanelBlocks({ blocks: [{ kind: 'kpi' }, { kind: 'html' }, { kind: 'image' }, null, { kind: 'table' }] })
    expect(out.map((b) => b.kind)).toEqual(['kpi', 'table'])
  })
})

describe('add-on nav links', () => {
  const addons = [
    { id: 'host-guard', nav: { label: 'Host Guard' } },
    { id: 'quiet' },
    { id: 'Bad Id', nav: { label: 'x' } },
  ]
  it('links only add-ons that declare nav, with a valid id', () => {
    expect(addonNavLinks(addons, '/addons/host-guard')).toEqual([
      { id: 'addon:host-guard', label: 'Host Guard', to: '/addons/host-guard', active: true },
    ])
  })
  it('come after every built-in link so they overflow first', () => {
    const links = buildNavLinks({ path: '/', addonLinks: addonNavLinks(addons, '/') })
    expect(links.at(-1).id).toBe('addon:host-guard')
    expect(links.findIndex((l) => l.id === 'workspace')).toBeLessThan(links.length - 1)
  })
  it('add nothing by default', () => {
    expect(buildNavLinks({ path: '/' }).some((l) => l.id.startsWith('addon:'))).toBe(false)
  })
})
