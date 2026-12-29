// @vitest-environment jsdom
/**
 * #3825 — the Settings password panel, mounted.
 *
 * Proves the store write (the fresh token replaces ours), the submit gate, and
 * that each named server refusal lands next to the field it is about.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { RouterLinkStub, flushPromises, mount as rawMount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import axios from 'axios'
import ChangePasswordPanel from '../../src/components/settings/ChangePasswordPanel.vue'
import { useAuthStore } from '../../src/stores/auth'
import { useEnterpriseStore } from '../../src/stores/enterprise'

const GOOD = 'New-Passw0rd-xyz!'

const mount = (component) => rawMount(component, { global: { stubs: { RouterLink: RouterLinkStub } } })

function fill(wrapper, current, next, confirm = next) {
  return Promise.all([
    wrapper.get('[data-testid="current-password"]').setValue(current),
    wrapper.get('[data-testid="new-password"]').setValue(next),
    wrapper.get('[data-testid="confirm-password"]').setValue(confirm),
  ])
}

function refusal(status, detail) {
  return Object.assign(new Error('refused'), { response: { status, data: { detail } } })
}

describe('ChangePasswordPanel', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.restoreAllMocks()
  })

  it('submits, swaps in the fresh token and clears the form', async () => {
    const put = vi.spyOn(axios, 'put').mockResolvedValue({
      data: { access_token: 'fresh-token', token_type: 'bearer', other_sessions_signed_out: true, admin_env_stale: true },
    })
    const auth = useAuthStore()
    auth.token = 'old-token'
    const wrapper = mount(ChangePasswordPanel)
    await fill(wrapper, 'Old-Passw0rd-xyz!', GOOD)
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(put).toHaveBeenCalledWith('/api/users/me/password', {
      current_password: 'Old-Passw0rd-xyz!', new_password: GOOD, revoke_api_keys: false,
    })
    expect(auth.token).toBe('fresh-token')
    expect(localStorage.getItem('token')).toBe('fresh-token')
    expect(wrapper.find('[data-testid="change-password-done"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="env-stale"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="sessions-not-signed-out"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="new-password"]').element.value).toBe('')
  })

  it('says so when the other sessions could not be signed out', async () => {
    vi.spyOn(axios, 'put').mockResolvedValue({
      data: { access_token: 't', other_sessions_signed_out: false, admin_env_stale: false },
    })
    const wrapper = mount(ChangePasswordPanel)
    await fill(wrapper, 'Old-Passw0rd-xyz!', GOOD)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.find('[data-testid="sessions-not-signed-out"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="env-stale"]').exists()).toBe(false)
  })

  it('will not submit a short or mismatched new password', async () => {
    const put = vi.spyOn(axios, 'put')
    const wrapper = mount(ChangePasswordPanel)
    const button = () => wrapper.get('[data-testid="change-password-submit"]').element

    await fill(wrapper, 'Old-Passw0rd-xyz!', 'short')
    expect(button().disabled).toBe(true)
    expect(wrapper.text()).toContain('Use at least 12 characters')

    await fill(wrapper, 'Old-Passw0rd-xyz!', GOOD, `${GOOD}x`)
    expect(button().disabled).toBe(true)
    expect(wrapper.text()).toContain("Doesn't match the new password.")

    await wrapper.get('form').trigger('submit')
    expect(put).not.toHaveBeenCalled()
  })

  it('puts a wrong current password on the current-password field and keeps the old token', async () => {
    vi.spyOn(axios, 'put').mockRejectedValue(refusal(400, { code: 'invalid_current_password', message: 'x' }))
    const auth = useAuthStore()
    auth.token = 'old-token'
    const wrapper = mount(ChangePasswordPanel)
    await fill(wrapper, 'Wrong-Passw0rd-1!', GOOD)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('The current password is wrong.')
    expect(auth.token).toBe('old-token')
    expect(wrapper.find('[data-testid="change-password-done"]').exists()).toBe(false)
  })

  it('lists the server\'s complexity reasons under the new password', async () => {
    vi.spyOn(axios, 'put').mockRejectedValue(refusal(422, {
      code: 'weak_password', message: 'x', errors: ['Must contain at least one digit (0-9)'],
    }))
    const wrapper = mount(ChangePasswordPanel)
    await fill(wrapper, 'Old-Passw0rd-xyz!', 'NoDigitsHere-abc!')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('Must contain at least one digit (0-9)')
  })

  it('shows a rate limit as a form error', async () => {
    vi.spyOn(axios, 'put').mockRejectedValue(refusal(429, { code: 'too_many_attempts', message: 'x' }))
    const wrapper = mount(ChangePasswordPanel)
    await fill(wrapper, 'Old-Passw0rd-xyz!', GOOD)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('[data-testid="inline-error"]').text()).toContain('Wait 15 minutes')
  })

  it('sends the opt-in and reports the keys it revoked', async () => {
    const put = vi.spyOn(axios, 'put').mockResolvedValue({
      data: { access_token: 't', other_sessions_signed_out: true, admin_env_stale: false,
              api_keys_revoked: 2, api_keys_active: 0 },
    })
    const wrapper = mount(ChangePasswordPanel)
    await fill(wrapper, 'Old-Passw0rd-xyz!', GOOD)
    await wrapper.get('[data-testid="revoke-api-keys"]').setValue(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(put.mock.calls[0][1].revoke_api_keys).toBe(true)
    expect(wrapper.get('[data-testid="api-keys-revoked"]').text()).toContain('Revoked 2 API keys')
    expect(wrapper.find('[data-testid="api-keys-active"]').exists()).toBe(false)
  })

  it('says how many keys still work when the opt-in was left off', async () => {
    vi.spyOn(axios, 'put').mockResolvedValue({
      data: { access_token: 't', other_sessions_signed_out: true, admin_env_stale: false,
              api_keys_revoked: 0, api_keys_active: 1 },
    })
    const wrapper = mount(ChangePasswordPanel)
    await fill(wrapper, 'Old-Passw0rd-xyz!', GOOD)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const note = wrapper.get('[data-testid="api-keys-active"]')
    expect(note.text()).toContain('1 API key you created still works')
    expect(note.findComponent(RouterLinkStub).props('to')).toBe('/settings?tab=mcp-keys')
  })

  describe('sign-ins from apps (trinity-enterprise#1753)', () => {
    const PLAIN = 'Also revoke the MCP API keys I created.'
    const BOTH = 'Also revoke the MCP API keys I created and disconnect the apps I signed in to.'

    async function change(features, answer) {
      useEnterpriseStore()._setFeaturesForTest(features)
      vi.spyOn(axios, 'put').mockResolvedValue({
        data: { access_token: 't', other_sessions_signed_out: true, admin_env_stale: false, ...answer },
      })
      const wrapper = mount(ChangePasswordPanel)
      await fill(wrapper, 'Old-Passw0rd-xyz!', GOOD)
      await wrapper.get('form').trigger('submit')
      await flushPromises()
      return wrapper
    }

    it('names the apps only where people can sign in from one', async () => {
      useEnterpriseStore()._setFeaturesForTest([])
      expect(mount(ChangePasswordPanel).text()).toContain(PLAIN)
      useEnterpriseStore()._setFeaturesForTest(['mcp_sign_in'])
      expect(mount(ChangePasswordPanel).text()).toContain(BOTH)
    })

    it.each([[1, '1 app connection still works.'], [2, '2 app connections still work.']])('says how many still work: %s', async (apps_connected, words) => {
      const wrapper = await change(['mcp_sign_in'], { apps_connected })
      expect(wrapper.get('[data-testid="apps-connected"]').text()).toBe(
        `${words} To disconnect, remove Trinity in the app or ask your administrator.`)
    })

    it.each([[1, 'Disconnected 1 app connection.'], [2, 'Disconnected 2 app connections.']])('says how many it ended: %s', async (apps_disconnected, words) => {
      const wrapper = await change(['mcp_sign_in'], { apps_disconnected })
      expect(wrapper.get('[data-testid="apps-disconnected"]').text()).toBe(words)
      expect(wrapper.find('[data-testid="apps-not-disconnected"]').exists()).toBe(false)
    })

    it('says so when they could not be ended', async () => {
      const wrapper = await change(['mcp_sign_in'], { apps_disconnected: null })
      const note = wrapper.get('[data-testid="apps-not-disconnected"]')
      expect(note.text()).toBe('Your app connections could not be ended. Ask your administrator to disconnect them.')
      expect(note.classes()).toContain('text-status-warning-700')
      expect(wrapper.find('[data-testid="apps-disconnected"]').exists()).toBe(false)
    })

    it.each([[0], [undefined]])('says nothing about ending any for %s', async (apps_disconnected) => {
      const wrapper = await change(['mcp_sign_in'], { apps_disconnected })
      expect(wrapper.find('[data-testid="apps-disconnected"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="apps-not-disconnected"]').exists()).toBe(false)
    })

    it.each([[0], [null], [undefined]])('says nothing for %s', async (apps_connected) => {
      const wrapper = await change(['mcp_sign_in'], { apps_connected })
      expect(wrapper.find('[data-testid="apps-connected"]').exists()).toBe(false)
    })
  })
})

// #1930: an account with no password is offered "Set a password".
describe('ChangePasswordPanel — first password', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.restoreAllMocks()
  })

  const fillNew = (w, next, confirm = next) => Promise.all([
    w.get('[data-testid="new-password"]').setValue(next),
    w.get('[data-testid="confirm-password"]').setValue(confirm),
  ])

  it('asks for no current password and sets the first one', async () => {
    const put = vi.spyOn(axios, 'put').mockResolvedValue({
      data: { access_token: 'fresh-token', token_type: 'bearer', other_sessions_signed_out: true, admin_env_stale: false },
    })
    const auth = useAuthStore()
    auth.fetchUserProfile = vi.fn().mockResolvedValue()
    const w = rawMount(ChangePasswordPanel, { props: { first: true }, global: { stubs: { RouterLink: RouterLinkStub } } })
    expect(w.find('[data-testid="current-password"]').exists()).toBe(false)
    expect(w.find('[data-testid="revoke-api-keys"]').exists()).toBe(false)
    expect(w.get('h2').text()).toBe('Set a password')
    await fillNew(w, GOOD)
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(put).toHaveBeenCalledWith('/api/users/me/first-password', { new_password: GOOD })
    expect(auth.token).toBe('fresh-token')
    expect(auth.fetchUserProfile).toHaveBeenCalled()
    expect(w.get('[data-testid="change-password-done"]').text()).toBe('Password set.')
  })

  it('names a stale session', async () => {
    vi.spyOn(axios, 'put').mockRejectedValue(refusal(403, { code: 'session_not_fresh', message: 'x' }))
    const w = rawMount(ChangePasswordPanel, { props: { first: true }, global: { stubs: { RouterLink: RouterLinkStub } } })
    await fillNew(w, GOOD)
    await w.get('form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain('sign in again with a code from your email')
  })
})
