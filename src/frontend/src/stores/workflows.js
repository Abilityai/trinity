/**
 * Declared workflows — the page store for the Enterprise › Workflows screens
 * (trinity-enterprise#1551).
 *
 * Five reads, each slot with the standard flags (`hasLoaded`, `error`,
 * `loading`) so the views decide loading / empty / failed / ready (and stale)
 * through `utils/loadingState.js::viewState`, never from list length alone:
 *   list      GET /api/enterprise/workflows
 *   workflow  GET /api/enterprise/workflows/by-slug/{slug}            (Flow tab + header)
 *   board     GET …/by-slug/{slug}/runs?state=open  and  ?state=ended (Board tab)
 *   run       GET …/by-slug/{slug}/runs/{run_no}                      (run page)
 *   setup     GET …/by-slug/{slug}/setup                              (Setup tab)
 *
 * The reader is a seam: `setReader({...})` replaces any of the functions (the
 * tests do); `setReader(null)` restores the real API reader.
 *
 * Freshness: `onWorkflowChanged` is the hook the app socket calls on a thin
 * `workflow_changed` event (ids only, #918 — `/ws` is unfiltered, so a screen
 * re-reads through its own access-controlled route and never trusts a
 * payload). Every page that is open registers its loader with `follow()`:
 * the loader re-runs, debounced, after a change is heard, and every 30
 * seconds while the page is open.
 */
import { defineStore } from 'pinia'
import api from '@/api'

const BASE = '/api/enterprise/workflows'
export const POLL_MS = 30000
export const DEBOUNCE_MS = 400

const enc = (s) => encodeURIComponent(String(s))

/** The server's sentence for a refusal or failure; never a code. */
export function messageOf(e, fallback = 'The request failed.') {
  const d = e?.response?.data?.detail
  if (d && typeof d === 'object' && typeof d.message === 'string') return d.message
  if (typeof d === 'string') return d
  return fallback
}

// Per-run step state → the diagram's state words.
const RUN_STEP_STATE = {
  accepted: 'done',
  skipped: 'done',
  held: 'working',
  admitted: 'working',
  dispatched: 'working',
  checking: 'working',
  awaiting_approval: 'waiting',
  refused: 'stopped',
  failed: 'stopped',
  rejected: 'stopped',
  cancelled: 'stopped',
  pending: 'not_started',
}

export const apiReader = {
  async list() {
    const { data } = await api.get(BASE)
    return data
  },
  async workflow(slug) {
    const { data } = await api.get(`${BASE}/by-slug/${enc(slug)}`)
    return data
  },
  async board(slug) {
    const [open, ended] = await Promise.all([
      api.get(`${BASE}/by-slug/${enc(slug)}/runs`, { params: { state: 'open' } }),
      api.get(`${BASE}/by-slug/${enc(slug)}/runs`, { params: { state: 'ended', limit: 10 } }),
    ])
    return { open: open.data?.runs || [], ended: ended.data?.runs || [] }
  },
  async run(slug, runNo) {
    const [run, wf] = await Promise.all([
      api.get(`${BASE}/by-slug/${enc(slug)}/runs/${enc(runNo)}`),
      api.get(`${BASE}/by-slug/${enc(slug)}`),
    ])
    const r = run.data || {}
    const states = {}
    for (const s of Array.isArray(r.steps) ? r.steps : []) {
      states[s.station_key] = RUN_STEP_STATE[s.state] || 'unknown'
    }
    const steps = (wf.data?.steps || []).map((s) => ({ ...s }))
    for (const s of steps) if (!states[s.key]) states[s.key] = 'not_started'
    return {
      title: r.label,
      workflowName: r.workflow?.name || wf.data?.name,
      summary: [r.state_text, r.stop_reason_text].filter(Boolean).join(' — '),
      steps,
      states,
    }
  },
  async setup(slug) {
    const { data } = await api.get(`${BASE}/by-slug/${enc(slug)}/setup`)
    return data
  },
}

let reader = apiReader
export function setReader(r) {
  reader = r ? { ...apiReader, ...r } : apiReader
}

// --- following: debounced refetch on a heard change + 30 s poll while open ---
const followers = new Set()
let debounce = null

function rerunFollowers() {
  debounce = null
  for (const f of followers) f.load()
}

/** A page calls this on mount; call the returned function on unmount. */
export function follow(load) {
  const f = { load, timer: setInterval(load, POLL_MS) }
  followers.add(f)
  return () => {
    clearInterval(f.timer)
    followers.delete(f)
  }
}

function blank() {
  return { data: null, hasLoaded: false, loading: false, error: null }
}

async function runLoad(slot, fn) {
  slot.loading = true
  try {
    slot.data = await fn()
    slot.error = null
    slot.hasLoaded = true
  } catch (e) {
    // A failed refresh keeps what is on screen (stale); a failed first load is 'failed'.
    slot.error = messageOf(e, e?.message || 'The request failed.')
  } finally {
    slot.loading = false
  }
}

export const useWorkflowsStore = defineStore('workflows', {
  state: () => ({
    list: blank(), // data: { workflows: [...], empty_text? }
    workflow: blank(), // data: the overview body
    board: blank(), // data: { open: [run card], ended: [run card] }
    run: blank(), // data: { title, workflowName, summary, steps, states }
    setup: blank(), // data: the setup body
    workflowSlug: null,
    boardSlug: null,
    setupSlug: null,
    runRef: null,
    changes: 0,
    lastChange: null,
  }),
  actions: {
    async loadList() {
      await runLoad(this.list, () => reader.list())
    },
    async loadWorkflow(slug) {
      if (this.workflowSlug !== slug) {
        this.workflow = blank()
        this.workflowSlug = slug
      }
      await runLoad(this.workflow, () => reader.workflow(slug))
    },
    async loadBoard(slug) {
      if (this.boardSlug !== slug) {
        this.board = blank()
        this.boardSlug = slug
      }
      await runLoad(this.board, () => reader.board(slug))
    },
    async loadRun(slug, runNo) {
      const ref = `${slug}#${runNo}`
      if (this.runRef !== ref) {
        this.run = blank()
        this.runRef = ref
      }
      await runLoad(this.run, () => reader.run(slug, runNo))
    },
    async loadSetup(slug) {
      if (this.setupSlug !== slug) {
        this.setup = blank()
        this.setupSlug = slug
      }
      await runLoad(this.setup, () => reader.setup(slug))
    },

    /**
     * Start a run / Pause / Resume — the module's own routes, addressed by the
     * workflow id the overview carries (never rendered). Resolves to
     * `{ ok, message }`; a refusal carries the server's sentence.
     */
    async act(verb) {
      const id = this.workflow.data?.id
      if (!id) return { ok: false, message: 'This workflow is not loaded yet.' }
      const path = { start: 'runs', pause: 'pause', resume: 'resume' }[verb]
      if (!path) return { ok: false, message: 'Unknown action.' }
      try {
        await api.post(`${BASE}/${enc(id)}/${path}`, {})
      } catch (e) {
        return { ok: false, message: messageOf(e, 'The platform refused this.') }
      }
      if (this.workflowSlug) await this.loadWorkflow(this.workflowSlug)
      return { ok: true, message: '' }
    },

    onWorkflowChanged(data) {
      const workflowId = data?.workflow_id
      if (!workflowId) return
      this.lastChange = { workflowId, runId: data.run_id ?? null }
      this.changes += 1
      if (debounce) clearTimeout(debounce)
      debounce = setTimeout(rerunFollowers, DEBOUNCE_MS)
    },
  },
})
