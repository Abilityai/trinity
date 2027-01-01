// @vitest-environment jsdom
/**
 * The Git tab names the agent's origin remote and links to it. A remote that
 * is a web address is linked as written (intranet hosts, ports, IPv6 and query
 * strings included); an ssh remote links to its repository page, the same link
 * the agent header makes (`utils/gitRemote.js::repoFromRemote`). Anything else
 * is shown as text. The remote itself is always the text shown.
 */
import { describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import GitPanel from '../../src/components/GitPanel.vue'
import { useAgentsStore } from '../../src/stores/agents'

async function open(remoteUrl) {
  setActivePinia(createPinia())
  const store = useAgentsStore()
  store.getGitStatus = vi.fn().mockResolvedValue({
    git_enabled: true, agent_running: true, remote_url: remoteUrl,
    branch: 'main', ahead: 0, behind: 0, sync_status: 'up_to_date', changes: [],
  })
  store.getGitLog = vi.fn().mockResolvedValue({ commits: [] })
  const w = mount(GitPanel, {
    props: { agentName: 'alpha', agentStatus: 'running' },
    global: { stubs: { 'router-link': true }, mocks: { $route: { query: {} } } },
  })
  await flushPromises()
  return w
}

const remote = (w) => w.get('[data-testid="git-remote"]')

describe('the Git tab remote', () => {
  it.each([
    ['https://github.com/acme/report-agent.git', 'https://github.com/acme/report-agent.git'],
    ['https://gitbox/team/repo.git', 'https://gitbox/team/repo.git'],
    ['http://localhost:3000/team/repo.git', 'http://localhost:3000/team/repo.git'],
    ['http://[::1]:8080/team/repo.git', 'http://[::1]:8080/team/repo.git'],
    ['https://git.example.com/team/repo.git?tenant=engineering', 'https://git.example.com/team/repo.git?tenant=engineering'],
    ['git@github.com:acme/report-agent.git', 'https://github.com/acme/report-agent'],
    ['https://***@github.com/acme/report-agent.git', 'https://github.com/acme/report-agent'],
  ])('%s links to %s', async (url, href) => {
    const w = await open(url)
    const a = remote(w)
    expect(a.element.tagName).toBe('A')
    expect(a.attributes('href')).toBe(href)
    expect(a.attributes('target')).toBe('_blank')
    expect(a.text()).toBe(url)
  })

  it.each([
    'data:text/plain,hello',
    'file:///home/developer/repo',
    '/home/developer/repo',
    'git@github-work:acme/report-agent.git',
  ])('%s is shown as text with no link', async (url) => {
    const w = await open(url)
    const shown = remote(w)
    expect(shown.text()).toBe(url)
    expect(shown.element.tagName).not.toBe('A')
    expect(shown.attributes('href')).toBeUndefined()
    expect(shown.find('[href]').exists()).toBe(false)
  })
})
