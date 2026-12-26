// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1753: the optional second MCP address in
 * Settings, mounted. The refusals are the backend's own words.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import api from '../../src/api'
import ClaudeAddressPanel from '../../src/components/settings/ClaudeAddressPanel.vue'

const URL = '/api/enterprise/mcp-sign-in/address'
const SECOND = 'https://tunnel.example.com/mcp'

async function open(address = null) {
  vi.spyOn(api, 'get').mockResolvedValue({ data: { address } })
  const w = mount(ClaudeAddressPanel)
  await flushPromises()
  return w
}
const field = (w) => w.get('input')
const button = (w, name) => w.findAll('button').find((b) => b.text() === name)

describe('ClaudeAddressPanel', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.restoreAllMocks()
  })

  it('has the approved words and starts with what is saved', async () => {
    const w = await open(SECOND)
    expect(w.text()).toContain('Address for Claude connectors (optional)')
    expect(w.text()).toContain('Fill this in if claude.ai reaches Trinity through a different address, such as a tunnel. It must start with https:// and end with /mcp.')
    expect(field(w).element.value).toBe(SECOND)
    expect(button(w, 'Save').attributes('disabled')).toBeDefined()
  })

  it('saves, and shows the address as it was stored', async () => {
    const put = vi.spyOn(api, 'put').mockResolvedValue({ data: { address: SECOND } })
    const w = await open()
    expect(button(w, 'Clear')).toBeUndefined()
    await field(w).setValue(`${SECOND}/`)
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenCalledWith(URL, { address: `${SECOND}/` })
    expect(field(w).element.value).toBe(SECOND)
    expect(w.text()).toContain('Saved.')
    expect(button(w, 'Clear')).toBeDefined()
  })

  it('shows the reason beside the field and keeps what was typed', async () => {
    const reason = 'This is the same host as the main address. Use another host, or leave it empty.'
    vi.spyOn(api, 'put').mockRejectedValue({ response: { status: 422, data: { detail: reason } } })
    const w = await open()
    await field(w).setValue('https://main.example.com/mcp')
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain(reason)
    expect(field(w).element.value).toBe('https://main.example.com/mcp')
    expect(w.text()).not.toContain('Saved.')
    await field(w).setValue(SECOND)
    expect(w.text()).not.toContain(reason)
  })

  it('a fault without a reason is said too', async () => {
    vi.spyOn(api, 'put').mockRejectedValue(new Error('network'))
    const w = await open()
    await field(w).setValue(SECOND)
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain("The address couldn't be saved. Try again.")
  })

  it('clears', async () => {
    const del = vi.spyOn(api, 'delete').mockResolvedValue({ data: { address: null } })
    const w = await open(SECOND)
    await button(w, 'Clear').trigger('click')
    await flushPromises()
    expect(del).toHaveBeenCalledWith(URL)
    expect(field(w).element.value).toBe('')
    expect(button(w, 'Clear')).toBeUndefined()
  })

  it('an address that could not be read is not shown as empty', async () => {
    const get = vi.spyOn(api, 'get').mockRejectedValue(new Error('x'))
    const w = mount(ClaudeAddressPanel)
    await flushPromises()
    expect(w.find('input').exists()).toBe(false)
    expect(w.text()).toContain("The address couldn't be read.")
    get.mockResolvedValue({ data: { address: SECOND } })
    await button(w, 'Try again').trigger('click')
    await flushPromises()
    expect(field(w).element.value).toBe(SECOND)
  })
})
