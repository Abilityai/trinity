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
    .filter((a) => !a.state || a.state === 'enabled')
    .map((a) => ({
      id: `addon:${a.id}`,
      label: a.nav.label,
      to: `/addons/${a.id}`,
      active: path === `/addons/${a.id}`,
    }))
}


// --- ADDON-002: state, capabilities, hooks ---------------------------------

/** One badge per state (a badge answers one question). */
export function addonStateBadge(state) {
  switch (state) {
    case 'enabled': return { label: 'Enabled', variant: 'success' }
    case 'disabled': return { label: 'Disabled', variant: 'neutral' }
    case 'pending_approval': return { label: 'Needs approval', variant: 'warning' }
    case 'approval_stale': return { label: 'Re-approval needed', variant: 'warning' }
    case 'incompatible': return { label: 'Incompatible', variant: 'danger' }
    default: return { label: 'Enabled', variant: 'success' } // a v1 summary carries no state
  }
}

export function addonHealthBadge(health) {
  if (!health) return null
  switch (health.status) {
    case 'ok': return { label: 'Healthy', variant: 'success' }
    case 'degraded': return { label: 'Degraded', variant: 'warning' }
    case 'down': return { label: 'Down', variant: 'danger' }
    default: return null
  }
}

export function isAddonEnabled(addon) {
  return !addon?.state || addon.state === 'enabled'
}

/** Whether the admin control should read "Approve" rather than "Enable". */
export function needsApproval(addon) {
  return addon?.state === 'pending_approval' || addon?.state === 'approval_stale'
}

const EVENT_WORDS = {
  'audit.recorded': 'every audit log entry',
  'agent.started': 'agent starts',
  'execution.finished': 'finished executions',
  'ask.created': 'new asks',
  'attention.raised': 'attention events',
}

const SITE_WORDS = {
  'agent.start': 'starting an agent',
  'channel.outbound': 'sending an outbound channel message',
  'execution.dispatch': 'dispatching a task',
  'credentials.inject': 'injecting credentials',
}

export function siteLabel(site) {
  return SITE_WORDS[site] || site
}

/** What granting this add-on lets it do, in plain words — shown before approval. */
export function capabilityLines(addon) {
  const out = []
  const ev = addon?.events?.types || []
  if (ev.length) out.push(`Receives ${ev.map((e) => EVENT_WORDS[e.type] || e.type).join(', ')} (signed, asynchronous).`)
  for (const h of addon?.policy_hooks || []) {
    if (hookMode(h) === 'observe') {
      out.push(`Checks ${siteLabel(h.site)} in observe mode: its decisions are recorded and never block.`)
    } else {
      out.push(`Can refuse ${siteLabel(h.site)}; if it does not answer within ${h.timeout_ms} ms, the action is ${h.effective_failure_mode === 'fail_open' ? 'allowed' : 'refused'}.`)
    }
  }
  const tools = addon?.agent_tools || []
  if (tools.length) out.push(`Offers ${tools.length} tool${tools.length === 1 ? '' : 's'} to agents: ${tools.map((t) => t.name).join(', ')}.`)
  const scopes = addon?.capabilities || []
  if (scopes.includes('reports')) out.push('Publishes reports onto agents.')
  if (scopes.includes('platform')) out.push('Can trigger an emergency stop: pauses schedules and stops every non-system agent.')
  return out
}

/** A hook's approved mode: 'enforce' only when the admin chose it, else 'observe'. */
export function hookMode(hook) {
  return hook?.mode === 'enforce' ? 'enforce' : 'observe'
}

/** Rows for the hook table; a fail-open security hook is flagged. */
export function hookRows(addon) {
  return (addon?.policy_hooks || []).map((h) => ({
    site: h.site,
    label: siteLabel(h.site),
    timeoutMs: h.timeout_ms,
    mode: h.effective_failure_mode,
    enforce: hookMode(h) === 'enforce',
    risky: h.security && h.effective_failure_mode === 'fail_open',
    wired: !!h.wired,
    observed: observedLine(h),
  }))
}

/** `{site: mode}` for every hook — the current modes with `changes` applied. */
export function hookModesFor(addon, changes = {}) {
  const out = {}
  for (const h of addon?.policy_hooks || []) out[h.site] = changes[h.site] || hookMode(h)
  return out
}

/** The admin's failure-mode overrides, so a mode change keeps them; null when none. */
export function failureModeOverrides(addon) {
  const out = {}
  for (const h of addon?.policy_hooks || []) {
    if (h.failure_mode_override === 'fail_open' || h.failure_mode_override === 'fail_closed') out[h.site] = h.failure_mode_override
  }
  return Object.keys(out).length ? out : null
}

/** What an observe-mode hook would have refused, as one line; '' when nothing. */
export function observedLine(hook) {
  const o = hook?.observed
  if (!o || (!o.would_deny && !o.errors)) return ''
  const parts = []
  if (o.would_deny) parts.push(`Would have refused ${o.would_deny}`)
  if (o.errors) parts.push(`no decision ${o.errors}`)
  if (o.last_reason) parts.push(`last: ${o.last_reason}${o.last_agent ? ` (${o.last_agent})` : ''}`)
  return parts.join(' · ')
}
