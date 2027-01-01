// @vitest-environment jsdom
/**
 * abilityai/trinity#5238 — Pull and Push do not move when git status refreshes.
 *
 * Two halves. The composable: the 60 s poll and the reload after a verb are
 * background work, so they never raise `gitLoading` (what drew "Refreshing…"
 * once a minute). The row: each button reserves the width of every label it
 * can show. jsdom has no layout, so the reserved labels are checked against the
 * ones the button really shows; the movement itself was measured in a browser.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, ref } from 'vue'
import BaseButton from '../../src/components/base/BaseButton.vue'
import GitPanel from '../../src/components/GitPanel.vue'
import { useGitSync } from '../../src/composables/useGitSync'
import { useAgentsStore } from '../../src/stores/agents'

function deferred() {
  const pending = []
  return { pending, getGitStatus: vi.fn(() => new Promise((resolve) => pending.push(resolve))) }
}

describe('useGitSync: only a refresh the person asked for shows as one', () => {
  let sync, store, host
  beforeEach(() => {
    vi.useFakeTimers()
    store = deferred()
    host = mount(defineComponent({
      setup() {
        sync = useGitSync(ref({ name: 'alpha', status: 'running' }), store, () => {})
        return () => h('div')
      },
    }))
  })
  afterEach(() => {
    host.unmount()
    vi.useRealTimers()
  })

  it('the poll reads the status and never raises gitLoading', async () => {
    sync.startGitStatusPolling()
    expect(store.getGitStatus).toHaveBeenCalledTimes(1)
    expect(sync.gitLoading.value).toBe(false)
    vi.advanceTimersByTime(60_000)
    expect(store.getGitStatus).toHaveBeenCalledTimes(2)
    expect(sync.gitLoading.value).toBe(false)
    store.pending[1]({ behind: 4 })
    await flushPromises()
    expect(sync.gitBehind.value).toBe(4)
  })

  it('Refresh raises it until the answer lands', async () => {
    sync.refreshGitStatus()
    expect(sync.gitLoading.value).toBe(true)
    store.pending[0]({})
    await flushPromises()
    expect(sync.gitLoading.value).toBe(false)
  })

  it('Refresh clears it when the read fails', async () => {
    store.getGitStatus.mockRejectedValueOnce(new Error('down'))
    sync.refreshGitStatus()
    await flushPromises()
    expect(sync.gitLoading.value).toBe(false)
  })

  it('the reload after a pull does not raise it', async () => {
    store.pullFromGithub = vi.fn().mockResolvedValue({ success: true })
    sync.pullFromGithub()
    await flushPromises()
    expect(store.getGitStatus).toHaveBeenCalledTimes(1)
    expect(sync.gitPulling.value).toBe(true)
    expect(sync.gitLoading.value).toBe(false)
  })
})

describe('BaseButton reserve', () => {
  const reserved = (w) => w.findAll('[data-reserve]').map((n) => n.attributes('data-reserve'))

  it('holds room for each label and for the loading label with its spinner', () => {
    const w = mount(BaseButton, {
      props: { reserve: ['Pull', 'Pull (99+)'], loadingLabel: 'Pulling…' }, slots: { default: 'Pull' },
    })
    expect(reserved(w)).toEqual(['Pull', 'Pull (99+)', 'Pulling…'])
    const loading = w.get('[data-reserve="Pulling…"]').element
    expect(loading.previousElementSibling.className).toContain('w-4')
    for (const n of w.findAll('[data-reserve]')) {
      expect(n.element.closest('[aria-hidden="true"].invisible')).not.toBeNull()
    }
    expect(w.text()).toBe('Pull')
  })

  it('keeps the same reserved room while loading, and says only the loading label', async () => {
    const w = mount(BaseButton, {
      props: { reserve: ['Pull'], loadingLabel: 'Pulling…' }, slots: { default: 'Pull' },
    })
    const before = reserved(w)
    await w.setProps({ loading: true })
    expect(reserved(w)).toEqual(before)
    expect(w.text()).toBe('Pulling…')
    expect(w.find('.animate-\\[spin_0\\.7s_linear_infinite\\]').exists()).toBe(true)
  })

  it('adds nothing to a button that does not ask for it', () => {
    const w = mount(BaseButton, { props: { loadingLabel: 'Saving…' }, slots: { default: 'Save' } })
    expect(reserved(w)).toEqual([])
    expect(w.find('.grid').exists()).toBe(false)
  })
})

describe('the Git tab button row', () => {
  const STATUS = {
    git_enabled: true, agent_running: true, remote_url: 'https://github.com/acme/report-agent',
    branch: 'main', ahead: 0, behind: 0, sync_status: 'up_to_date', changes: [],
  }
  async function open(props = {}) {
    setActivePinia(createPinia())
    const store = useAgentsStore()
    store.getGitStatus = vi.fn().mockResolvedValue(STATUS)
    store.getGitLog = vi.fn().mockResolvedValue({ commits: [] })
    const w = mount(GitPanel, {
      props: { agentName: 'alpha', agentStatus: 'running', ...props },
      global: { stubs: { 'router-link': true }, mocks: { $route: { query: {} } } },
    })
    await flushPromises()
    return w
  }
  const room = (w, id) => w.get(`[data-testid="${id}"]`).findAll('[data-reserve]').map((n) => n.attributes('data-reserve'))

  it('every label a button shows fits a label it reserved', async () => {
    const w = await open()
    const states = [
      {}, { gitLoading: true }, { gitPulling: true }, { gitPushing: true }, { gitBehind: 3 },
      { gitHasChanges: true, gitChangesCount: 12 }, { gitBehind: 4000, gitHasChanges: true, gitChangesCount: 250 },
    ]
    const rest = { gitLoading: false, gitPulling: false, gitPushing: false, gitBehind: 0, gitHasChanges: false, gitChangesCount: 0 }
    for (const state of states) {
      await w.setProps({ ...rest, ...state })
      for (const id of ['git-pull', 'git-push', 'git-refresh']) {
        const shown = w.get(`[data-testid="${id}"]`).text()
        // Same words, at least as many characters: "Pull (3)" in "Pull (99+)".
        const fits = room(w, id).some((r) => r === shown || (/\(/.test(shown) && /\(/.test(r) && r.length >= shown.length))
        expect(fits, `${id} shows "${shown}"`).toBe(true)
      }
    }
  })

  it('a count over two digits is capped on the button and whole in its title', async () => {
    const w = await open({ gitBehind: 137, gitHasChanges: true, gitChangesCount: 250 })
    expect(w.get('[data-testid="git-pull"]').text()).toBe('Pull (99+)')
    expect(w.get('[data-testid="git-pull"]').attributes('title')).toContain('137')
    expect(w.get('[data-testid="git-push"]').text()).toBe('Push (99+)')
    expect(w.get('[data-testid="git-push"]').attributes('title')).toContain('250')
  })
})
