// @vitest-environment jsdom
/**
 * #1669: an owner is told where the files from before a rename are.
 *
 * Mounted, not grepped: what matters is what the owner sees. The notice is
 * absent when the backend names no volume, which is the answer for an agent
 * that was never renamed and for anyone who does not manage the agent.
 */
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import OlderVolumeNotice from '../../src/components/OlderVolumeNotice.vue'

describe('OlderVolumeNotice', () => {
  it('names every volume the backend lists', () => {
    const wrapper = mount(OlderVolumeNotice, { props: { volumes: ['agent-a-public', 'agent-b-public'] } })
    const notice = wrapper.get('[data-testid="older-volume-notice"]')
    expect(notice.findAll('code').map((c) => c.text())).toEqual(['agent-a-public', 'agent-b-public'])
    expect(notice.text()).toContain('were not lost')
  })

  it('renders nothing when there is no older volume', () => {
    expect(mount(OlderVolumeNotice, { props: { volumes: [] } }).find('[data-testid="older-volume-notice"]').exists()).toBe(false)
    expect(mount(OlderVolumeNotice).find('[data-testid="older-volume-notice"]').exists()).toBe(false)
  })
})
