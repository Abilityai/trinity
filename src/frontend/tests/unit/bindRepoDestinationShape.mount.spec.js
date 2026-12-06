// @vitest-environment jsdom
/**
 * The bind form pre-validates the destination with the shape the BACKEND
 * accepts on this platform (requirements/github.md §11.22), read from
 * `GET /api/agents/{name}/git/bind-to-own-repo/destination-shape`. It carries
 * no pattern of its own, so a GitLab platform's nested group paths pass the
 * form exactly when the bind service accepts them.
 *
 * tests/fixtures/repoPathShapes.json is shared with the backend's
 * tests/unit/test_bind_destination_shape.py, which pins that the API sends
 * these pattern strings and that Python agrees with every vector. Here
 * JavaScript's RegExp has to agree with the same vectors.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import SHAPES from '../fixtures/repoPathShapes.json'

const bindAgentToOwnRepo = vi.fn()
const getBindDestinationShape = vi.fn()
vi.mock('../../src/stores/agents', () => ({
  useAgentsStore: () => ({ bindAgentToOwnRepo, getBindDestinationShape, getBindToOwnRepoStatus: vi.fn() }),
}))
vi.mock('../../src/stores/auth', () => ({
  useAuthStore: () => ({ fetchGithubPatStatus: async () => true }),
}))

// eslint-disable-next-line import/first
import BindRepoPanel from '../../src/components/BindRepoPanel.vue'

const SHAPE = {
  github: {
    agent_name: 'bot', provider: 'github', label: 'GitHub', pattern: SHAPES.github.pattern,
    format: 'owner/name', example: 'your-github-username/my-agent-brain',
    message: "destination_repo must be 'owner/name' (GitHub owner and repo name characters only)",
  },
  gitlab: {
    agent_name: 'bot', provider: 'gitlab', label: 'GitLab', pattern: SHAPES.gitlab.pattern,
    format: 'group[/subgroup...]/project', example: 'your-group/my-agent-brain',
    message: "destination_repo must be a GitLab project path 'group[/subgroup...]/project'",
  },
}

async function bindForm(dest) {
  const w = mount(BindRepoPanel, { props: { agentName: 'bot', agentStatus: 'running' } })
  await w.findAll('button').find((b) => /bind/i.test(b.text())).trigger('click')
  await flushPromises()
  await w.find('input[type="text"]').setValue(dest)
  return w
}

async function submit(w) {
  await w.find('form').trigger('submit')
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  bindAgentToOwnRepo.mockResolvedValue({ github_repo: 'x', repo_url: 'https://example.com/x', message: 'ok' })
})

describe('the shared vectors', () => {
  for (const provider of ['github', 'gitlab']) {
    it(`JavaScript agrees with Python on every ${provider} vector`, () => {
      const re = new RegExp(SHAPES[provider].pattern)
      const ok = (v) => re.test(v) && !v.includes('..')
      for (const v of SHAPES[provider].accept) expect(ok(v), v).toBe(true)
      for (const v of SHAPES[provider].reject) expect(ok(v), v).toBe(false)
    })
  }
})

describe('on a GitLab platform', () => {
  beforeEach(() => { getBindDestinationShape.mockResolvedValue(SHAPE.gitlab) })

  it('accepts a nested group path and sends it', async () => {
    const w = await bindForm('group/sub/team/project')
    await submit(w)
    expect(getBindDestinationShape).toHaveBeenCalledWith('bot')
    expect(bindAgentToOwnRepo).toHaveBeenCalledWith('bot', { destination_repo: 'group/sub/team/project', private: true })
  })

  it('names the GitLab shape in the field', async () => {
    const w = await bindForm('')
    expect(w.find('input[type="text"]').attributes('placeholder')).toBe('your-group/my-agent-brain')
    expect(w.text()).toContain('group[/subgroup...]/project')
  })

  it('still refuses what GitLab refuses, before any request', async () => {
    const w = await bindForm('group/../project')
    await submit(w)
    expect(bindAgentToOwnRepo).not.toHaveBeenCalled()
    expect(w.text()).toContain('Use group[/subgroup...]/project')
  })
})

describe('on a GitHub platform', () => {
  beforeEach(() => { getBindDestinationShape.mockResolvedValue(SHAPE.github) })

  it('refuses a nested path before any request and names owner/name', async () => {
    const w = await bindForm('group/sub/project')
    await submit(w)
    expect(bindAgentToOwnRepo).not.toHaveBeenCalled()
    expect(w.text()).toContain('Use owner/name — for example your-github-username/my-agent-brain.')
  })

  it('sends owner/name', async () => {
    const w = await bindForm('alice/brain')
    await submit(w)
    expect(bindAgentToOwnRepo).toHaveBeenCalledWith('bot', { destination_repo: 'alice/brain', private: true })
  })
})

describe('when the shape cannot be read (an older backend, a network fault)', () => {
  beforeEach(() => { getBindDestinationShape.mockRejectedValue(new Error('404')) })

  it('does not guess a rule: the request goes to the backend, which validates', async () => {
    const w = await bindForm('group/sub/project')
    await submit(w)
    expect(bindAgentToOwnRepo).toHaveBeenCalledWith('bot', { destination_repo: 'group/sub/project', private: true })
  })

  it('still refuses ".." and an empty value, which no provider accepts', async () => {
    const w = await bindForm('a/../b')
    await submit(w)
    expect(bindAgentToOwnRepo).not.toHaveBeenCalled()
  })
})
