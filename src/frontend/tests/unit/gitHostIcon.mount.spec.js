// @vitest-environment jsdom
/**
 * The git host mark follows the agent's repository host: GitLab's tanuki for a
 * repository on the GitLab platform host, GitHub's mark otherwise. The backend
 * decides (`provider` on the git status / bind payloads, `git_provider` on the
 * fleet payload); a payload without the field (an older backend) falls back to
 * the remote's host, then to GitHub. Mounted, not read as source (#2918).
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const getGitStatus = vi.fn()
vi.mock('../../src/stores/agents', () => ({
  useAgentsStore: () => ({ getGitStatus, getGitLog: vi.fn(async () => ({ commits: [] })) }),
}))

import { resolveGitProvider, gitProviderLabel } from '../../src/utils/gitProvider'
import GitHostIcon from '../../src/components/GitHostIcon.vue'
import AgentHeaderMeta from '../../src/components/AgentHeaderMeta.vue'
import GitPanel from '../../src/components/GitPanel.vue'

let wrapper
afterEach(() => { wrapper?.unmount(); wrapper = null; getGitStatus.mockReset() })

describe('resolveGitProvider', () => {
  it.each([
    [{ provider: 'gitlab' }, 'gitlab'],
    [{ provider: 'GitLab' }, 'gitlab'],
    [{ provider: 'github' }, 'github'],
    // The backend's verdict wins over the host: a self-hosted GitLab can live
    // on any hostname, and github.com stays GitHub on a GitLab platform.
    [{ provider: 'gitlab', remoteUrl: 'https://git.example.com/g/p.git' }, 'gitlab'],
    [{ provider: 'github', remoteUrl: 'https://gitlab.com/g/p.git' }, 'github'],
    // No field (older backend): the host is the hint.
    [{ remoteUrl: 'https://gitlab.com/g/sub/p.git' }, 'gitlab'],
    [{ remoteUrl: 'git@gitlab.example.com:g/p.git' }, 'gitlab'],
    [{ remoteUrl: 'https://github.com/o/r.git' }, 'github'],
    [{ remoteUrl: 'https://notgitlab.com/o/r.git' }, 'github'],
    [{ provider: 'bitbucket' }, 'github'],
    [{}, 'github'],
    [undefined, 'github'],
  ])('%j → %s', (input, expected) => {
    expect(resolveGitProvider(input)).toBe(expected)
  })

  it('names the host', () => {
    expect(gitProviderLabel('gitlab')).toBe('GitLab')
    expect(gitProviderLabel('github')).toBe('GitHub')
    expect(gitProviderLabel(null)).toBe('GitHub')
  })
})

describe('GitHostIcon', () => {
  it('draws the tanuki for GitLab and the octocat otherwise, in currentColor', () => {
    const gl = mount(GitHostIcon, { props: { provider: 'gitlab' }, attrs: { class: 'w-4 h-4' } })
    const gh = mount(GitHostIcon, { props: { provider: 'github' } })
    expect(gl.attributes('data-provider')).toBe('gitlab')
    expect(gh.attributes('data-provider')).toBe('github')
    expect(gl.find('path').attributes('d')).not.toBe(gh.find('path').attributes('d'))
    expect(gl.attributes('fill')).toBe('currentColor')
    expect(gl.classes()).toEqual(expect.arrayContaining(['w-4', 'h-4']))
    expect(gl.attributes('aria-hidden')).toBe('true')
  })

  it('is a labelled image when given a title', () => {
    const w = mount(GitHostIcon, { props: { provider: 'gitlab', title: 'GitLab' } })
    expect(w.attributes('role')).toBe('img')
    expect(w.attributes('aria-label')).toBe('GitLab')
    expect(w.attributes('aria-hidden')).toBeUndefined()
  })
})

const GIT = { git_enabled: true, branch: 'main', ahead: 2, behind: 1 }

describe('agent header repo line', () => {
  const render = (gitStatus) => {
    wrapper = mount(AgentHeaderMeta, {
      props: { gitStatus, gitBehind: 1, showTags: false },
    })
    return wrapper.find('[data-testid="agent-header-repo"]')
  }

  it('shows the GitLab mark and names GitLab for a GitLab repository', () => {
    const repo = render({ ...GIT, provider: 'gitlab', remote_url: 'https://git.example.com/dm/agents/alpha.git' })
    expect(repo.find('svg').attributes('data-provider')).toBe('gitlab')
    expect(wrapper.find('[data-testid="agent-header-git-ahead"]').attributes('title')).toContain('not yet on GitLab')
    expect(wrapper.find('[data-testid="agent-header-git-behind"]').attributes('title')).toContain('on GitLab not pulled')
  })

  it('keeps the GitHub mark for a GitHub repository', () => {
    const repo = render({ ...GIT, provider: 'github', remote_url: 'https://github.com/acme/alpha.git' })
    expect(repo.find('svg').attributes('data-provider')).toBe('github')
    expect(wrapper.find('[data-testid="agent-header-git-ahead"]').attributes('title')).toContain('not yet on GitHub')
  })
})

describe('Git tab', () => {
  const render = async (status) => {
    getGitStatus.mockResolvedValue(status)
    wrapper = mount(GitPanel, {
      props: { agentName: 'alpha', agentStatus: 'running', gitHasChanges: true, gitChangesCount: 1 },
      global: { stubs: { 'router-link': true, GitBindingBadge: true }, mocks: { $route: { query: {} } } },
    })
    await flushPromises()
    return wrapper
  }

  it('heads a GitLab repository with the GitLab mark and GitLab wording', async () => {
    await render({ ...GIT, provider: 'gitlab', remote_url: 'https://git.example.com/dm/alpha.git' })
    expect(wrapper.find('svg[data-provider]').attributes('data-provider')).toBe('gitlab')
    expect(wrapper.find('[data-testid="git-push"]').attributes('title')).toBe('Push changes to GitLab')
  })

  it('offers Initialize GitLab Sync on a GitLab platform', async () => {
    await render({ git_enabled: false, provider: 'gitlab' })
    expect(wrapper.text()).toContain('Initialize GitLab Sync')
    expect(wrapper.text()).toContain('a GitLab repository')
    expect(wrapper.find('svg[data-provider]').attributes('data-provider')).toBe('gitlab')
  })

  it('stays GitHub on a GitHub install', async () => {
    await render({ git_enabled: false, provider: 'github' })
    expect(wrapper.text()).toContain('Initialize GitHub Sync')
    expect(wrapper.find('svg[data-provider]').attributes('data-provider')).toBe('github')
  })
})
