/**
 * Product analytics: the one list of what may be sent (trinity-enterprise#1872).
 *
 * Every named action the operator app reports is an entry here, with the
 * properties it may carry and what shape each value must have. Nothing else
 * leaves: `clean()` drops an unlisted event, an unlisted property and a value
 * of the wrong shape, and the SDK chunk's `before_send` runs every event
 * through `admit()` before it is queued. Adding an event is one entry below.
 *
 * Values are enums, counts and screen or tab names only. No agent name, file
 * name, credential name, message, email or other free text, ever.
 *
 * The five funnel moments (link opened, setup completed, ...) are not here:
 * they are recorded once, server-side, by the private module's gateway half.
 */

const SLUG = /^[a-z][a-z0-9-]{0,31}$/
const SCREEN = /^[A-Za-z][A-Za-z0-9-]{0,47}$/
const MAX_COUNT = 100000

export const kinds = Object.freeze({
  /** A route name, e.g. `AgentDetail`. */
  screen: (v) => typeof v === 'string' && SCREEN.test(v),
  /** A tab or section key, e.g. `schedules`. */
  tab: (v) => typeof v === 'string' && SLUG.test(v),
  /** A whole number of things, never negative. */
  count: (v) => Number.isInteger(v) && v >= 0 && v <= MAX_COUNT,
})

const oneOf = (...values) => {
  const allowed = new Set(values)
  const check = (v) => typeof v === 'string' && allowed.has(v)
  check.values = Object.freeze([...values])
  return check
}

/** A closed list where any other value is sent as `other`, never dropped and never as given. */
const oneOfOrOther = (...values) => {
  const check = oneOf(...values, 'other')
  check.coerce = (v) => (check(v) ? v : 'other')
  return check
}

/** The help widget's tabs (`HelpChatWidget.vue`); `help_opened.tab` takes only these. */
export const HELP_TABS = Object.freeze(['ask', 'bug', 'feature', 'feedback'])

/** name → { property → check }. An empty object: the event carries nothing. */
export const EVENTS = Object.freeze({
  $pageview: { screen: kinds.screen, tab: kinds.tab },
  assistant_opened: { from: kinds.screen },
  assistant_message_sent: {},
  // agent_count: the fleet after a create from the page; created_count: how many one assistant build made.
  agent_created: { source: oneOf('assistant', 'template', 'blank'), agent_count: kinds.count, created_count: kinds.count },
  agent_opened: { tab: kinds.tab },
  chat_sent: { surface: oneOf('agent', 'assistant') },
  schedule_created: { schedule_count: kinds.count },
  channel_connected: { kind: oneOf('slack', 'telegram', 'whatsapp') },
  credential_added: {},
  file_opened: { kind: oneOf('text', 'image', 'pdf', 'other') },
  settings_opened: { tab: kinds.tab },
  subscription_page_opened: { from: kinds.screen },
  subscription_started: {},
  private_access_asked: {},
  help_opened: { tab: oneOfOrOther(...HELP_TABS) },
  // Workflows (operator ruling 6)
  workflow_created: {},
  workflow_run_started: {},
  workflow_approval_decided: { decision: oneOf('approved', 'rejected') },
  workflow_run_ended: { outcome: oneOf('finished', 'failed') },
  // The operator's own Workspace; never a client's session or a public link (ruling 6)
  workspace_topic_opened: {},
  deliverable_opened: {},
  inbox_item_answered: {},
  canvas_opened: {},
  voice_started: {},
})

/**
 * Events the SDK raises by itself that may pass: the recording, heatmap
 * points, masked autocapture and the identify call. Each still goes through
 * the URL rewrite in the SDK chunk. Every other `$` event is dropped.
 */
export const SDK_EVENTS = Object.freeze(['$snapshot', '$$heatmap', '$autocapture', '$rageclick', '$identify'])

/**
 * The SDK's own properties without a `$`: the project key (the SDK drops an
 * event whose `token` was removed) and the person's opaque reference.
 */
export const SDK_PLAIN_PROPERTIES = Object.freeze(['token', 'distinct_id'])

/** Properties of ours put on every event (registered once at start). */
export const SUPER_PROPERTIES = Object.freeze({ instance_id: (v) => typeof v === 'string' && /^[A-Za-z0-9_.:-]{1,128}$/.test(v) })

/** A property's value as it is sent: a closed-or-other list maps an unknown value to `other`. */
function shaped(check, value) {
  return typeof check.coerce === 'function' ? check.coerce(value) : value
}

export function isListed(name) {
  return Object.prototype.hasOwnProperty.call(EVENTS, name)
}

/**
 * The properties of a listed event as they may be sent, or null when the
 * event is not listed. Unlisted properties and values of the wrong shape are
 * dropped, not reported.
 */
export function clean(name, props) {
  if (typeof name !== 'string' || !isListed(name)) return null
  const schema = EVENTS[name]
  const out = {}
  if (props && typeof props === 'object') {
    for (const key of Object.keys(schema)) {
      if (!Object.prototype.hasOwnProperty.call(props, key)) continue
      const value = shaped(schema[key], props[key])
      if (schema[key](value)) out[key] = value
    }
  }
  return out
}

/**
 * The gate `before_send` applies to one outgoing event: null to drop it,
 * else the event with only allowed properties of ours left. The SDK's own
 * `$` properties are left for the URL rewrite to handle.
 */
export function admit(event) {
  if (!event || typeof event !== 'object' || typeof event.event !== 'string') return null
  const name = event.event
  const ours = isListed(name)
  if (!ours && !SDK_EVENTS.includes(name)) return null
  const schema = ours ? EVENTS[name] : {}
  const props = {}
  for (const [key, value] of Object.entries(event.properties || {})) {
    if (key.startsWith('$') || SDK_PLAIN_PROPERTIES.includes(key)) props[key] = value
    else if (Object.prototype.hasOwnProperty.call(schema, key) && schema[key](shaped(schema[key], value))) props[key] = shaped(schema[key], value)
    else if (Object.prototype.hasOwnProperty.call(SUPER_PROPERTIES, key) && SUPER_PROPERTIES[key](value)) props[key] = value
  }
  const out = { ...event, properties: props }
  // Person properties: only the SDK's own; nothing of ours describes a person.
  for (const bag of ['$set', '$set_once']) {
    if (out[bag] && typeof out[bag] === 'object') {
      out[bag] = Object.fromEntries(Object.entries(out[bag]).filter(([k]) => k.startsWith('$')))
    }
  }
  return out
}
