// @vitest-environment jsdom
/**
 * #5568 — what the agent page itself adds to Settings, shallow-mounted over a
 * fake backend:
 *
 *   - the "saved" message sits on an opaque ground in both themes, and its text
 *     clears AA on it, for all four kinds (it floats over the page's own text);
 *   - "Find a setting" gets the own-provider row's words only for an agent that
 *     has the row.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'
import resolveConfig from 'tailwindcss/resolveConfig'
import tailwindConfig from '../../tailwind.config.js'
import { AA_NORMAL, ratio } from './helpers/contrast.js'

const backend = vi.hoisted(() => {
  // uPlot (pulled in by a chart panel) probes this at import time.
  window.matchMedia = () => ({
    matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  })
  const state = { agent: null }
  const request = async (url) => ({ data: /^\/api\/agents\/[^/]+$/.test(String(url)) ? { ...state.agent } : {} })
  return { state, client: { get: request, post: request, put: request, patch: request, delete: request } }
})

vi.mock('../../src/api', () => ({ default: backend.client }))
vi.mock('axios', () => {
  const instance = {
    ...backend.client,
    defaults: { headers: { common: {} } },
    interceptors: { request: { use() {} }, response: { use() {} } },
  }
  instance.create = () => instance
  return { default: instance }
})
vi.mock('../../src/utils/websocket', () => ({
  useWebSocket: () => ({ connect() {}, on() {}, off() {} }),
}))

import AgentDetail from '../../src/views/AgentDetail.vue'
import AgentSettingsHome from '../../src/components/agent-settings/AgentSettingsHome.vue'
import GeneralPane from '../../src/components/agent-settings/GeneralPane.vue'
import { filterSections } from '../../src/utils/agentSettings'

const Blank = { render: () => h('div') }
// The real one renders the pane through its scoped slot; a plain stub would not.
const SettingsHomeStub = {
  name: 'AgentSettingsHome',
  props: ['sections'],
  setup: (_props, { slots }) => () => h('div', slots.default?.({ section: 'general' })),
}
const COLORS = resolveConfig(tailwindConfig).theme.colors

let wrapper
beforeEach(() => localStorage.clear())
afterEach(() => wrapper?.unmount())

async function openSettings(agent = {}) {
  backend.state.agent = { name: 'alpha', status: 'stopped', can_share: true, runtime: 'opencode', ...agent }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', name: 'Dashboard', component: Blank },
      { path: '/agents/:name', name: 'AgentDetail', component: Blank },
    ],
  })
  await router.push('/agents/alpha?tab=settings')
  const pinia = createPinia()
  setActivePinia(pinia)
  wrapper = shallowMount(AgentDetail, { global: { plugins: [router, pinia], stubs: { AgentSettingsHome: SettingsHomeStub, NotificationToast: false } } })
  await flushPromises()
}

/** `bg-status-success-100` / `dark:bg-gray-800/50` → the colour and its opacity suffix. */
function utility(classes, prefix) {
  const found = classes.filter((c) => c.startsWith(prefix) && /-\d+(\/\d+)?$/.test(c))
  expect(found, `${prefix}* on the message`).toHaveLength(1)
  const [, family, shade, alpha] = found[0].slice(prefix.length).match(/^(.+)-(\d+)(?:\/(\d+))?$/)
  return { hex: COLORS[family][shade], alpha }
}

describe('the page\'s "saved" message', () => {
  it.each(['success', 'info', 'warning', 'error'])('%s: opaque in both themes, with readable text', async (type) => {
    await openSettings()
    wrapper.findComponent(GeneralPane).props('notify')('Provider saved.', type)
    await flushPromises()
    const message = wrapper.get(type === 'error' ? '[role="alert"]' : '[role="status"]')
    expect(message.text()).toContain('Provider saved.')
    for (const theme of ['', 'dark:']) {
      const ground = utility(message.classes(), `${theme}bg-`)
      const ink = utility(message.classes(), `${theme}text-`)
      expect(ground.alpha, `${theme || 'light:'} the ground lets the page through`).toBeUndefined()
      expect(ratio(ink.hex, ground.hex)).toBeGreaterThanOrEqual(AA_NORMAL)
    }
  })

  // trinity#3274: "waiting for approval" was drawn red, as if the run had failed.
  it('info is drawn in the info colours, not as an error', async () => {
    await openSettings()
    wrapper.findComponent(GeneralPane).props('notify')('Waiting for approval.', 'info')
    await flushPromises()
    const classes = wrapper.get('[role="status"]').classes()
    expect(utility(classes, 'bg-').hex).toBe(COLORS['status-info'][100])
    expect(utility(classes, 'dark:bg-').hex).toBe(COLORS['status-info'][900])
  })
})

describe('"Find a setting" on the agent page', () => {
  const found = (word) => filterSections(wrapper.findComponent(AgentSettingsHome).props('sections'), word).map((s) => s.id)

  it('finds the own-provider row on an OpenCode agent', async () => {
    await openSettings()
    expect(found('provider')).toEqual(['general'])
    expect(found('bedrock')).toEqual(['general'])
  })

  it('does not find it on an agent without the row', async () => {
    await openSettings({ runtime: 'claude-code' })
    expect(found('bedrock')).toEqual([])
    expect(found('timeout')).toEqual(['general'])
  })
})
