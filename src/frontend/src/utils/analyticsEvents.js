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

/**
 * The SDK's own `$` properties that may leave, reviewed one by one against
 * the pinned SDK build. Every other `$` key is dropped, in the event and in
 * both person bags. `productAnalyticsRealSdk.spec.js` runs the real SDK and
 * fails on any `$` key that is in neither this list nor `SDK_DROPPED`, so a
 * version bump that adds one cannot pass unreviewed.
 *
 * Kept: what ingestion needs to place an event in a session, a page view and
 * a recording; the clicked elements (cut down to tag and position) and the
 * recording and heatmap payloads (masked); the URL and path (rewritten to the
 * route template); and coarse device classes.
 */
export const SDK_PROPERTIES = Object.freeze([
  '$lib', '$lib_version', '$insert_id', '$time',
  '$session_id', '$window_id', '$pageview_id', '$prev_pageview_id', '$prev_pageview_duration', '$prev_pageview_pathname',
  '$is_identified', '$process_person_profile',
  '$current_url', '$pathname',
  '$os', '$browser', '$browser_version', '$device_type',
  '$screen_height', '$screen_width', '$viewport_height', '$viewport_width',
  '$event_type', '$ce_version', '$elements', '$elements_chain',
  '$snapshot_bytes', '$snapshot_data', '$heatmap_data',
])

/**
 * The SDK's `$` properties seen from the pinned build and dropped: every key
 * that carries a host (one of them is the relay address with its ticket),
 * the raw user agent, language and time zone, every identifier other than
 * the person's own id, referrers and campaign parameters, the first-touch
 * person properties, and the SDK's debug and configuration reports.
 */
export const SDK_DROPPED = Object.freeze([
  // Hosts. `$lib_custom_api_host` is the relay address, ticket included.
  '$host', '$session_entry_host', '$lib_custom_api_host', '$snapshot_host',
  // Fingerprinting and location signals.
  '$raw_user_agent', '$browser_language', '$browser_language_prefix', '$timezone', '$timezone_offset',
  // Identifiers beside the person's own id.
  '$device_id', '$user_id', '$anon_distinct_id', '$last_posthog_reset',
  // Where the person came from.
  '$referrer', '$referring_domain',
  '$session_entry_url', '$session_entry_pathname', '$session_entry_referrer', '$session_entry_referring_domain',
  // First-touch person properties (`$set_once`).
  '$initial_current_url', '$initial_host', '$initial_pathname', '$initial_referrer', '$initial_referring_domain',
  '$initial_utm_source', '$initial_utm_medium', '$initial_utm_campaign', '$initial_utm_content', '$initial_utm_term',
  '$initial_gad_source', '$initial_mc_cid', '$initial_gclid', '$initial_gclsrc', '$initial_dclid', '$initial_gbraid',
  '$initial_wbraid', '$initial_fbclid', '$initial_msclkid', '$initial_twclid', '$initial_li_fat_id', '$initial_igshid',
  '$initial_ttclid', '$initial_rdt_cid', '$initial_epik', '$initial_qclid', '$initial_sccid', '$initial_oppref',
  '$initial_bfcid', '$initial_irclid', '$initial__kx',
  // The SDK reporting on itself.
  '$sdk_dist_channel', '$config_defaults', '$initialization_time', '$configured_session_timeout_ms',
  '$lib_rate_limit_remaining_tokens', '$recording_status', '$session_recording_start_reason',
  '$autocapture_disabled_server_side', '$web_vitals_enabled_server_side', '$dead_clicks_enabled_server_side',
  '$exception_capture_enabled_server_side',
  '$debug_first_full_snapshot_timestamp', '$sdk_debug_extensions_init_method', '$sdk_debug_extensions_init_time_ms',
  '$sdk_debug_replay_event_trigger_status', '$sdk_debug_replay_linked_flag_trigger_status',
  '$sdk_debug_replay_url_trigger_status', '$sdk_debug_replay_flush_hold_reason', '$sdk_debug_replay_internal_buffer_length',
  '$sdk_debug_replay_internal_buffer_size', '$sdk_debug_session_start', '$sdk_debug_replay_flushed_size',
  '$sdk_debug_replay_rrweb_error', '$sdk_debug_rrweb_attached', '$sdk_debug_rrweb_start_attempted',
])

const KEPT = new Set(SDK_PROPERTIES)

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
 * else the event with only allowed properties left: ours by their schema,
 * the SDK's `$` ones by `SDK_PROPERTIES`. The kept URL properties are then
 * rewritten by the SDK chunk.
 */
export function admit(event) {
  if (!event || typeof event !== 'object' || typeof event.event !== 'string') return null
  const name = event.event
  const ours = isListed(name)
  if (!ours && !SDK_EVENTS.includes(name)) return null
  const schema = ours ? EVENTS[name] : {}
  const props = {}
  for (const [key, value] of Object.entries(event.properties || {})) {
    if (key.startsWith('$')) { if (KEPT.has(key)) props[key] = value }
    else if (SDK_PLAIN_PROPERTIES.includes(key)) props[key] = value
    else if (Object.prototype.hasOwnProperty.call(schema, key) && schema[key](shaped(schema[key], value))) props[key] = shaped(schema[key], value)
    else if (Object.prototype.hasOwnProperty.call(SUPER_PROPERTIES, key) && SUPER_PROPERTIES[key](value)) props[key] = value
  }
  const out = { ...event, properties: props }
  // Person properties: none. Nothing of ours describes a person, and every
  // `$` person property the SDK sets is a first-touch or device trace.
  for (const bag of ['$set', '$set_once']) {
    if (out[bag] && typeof out[bag] === 'object') {
      out[bag] = {}
    }
  }
  return out
}
