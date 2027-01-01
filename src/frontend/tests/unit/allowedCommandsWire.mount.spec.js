// @vitest-environment jsdom
/**
 * "Commands for everyone" over the REAL agents store (trinity-enterprise#1637).
 *
 * The section's own spec replaces the store, so it says nothing about what
 * goes over the wire. Here only the HTTP client is replaced: the section is
 * mounted, and the requests are read as the backend would receive them: the
 * route, the verb, and a body that carries the whole list plus the counter of
 * the list that was changed.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const http = vi.hoisted(() => {
  const calls = []
  const stored = { seq: 3, entries: [{ program: 'tools/report/run.sh', script: null, options: [] }] }
  const answer = () => ({
    data: {
      agent_name: 'scout', seq: stored.seq, revision: 'abc', running: true, supported: true, applied: true,
      restart_required: false, limits: { max_entries: 20 },
      entries: stored.entries.map((e) => ({ ...e, state: 'ok', folders: ['tools/report/'] })),
    },
  })
  const client = {
    get: async (url, config) => { calls.push({ verb: 'GET', url, config }); return answer() },
    put: async (url, body, config) => {
      calls.push({ verb: 'PUT', url, body, config })
      stored.entries = body.entries
      stored.seq += 1
      return answer()
    },
    defaults: { headers: { common: {} } },
    interceptors: { request: { use() {} }, response: { use() {} } },
  }
  client.create = () => client
  return { calls, client }
})
vi.mock('axios', () => ({ default: http.client }))
vi.mock('../../src/api', () => ({ default: http.client }))

import AllowedCommandsSection from '../../src/components/agent-settings/AllowedCommandsSection.vue'

let wrapper
beforeEach(() => {
  setActivePinia(createPinia())
  http.calls.length = 0
})
afterEach(() => wrapper?.unmount())

const find = (id) => document.body.querySelector(`[data-testid="${id}"]`)

describe('what the section sends', () => {
  it('reads the list from the agent route and saves the whole list with its counter', async () => {
    wrapper = mount(AllowedCommandsSection, {
      props: { agentName: 'scout', runtime: 'claude-code' }, attachTo: document.body,
    })
    await flushPromises()
    expect(http.calls.map((c) => [c.verb, c.url])).toEqual([['GET', '/api/agents/scout/allowed-commands']])
    expect(http.calls[0].config).toHaveProperty('headers')

    find('allowed-commands-add').click()
    await flushPromises()
    const input = find('allowed-commands-program')
    input.value = 'tools/export/run.sh'
    input.dispatchEvent(new Event('input'))
    await flushPromises()
    find('allowed-commands-save').click()
    await flushPromises()

    const put = http.calls[1]
    expect([put.verb, put.url]).toEqual(['PUT', '/api/agents/scout/allowed-commands'])
    expect(put.body).toEqual({
      entries: [
        { program: 'tools/report/run.sh', script: null, options: [] },
        { program: 'tools/export/run.sh', script: null, options: [] },
      ],
      seq: 3,
    })
    expect(put.config).toHaveProperty('headers')
    expect(document.body.querySelectorAll('[data-testid="allowed-commands-entry"]')).toHaveLength(2)
  })
})
