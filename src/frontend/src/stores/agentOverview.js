/**
 * Agent Detail Overview — the reads behind the tab (trinity-enterprise#1317).
 *
 * One store, one agent at a time. Every read is a SOURCE with its own
 * `{ data, hasLoaded, error }`, so a section can tell "no data yet" from "the
 * read succeeded and there is none" from "the read failed" (design principle
 * 15) — the three things the old panel's bare refs could not tell apart.
 *
 * Two rules the panel depends on:
 *
 * 1. **Switching agents blanks every source first.** The panel is reused across
 *    agents; a read that fails for the new agent must leave that section
 *    failed, never showing the previous agent's figure (#3815).
 * 2. **A response is written only if its agent is still the one on screen.**
 *    Each write re-checks `agent` after its await, so a slow read for the
 *    agent you just left cannot land on the one you opened.
 *
 * 3. **Only the newest read of a source may write.** Each read takes a
 *    sequence number; a response that is no longer the newest is dropped, so
 *    picking 30d then 7d cannot end with 30d's numbers under a 7d label, and a
 *    late failure cannot mark fresh data stale.
 *
 * A refresh keeps `data` in place while it runs and keeps it if it fails
 * (`error` set, `hasLoaded` still true → the section stays up, marked stale).
 * The two windowed sources record the window their data is FOR (`window` on the
 * source), and a window switch whose read fails puts the control back, so a
 * label never names a window the numbers under it are not from.
 *
 * The two run reads name their window (#5125). `/api/executions` and
 * `/api/executions/stats` answer the last 24 hours when no `hours` is sent, and
 * neither is a 24-hour question here: `recent` is the last five runs whenever
 * they were, and `live.total` is what says whether the agent has ever run. The
 * list cannot say that: on an agent the viewer does not own it is the viewer's
 * own rows. (`running_count` / `queued_count` are not windowed by the route.)
 */
import { defineStore } from 'pinia'
import { reactive, ref } from 'vue'
import api from '@/api'
import { pendingCountOf, readPendingQueue } from '@/utils/operatorQueueRead'
import { useAgentsStore } from './agents'

export const OVERVIEW_SOURCES = [
  'analytics', 'summary', 'live', 'recent', 'schedules',
  'notifications', 'asks', 'sync', 'health', 'healthDay', 'history', 'metrics',
]

// `healthDay` is not read on its own: it follows a `health` read that says
// monitoring is off (see `read`).
const OPEN_SOURCES = OVERVIEW_SOURCES.filter((key) => key !== 'healthDay')

// What changes minute to minute. Everything else is read on open and on a
// window switch only.
const LIVE_SOURCES = ['live', 'recent', 'notifications', 'asks']

// The week of hourly health buckets is read on open, not every tick: it is
// re-read on a live tick only once it was received this long ago, so an open
// panel's "Now" stays current without a week-long scan every 30 s (#4686).
// Aged by the browser's own clock at receipt, never against the server's
// `window_end`: a browser clock minutes ahead would re-read on every tick.
const HISTORY_STALE_MS = 10 * 60000

// `hours` for the run routes: 0 is all time. Left out, they answer the last 24 hours.
const ALL_TIME = 0

const blank = () => ({ data: null, hasLoaded: false, error: null, window: null })
const WINDOWED = new Set(['analytics', 'summary'])

