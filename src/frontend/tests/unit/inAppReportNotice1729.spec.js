/**
 * abilityai/trinity-enterprise#1729 — the workflow that runs when an in-app
 * issue opens: it holds the issue out of the backlog until a person has read
 * it, and tells a maintainer about a burst the same day.
 *
 * The decisions live in `scripts/ci/in-app-report-notice.js` so they can run
 * here; the workflow only loads it. `run` is driven with a fake `github`
 * client, so the API calls it makes are what is asserted.
 */
import { describe, expect, it, vi } from 'vitest'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const require_ = createRequire(import.meta.url)
const { run } = require_(resolve(HERE, '../../../../scripts/ci/in-app-report-notice.js'))

const NOW = new Date('2026-12-22T12:00:00Z')
const hoursAgo = (h) => new Date(NOW.getTime() - h * 3600 * 1000).toISOString()
const INTAKE = 'intake-account'

function issue(number, over = {}) {
  return {
    number,
    user: { login: INTAKE },
    labels: [{ name: 'type-bug' }, { name: 'source:in-app' }],
    created_at: hoursAgo(1),
    assignees: [],
    title: 'IGNORED — never read',
    body: 'IGNORED — never read',
    ...over,
  }
}

function harness({ trigger, listed = [], assignOk = true }) {
  const github = {
    paginate: vi.fn(async () => listed),
    rest: {
      issues: {
        listForRepo: Symbol('listForRepo'),
        addLabels: vi.fn(async () => ({})),
        addAssignees: vi.fn(async ({ assignees }) => ({
          data: { assignees: assignOk ? assignees.map((login) => ({ login })) : [] },
        })),
      },
    },
  }
  const core = { info: vi.fn(), notice: vi.fn(), warning: vi.fn(), setFailed: vi.fn() }
  const context = { repo: { owner: 'o', repo: 'r' }, payload: { issue: trigger } }
  return { github, core, context }
}

async function go(opts, notify = 'maintainer') {
  const h = harness(opts)
  await run({ ...h, notify, now: NOW })
  return h
}

describe('an unread in-app issue is held out of the backlog', () => {
  it('gets status-incubating', async () => {
    const t = issue(10)
    const { github } = await go({ trigger: t, listed: [t] })
    expect(github.rest.issues.addLabels).toHaveBeenCalledWith({
      owner: 'o', repo: 'r', issue_number: 10, labels: ['status-incubating'],
    })
  })

  it.each([
    ['one that already has a priority (a person filed or triaged it)', [{ name: 'source:in-app' }, { name: 'priority-p2' }]],
    ['one that is already held', [{ name: 'source:in-app' }, { name: 'status-incubating' }]],
    ['an issue that did not come from the widget', [{ name: 'type-bug' }]],
  ])('is not touched for %s', async (_l, labels) => {
    const t = issue(10, { labels })
    const { github } = await go({ trigger: t, listed: [t] })
    expect(github.rest.issues.addLabels).not.toHaveBeenCalled()
  })

  it('an issue that did not come from the widget is not counted either', async () => {
    const t = issue(10, { labels: [{ name: 'type-bug' }] })
    const { github } = await go({ trigger: t })
    expect(github.paginate).not.toHaveBeenCalled()
  })
})

describe('a burst is told to a maintainer', () => {
  it('two in-app issues in a day tell no one', async () => {
    const t = issue(11)
    const { github, core } = await go({ trigger: t, listed: [issue(10), t] })
    expect(github.rest.issues.addAssignees).not.toHaveBeenCalled()
    expect(core.setFailed).not.toHaveBeenCalled()
  })

  it('the third within 24 hours is assigned to the maintainer', async () => {
    const t = issue(12)
    const { github, core } = await go({ trigger: t, listed: [t, issue(11), issue(10, { created_at: hoursAgo(23) })] })
    expect(github.rest.issues.addAssignees).toHaveBeenCalledWith({
      owner: 'o', repo: 'r', issue_number: 12, assignees: ['maintainer'],
    })
    expect(core.setFailed).not.toHaveBeenCalled()
  })

  it('the issue that brought the count to three is the one assigned, even when the list is late', async () => {
    const t = issue(14)
    const { github } = await go({ trigger: t, listed: [issue(13), issue(12)] })
    expect(github.rest.issues.addAssignees).toHaveBeenCalledWith(expect.objectContaining({ issue_number: 14 }))
    const later = issue(15)
    const second = await go({ trigger: later, listed: [issue(12), issue(13), issue(14)] })
    expect(second.github.rest.issues.addAssignees).toHaveBeenCalledWith(expect.objectContaining({ issue_number: 14 }))
  })

  it('a window already told is not told again', async () => {
    const t = issue(13)
    const listed = [issue(10), issue(11), issue(12, { assignees: [{ login: 'Maintainer' }] }), t]
    const { github, core } = await go({ trigger: t, listed })
    expect(github.rest.issues.addAssignees).not.toHaveBeenCalled()
    expect(core.setFailed).not.toHaveBeenCalled()
  })

  it('issues older than 24 hours do not count', async () => {
    const t = issue(12)
    const { github } = await go({ trigger: t, listed: [t, issue(11), issue(10, { created_at: hoursAgo(25) })] })
    expect(github.rest.issues.addAssignees).not.toHaveBeenCalled()
  })

  it('issues from another author, pull requests and unlabelled issues do not count', async () => {
    const t = issue(12)
    const listed = [
      t,
      issue(11),
      issue(10, { user: { login: 'someone-else' } }),
      issue(9, { pull_request: {} }),
      issue(8, { labels: [{ name: 'type-bug' }] }),
    ]
    const { github } = await go({ trigger: t, listed })
    expect(github.rest.issues.addAssignees).not.toHaveBeenCalled()
  })

  it('closed issues in the window still count', async () => {
    const t = issue(12)
    const { github } = await go({ trigger: t, listed: [t, issue(11, { state: 'closed' }), issue(10, { state: 'closed' })] })
    expect(github.rest.issues.addAssignees).toHaveBeenCalled()
  })

  it.each([['unset', ''], ['not a login', 'two words']])(
    'with the maintainer variable %s, a burst fails the run instead of passing silently',
    async (_l, notify) => {
      const t = issue(12)
      const { github, core } = await go({ trigger: t, listed: [t, issue(11), issue(10)] }, notify)
      expect(github.rest.issues.addAssignees).not.toHaveBeenCalled()
      expect(core.setFailed).toHaveBeenCalledWith(expect.stringContaining('IN_APP_REPORT_NOTIFY'))
    },
  )

  it('an assignment GitHub did not apply fails the run', async () => {
    const t = issue(12)
    const { core } = await go({ trigger: t, listed: [t, issue(11), issue(10)], assignOk: false })
    expect(core.setFailed).toHaveBeenCalledWith(expect.stringContaining('could not be assigned'))
  })

  it('never writes the issue text anywhere', async () => {
    const t = issue(12)
    const { core } = await go({ trigger: t, listed: [t, issue(11), issue(10)] })
    const written = [...core.info.mock.calls, ...core.notice.mock.calls, ...core.setFailed.mock.calls].flat().join('\n')
    expect(written).not.toContain('IGNORED')
  })
})
