/**
 * trinity-enterprise#1872 — the one list of what product analytics may send.
 *
 * `clean()` is what `track()` sends; `admit()` is what the SDK chunk's
 * `before_send` lets out. Both drop an unlisted event, an unlisted property
 * and a value of the wrong shape.
 */
import { describe, it, expect } from 'vitest'
import { EVENTS, HELP_TABS, SDK_EVENTS, SDK_PROPERTIES, SDK_DROPPED, admit, clean, isListed } from '../../src/utils/analyticsEvents'

const PLAN = ['$pageview', 'assistant_opened', 'assistant_message_sent', 'agent_created', 'agent_opened', 'chat_sent',
  'schedule_created', 'channel_connected', 'credential_added', 'file_opened', 'settings_opened',
  'subscription_page_opened', 'subscription_started', 'private_access_asked', 'help_opened']
const RULING_6 = ['workflow_created', 'workflow_run_started', 'workflow_approval_decided', 'workflow_run_ended',
  'workspace_topic_opened', 'deliverable_opened', 'inbox_item_answered', 'canvas_opened', 'voice_started']

describe('the registry', () => {
  it('lists exactly the plan\'s 15 events and ruling 6\'s nine', () => {
    expect(Object.keys(EVENTS).sort()).toEqual([...PLAN, ...RULING_6].sort())
  })

  it('carries no free-text property: every check refuses a sentence', () => {
    const sentence = 'Contact jane@example.com about agent acme-secret'
    for (const [name, schema] of Object.entries(EVENTS)) {
      for (const [prop, check] of Object.entries(schema)) {
        expect(check(sentence), `${name}.${prop}`).toBe(false)
      }
    }
  })
})

describe('clean — what track() sends', () => {
  it('refuses an unlisted event', () => {
    expect(isListed('agent_deleted')).toBe(false)
    expect(clean('agent_deleted', { x: 1 })).toBeNull()
    expect(clean('$autocapture', {})).toBeNull()
  })

  it('keeps listed properties with the right shape, drops the rest', () => {
    expect(clean('agent_created', { source: 'template', agent_count: 3, name: 'acme', email: 'a@b.c' }))
      .toEqual({ source: 'template', agent_count: 3 })
  })

  it.each([
    ['agent_created', { source: 'github' }],
    ['agent_created', { agent_count: -1 }],
    ['agent_created', { agent_count: 1.5 }],
    ['agent_created', { agent_count: '3' }],
    ['chat_sent', { surface: 'portal' }],
    ['workflow_approval_decided', { decision: 'maybe' }],
    ['workflow_run_ended', { outcome: 'cancelled' }],
    ['settings_opened', { tab: 'General Settings' }],
    ['$pageview', { screen: '/agents/acme-secret' }],
  ])('drops a value of the wrong shape: %s %j', (name, props) => {
    expect(clean(name, props)).toEqual({})
  })
})

describe('help_opened.tab — a closed list of the help tabs (review #7)', () => {
  it('is exactly the help widget\'s four tabs', () => {
    expect([...HELP_TABS]).toEqual(['ask', 'bug', 'feature', 'feedback'])
  })

  it.each(HELP_TABS)('a listed tab is sent as itself: %s', (tab) => {
    expect(clean('help_opened', { tab })).toEqual({ tab })
    expect(admit({ event: 'help_opened', properties: { tab } }).properties).toEqual({ tab })
  })

  it.each(['schedules', 'billing', 'acme-secret', 'Ask', '', 42, null])('any other value is sent as other: %j', (tab) => {
    expect(clean('help_opened', { tab })).toEqual({ tab: 'other' })
    expect(admit({ event: 'help_opened', properties: { tab } }).properties).toEqual({ tab: 'other' })
  })

  it('no tab given: nothing sent for it', () => {
    expect(clean('help_opened', {})).toEqual({})
  })
})

describe('admit — what before_send lets out', () => {
  it('drops an unlisted custom event and an SDK event not on the short list', () => {
    expect(admit({ event: 'something_custom', properties: {} })).toBeNull()
    for (const name of ['$exception', '$web_vitals', '$dead_click', '$feature_flag_called', '$pageleave', '$opt_in'])
      expect(admit({ event: name, properties: {} }), name).toBeNull()
    for (const name of SDK_EVENTS) expect(admit({ event: name, properties: {} }), name).not.toBeNull()
  })

  it('drops unlisted properties of ours, keeps the SDK\'s own for the rewrite', () => {
    const out = admit({ event: 'chat_sent', properties: { surface: 'agent', message: 'hi', $current_url: 'x', instance_id: 'inst-1' } })
    expect(out.properties).toEqual({ surface: 'agent', $current_url: 'x', instance_id: 'inst-1' })
  })

  it('keeps the SDK\'s token and distinct id, which ingestion needs', () => {
    const out = admit({ event: 'chat_sent', properties: { token: 'k', distinct_id: 'p-ref', surface: 'agent' } })
    expect(out.properties).toEqual({ token: 'k', distinct_id: 'p-ref', surface: 'agent' })
  })

  it('keeps no person property, ours or the SDK\'s', () => {
    const out = admit({ event: '$identify', properties: {}, $set: { email: 'a@b.c', $browser: 'x' }, $set_once: { name: 'A', $initial_utm_source: 'x', $initial_host: 'h' } })
    expect(out.$set).toEqual({})
    expect(out.$set_once).toEqual({})
  })

  it('drops an SDK `$` property that is not on the reviewed list', () => {
    const out = admit({ event: 'chat_sent', properties: { surface: 'agent', $session_id: 's', $something_new: 'x', $raw_user_agent: 'ua' } })
    expect(out.properties).toEqual({ surface: 'agent', $session_id: 's' })
  })

  it('drops the four keys that carry a host, the relay address among them', () => {
    const props = { $host: 'h', $session_entry_host: 'h', $lib_custom_api_host: 'https://h/relay/t', $snapshot_host: 'h', $lib: 'web' }
    expect(admit({ event: '$snapshot', properties: props }).properties).toEqual({ $lib: 'web' })
    for (const key of ['$host', '$session_entry_host', '$lib_custom_api_host', '$snapshot_host']) {
      expect(SDK_PROPERTIES, key).not.toContain(key)
      expect(SDK_DROPPED, key).toContain(key)
    }
  })

  it('keeps every listed SDK property, and the two lists are frozen and disjoint', () => {
    const props = Object.fromEntries(SDK_PROPERTIES.map((k) => [k, 1]))
    expect(Object.keys(admit({ event: '$autocapture', properties: props }).properties).sort()).toEqual([...SDK_PROPERTIES].sort())
    expect(Object.isFrozen(SDK_PROPERTIES) && Object.isFrozen(SDK_DROPPED)).toBe(true)
    expect(SDK_PROPERTIES.filter((k) => SDK_DROPPED.includes(k))).toEqual([])
    for (const k of [...SDK_PROPERTIES, ...SDK_DROPPED]) expect(k.startsWith('$'), k).toBe(true)
  })

  it('refuses garbage', () => {
    expect(admit(null)).toBeNull()
    expect(admit({})).toBeNull()
    expect(admit({ event: 7 })).toBeNull()
  })
})
