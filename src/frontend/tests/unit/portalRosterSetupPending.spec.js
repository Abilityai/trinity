// @vitest-environment jsdom
/**
 * ent#1201 — the roster's `agent_setup_pending` bit, and the quiet refresh the
 * set-up landing polls with.
 *
 * The real `fetchRoster` runs against the real `portalHttp` client with a stub
 * adapter (the `portalTermsRefusal.spec.js` harness). The quiet refresh must
 * never put the stage back into its loading phase (no skeleton flash over the
 * "being set up" line) and a failed poll must not paint an error over it.
 *
 * trinity-enterprise#1226 — the roster's `agent_setup_stalled` bit (the set-up
 * failed and the team has been told), the one helper that picks the line, and
 * the poll's verdict, which keeps a slow phase after the fast one.
 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { portalHttp, useClientPortalStore } from '../../src/stores/clientPortal'
import {
  setupLine, setupPollVerdict, SETUP_PENDING_LINE, SETUP_OVERDUE_LINE, SETUP_STALLED_LINE,
  SETUP_POLL_CEILING_MS, SETUP_SLOW_POLL_CEILING_MS,
} from '../../src/components/portal/portalUtils'

function answer(status, data) {
  return async (config) => {
    if (status < 400) return { status, data, headers: {}, config, statusText: 'OK' }
    const error = new Error(`HTTP ${status}`)
    error.config = config
    error.response = { status, data, headers: {}, config }
    throw error
  }
}

let store
beforeEach(() => {
  setActivePinia(createPinia())
  store = useClientPortalStore()
  store.portalToken = 'tok'
})
afterEach(() => { delete portalHttp.defaults.adapter })

describe('agent_setup_pending on the roster', () => {
  it('is raised only by a roster that says exactly true', async () => {
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true })
    await store.fetchRoster()
    expect(store.agentSetupPending).toBe(true)
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: 'true' })
    await store.fetchRoster()
    expect(store.agentSetupPending).toBe(false)
    portalHttp.defaults.adapter = answer(200, { agents: [] })
    await store.fetchRoster()
    expect(store.agentSetupPending).toBe(false)
  })
})

describe('refreshRoster (quiet)', () => {
  it('keeps the verdict while it reads, and lands the agent when it appears', async () => {
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true })
    await store.fetchRoster()
    expect(store.rosterLoaded).toBe(true)

    let seenLoaded = null
    portalHttp.defaults.adapter = async (config) => {
      seenLoaded = store.rosterLoaded
      return { status: 200, data: { agents: [{ name: 'bob-assistant' }], agent_setup_pending: false }, headers: {}, config, statusText: 'OK' }
    }
    await store.refreshRoster()
    expect(seenLoaded).toBe(true)
    expect(store.agents.map((a) => a.name)).toEqual(['bob-assistant'])
    expect(store.agentSetupPending).toBe(false)
  })

  it('a failed poll leaves the screen as it was', async () => {
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true })
    await store.fetchRoster()
    portalHttp.defaults.adapter = answer(500, { detail: 'boom' })
    await store.refreshRoster()
    expect(store.error).toBe(null)
    expect(store.rosterLoaded).toBe(true)
    expect(store.agentSetupPending).toBe(true)
  })
})

describe('trinity-enterprise#1226 agent_setup_stalled on the roster', () => {
  it('is raised only by a roster that says exactly true', async () => {
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true, agent_setup_stalled: true })
    await store.fetchRoster()
    expect(store.agentSetupStalled).toBe(true)
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true, agent_setup_stalled: 'true' })
    await store.fetchRoster()
    expect(store.agentSetupStalled).toBe(false)
  })

  it('an older roster without the field reads not stalled', async () => {
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true })
    await store.fetchRoster()
    expect(store.agentSetupPending).toBe(true)
    expect(store.agentSetupStalled).toBe(false)
  })

  it('a failed poll leaves the stalled bit as it was', async () => {
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true, agent_setup_stalled: true })
    await store.fetchRoster()
    portalHttp.defaults.adapter = answer(500, { detail: 'boom' })
    await store.refreshRoster()
    expect(store.agentSetupStalled).toBe(true)
  })

  it('does not outlive sign-out: the next person on the same tab never inherits it', async () => {
    portalHttp.defaults.adapter = answer(200, { agents: [], agent_setup_pending: true, agent_setup_stalled: true })
    await store.fetchRoster()
    expect(store.agentSetupPending).toBe(true)
    expect(store.agentSetupStalled).toBe(true)
    store.signOut()
    expect(store.agentSetupPending).toBe(false)
    expect(store.agentSetupStalled).toBe(false)
    // The next person's first roster read fails: a failed read keeps the
    // flags as they were, so they must already be false from the sign-out.
    store.portalToken = 'tok-2'
    portalHttp.defaults.adapter = answer(500, { detail: 'boom' })
    await store.refreshRoster()
    expect(store.agentSetupPending).toBe(false)
    expect(store.agentSetupStalled).toBe(false)
  })
})

describe('trinity-enterprise#1226 the set-up line', () => {
  it('says exactly the agreed words', () => {
    expect(SETUP_PENDING_LINE).toBe('Your assistant is being set up')
    expect(SETUP_OVERDUE_LINE).toBe('This is taking longer than usual.')
    expect(SETUP_STALLED_LINE).toBe("We couldn't set up your assistant yet — the team has been told.")
  })

  it('stalled wins at once, overdue comes next, otherwise the pending line', () => {
    expect(setupLine({ stalled: true, overdue: false })).toBe(SETUP_STALLED_LINE)
    expect(setupLine({ stalled: true, overdue: true })).toBe(SETUP_STALLED_LINE)
    expect(setupLine({ stalled: false, overdue: true })).toBe(SETUP_OVERDUE_LINE)
    expect(setupLine({ stalled: false, overdue: false })).toBe(SETUP_PENDING_LINE)
    expect(setupLine({})).toBe(SETUP_PENDING_LINE)
  })

  it('says the team has been told only when the stalled flag is true', () => {
    for (const overdue of [false, true]) {
      expect(setupLine({ stalled: false, overdue })).not.toContain('the team has been told')
      expect(setupLine({ stalled: undefined, overdue })).not.toContain('the team has been told')
      expect(setupLine({ stalled: 'true', overdue })).not.toContain('the team has been told')
      expect(setupLine({ stalled: true, overdue })).toContain('the team has been told')
    }
  })
})

describe('trinity-enterprise#1226 the poll verdict, on a pinned clock', () => {
  const MIN = 60 * 1000
  it('polls fast for 3 minutes, slowly to 30, then is overdue; idle once pending clears', () => {
    expect(SETUP_POLL_CEILING_MS).toBe(3 * MIN)
    expect(SETUP_SLOW_POLL_CEILING_MS).toBe(30 * MIN)
    expect(setupPollVerdict({ pending: true, elapsedMs: 0 })).toBe('poll')
    expect(setupPollVerdict({ pending: true, elapsedMs: 3 * MIN - 1 })).toBe('poll')
    expect(setupPollVerdict({ pending: true, elapsedMs: 3 * MIN })).toBe('slow')
    expect(setupPollVerdict({ pending: true, elapsedMs: 30 * MIN - 1 })).toBe('slow')
    expect(setupPollVerdict({ pending: true, elapsedMs: 30 * MIN })).toBe('overdue')
    expect(setupPollVerdict({ pending: true, elapsedMs: 300 * MIN })).toBe('overdue')
    expect(setupPollVerdict({ pending: false, elapsedMs: 0 })).toBe('idle')
    expect(setupPollVerdict({ pending: false, elapsedMs: 10 * MIN })).toBe('idle')
    expect(setupPollVerdict({ pending: false, elapsedMs: 60 * MIN })).toBe('idle')
  })
})
