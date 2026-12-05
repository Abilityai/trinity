/**
 * Add-on surface helpers (ADDON-001) — pure, so vitest covers them in node.
 *
 * An add-on's settings form is rendered from the JSON-Schema subset the backend
 * already validated at manifest load (`models.AddonSettingsSchema`). These
 * helpers turn that schema into field descriptors, check a draft the same way the
 * backend will (so a bad value is named before the request), and work out which
 * keys actually changed. The backend re-validates every write; this is the
 * client-side pre-check principle 17 asks for, not the gate.
 */

export const ADDON_ICONS = ['puzzle', 'shield', 'gauge', 'lock', 'chart', 'server']

/** The kinds a panel may carry. Mirrors ADDON_BLOCK_KINDS in models.py. */
export const ADDON_BLOCK_KINDS = ['table', 'kpi', 'markdown', 'timeline', 'json', 'chart', 'diagram']

/** Drop anything a panel answer should not carry, defensively, before render. */
export function renderablePanelBlocks(panel) {
  const blocks = Array.isArray(panel?.blocks) ? panel.blocks : []
  return blocks.filter((b) => b && typeof b === 'object' && ADDON_BLOCK_KINDS.includes(b.kind))
}

/**
 * Field descriptors from a schema, in declaration order.
 * @returns {Array<{key,type,control,label,help,options,min,max,maxLength,readOnly,required}>}
 */
export function formFields(schema) {
  const props = schema && typeof schema === 'object' ? schema.properties || {} : {}
  const required = new Set(Array.isArray(schema?.required) ? schema.required : [])
  return Object.entries(props).map(([key, p]) => {
    const type = p?.type
    let control = 'text'
    if (type === 'boolean') control = 'toggle'
    else if (type === 'integer' || type === 'number') control = 'number'
    else if (Array.isArray(p?.enum)) control = 'select'
    return {
      key,
      type,
      control,
      label: p?.title || humanize(key),
      help: p?.description || '',
      options: Array.isArray(p?.enum) ? p.enum : null,
      min: typeof p?.minimum === 'number' ? p.minimum : null,
      max: typeof p?.maximum === 'number' ? p.maximum : null,
      maxLength: typeof p?.maxLength === 'number' ? p.maxLength : null,
      readOnly: p?.readOnly === true,
      required: required.has(key),
      default: p?.default,
    }
  })
}

export function humanize(key) {
  const s = String(key || '').replace(/[_-]+/g, ' ').trim()
  return s ? s[0].toUpperCase() + s.slice(1) : ''
}

/** The draft a form opens with: current values, else the declared default (principle 3). */
export function initialDraft(fields, values = {}) {
  const draft = {}
  for (const f of fields) {
    if (values && Object.prototype.hasOwnProperty.call(values, f.key)) draft[f.key] = values[f.key]
    else if (f.default !== undefined && f.default !== null) draft[f.key] = f.default
    else draft[f.key] = f.control === 'toggle' ? false : f.control === 'select' ? f.options?.[0] ?? '' : ''
  }
  return draft
}

/** Coerce what an input produced into the schema type (number inputs give strings). */
export function coerce(field, raw) {
  if (field.control === 'toggle') return raw === true
  if (field.control === 'number') {
    if (raw === '' || raw === null || raw === undefined) return ''
    const n = Number(raw)
    return Number.isFinite(n) ? n : raw
  }
  return raw == null ? '' : String(raw)
}

/** The error a value would get from the backend, or '' — named, with the fix. */
export function fieldError(field, value) {
  if (field.readOnly) return ''
  if (field.control === 'toggle') return typeof value === 'boolean' ? '' : 'Choose on or off.'
  if (field.control === 'number') {
    if (value === '' || typeof value !== 'number' || !Number.isFinite(value)) {
      return field.type === 'integer' ? 'Enter a whole number, for example 60.' : 'Enter a number, for example 1.5.'
    }
    if (field.type === 'integer' && !Number.isInteger(value)) return 'Enter a whole number, for example 60.'
    if (field.min !== null && value < field.min) return `At least ${field.min}.`
    if (field.max !== null && value > field.max) return `At most ${field.max}.`
    return ''
  }
  if (typeof value !== 'string') return 'Enter text.'
  if (field.options && !field.options.includes(value)) return `Choose one of: ${field.options.join(', ')}.`
  if (field.maxLength !== null && value.length > field.maxLength) return `At most ${field.maxLength} characters.`
  return ''
}

/** Keys whose draft differs from what the add-on reported, writable ones only. */
export function changedValues(fields, values = {}, draft = {}) {
  const out = {}
  for (const f of fields) {
    if (f.readOnly) continue
    if (draft[f.key] !== (values || {})[f.key]) out[f.key] = draft[f.key]
  }
  return out
}

/** Nav links for add-ons that declare `nav`, appended after the built-in ones. */
export function addonNavLinks(addons = [], path = '/') {
  return (Array.isArray(addons) ? addons : [])
    .filter((a) => a && a.nav && a.nav.label && /^[a-z][a-z0-9-]{1,31}$/.test(a.id))
    .map((a) => ({
      id: `addon:${a.id}`,
      label: a.nav.label,
      to: `/addons/${a.id}`,
      active: path === `/addons/${a.id}`,
    }))
}