export const useAgentOverviewStore = defineStore('agentOverview', () => {
  const agent = ref(null)
  const window = ref('7d')
  const sources = reactive(Object.fromEntries(OVERVIEW_SOURCES.map((k) => [k, blank()])))

  // When the shown health week arrived, by this browser's clock.
  let historyReceivedAt = 0

  function reset(name) {
    agent.value = name
    for (const key of OVERVIEW_SOURCES) sources[key] = blank()
    historyReceivedAt = 0
  }

  const path = (name, rest) => `/api/agents/${encodeURIComponent(name)}${rest}`

  const readers = {
    analytics: (name) => api.get(path(name, '/analytics'), { params: { window: window.value } }).then((r) => r.data),
    summary: (name) => api.get(path(name, '/schedules/analytics-summary'), { params: { window: window.value } }).then((r) => r.data),
    live: (name) => api.get('/api/executions/stats', { params: { agent: name, hours: ALL_TIME } }).then((r) => r.data),
    recent: (name) => api.get('/api/executions', { params: { agent: name, limit: 5, hours: ALL_TIME } }).then((r) => r.data || []),
    schedules: (name) => api.get(path(name, '/schedules')).then((r) => r.data || []),
    notifications: (name) => api.get(path(name, '/notifications/count')).then((r) => r.data?.pending_count || 0),
    sync: (name) => api.get(path(name, '/git/sync-state')).then((r) => r.data || null),
    health: (name) => api.get(`/api/monitoring/agents/${encodeURIComponent(name)}`).then((r) => r.data),
    // #4686: the hourly aggregate over the whole week. The row read is capped
    // at its newest checks, about 8 hours at the default cadence.
    history: (name) => api
      .get(`/api/monitoring/agents/${encodeURIComponent(name)}/history/buckets`, { params: { hours: 168 } })
      .then((r) => r.data || null),
    // #4893: the checks behind the 24h figures. Its own read, because the
    // route cuts at exactly 24 hours while the week's buckets are whole clock
    // hours: the hour 24 hours ago falls in holds checks from both sides.
    healthDay: (name) => api
      .get(`/api/monitoring/agents/${encodeURIComponent(name)}/history/buckets`, { params: { hours: 24 } })
      .then((r) => r.data || null),
    metrics: (name) => useAgentsStore().getAgentMetrics(name).then((d) => d?.metrics || []),
  }

  // The newest read per source. A response writes only while it is still that.
  const newest = {}
  const begin = (key) => { newest[key] = (newest[key] || 0) + 1; return newest[key] }
  const current = (name, key, seq) => agent.value === name && newest[key] === seq

  function commit(name, key, seq, data, win = null) {
    if (!current(name, key, seq)) return
    sources[key] = { data, hasLoaded: true, error: null, window: win }
    if (key === 'history') historyReceivedAt = Date.now()
  }

  function fail(name, key, seq, error) {
    if (!current(name, key, seq)) return
    sources[key] = { ...sources[key], error }
  }

  // #3302: the agent's pending count is the list route's `total`. An unverified
  // total (null) means the route withheld a row that was not this viewer's to
  // see: the page's own rows are a floor until the pending asks are read once.
  async function readAsks(name) {
    const get = (params) => api.get('/api/operator-queue', { params })
    const seq = begin('asks')
    try {
      const body = (await get({ agent_name: name, status: 'pending', limit: 1 })).data
      const counted = pendingCountOf(body)
      commit(name, 'asks', seq, counted ?? (Number(body?.count) || 0))
      if (counted == null && body?.has_more) {
        try {
          const read = await readPendingQueue(get, { params: { agent_name: name } })
          commit(name, 'asks', seq, read.total ?? read.items.length)
        } catch {
          // the fallback failed: the floor stays
        }
      }
    } catch (error) {
      fail(name, 'asks', seq, error)
    }
  }

  async function read(name, key) {
    if (key === 'asks') return readAsks(name)
    const seq = begin(key)
    const win = WINDOWED.has(key) ? window.value : null
    try {
      commit(name, key, seq, await readers[key](name), win)
    } catch (error) {
      fail(name, key, seq, error)
      return
    }
    // #4893: only while monitoring is off does the card say how many checks its
    // 24h figures come from, so only then are they counted.
    if (key === 'health' && current(name, key, seq) && sources.health.data?.monitoring_enabled === false) {
      await read(name, 'healthDay')
    }
  }

  /** Open the Overview for `name`: blank on a new agent, then read everything. */
  async function load(name, { window: win } = {}) {
    if (!name) return
    if (agent.value !== name) reset(name)
    if (win) window.value = win
    await Promise.all(OPEN_SOURCES.map((key) => read(name, key)))
  }

  /** Switch the window. The current charts stay up until the new ones land. */
  async function setWindow(win) {
    if (win === window.value) return
    window.value = win
    const name = agent.value
    if (!name) return
    await Promise.all([read(name, 'analytics'), read(name, 'summary')])
    // The switch did not land (and nothing newer was asked for): the charts on
    // screen are still the previous window's, so the control goes back to it.
    const shown = sources.analytics.window
    if (agent.value === name && window.value === win && shown && shown !== win) {
      window.value = shown
      // The schedules rollup may have switched on its own; bring it back in step.
      if (sources.summary.window !== shown) await read(name, 'summary')
    }
  }

  function historyAged() {
    return !!sources.history.data && Date.now() - historyReceivedAt > HISTORY_STALE_MS
  }

  /** The cheap, frequent refresh while the tab is on screen. */
  async function refreshLive() {
    const name = agent.value
    if (!name) return
    // An aged health week is re-read in place: the strip stays up meanwhile.
    const keys = historyAged() ? [...LIVE_SOURCES, 'history'] : LIVE_SOURCES
    await Promise.all(keys.map((key) => read(name, key)))
  }

  /** Retry one failed section. */
  function retry(key) {
    return agent.value ? read(agent.value, key) : undefined
  }

  return { agent, window, sources, load, setWindow, refreshLive, retry, reset }
})
