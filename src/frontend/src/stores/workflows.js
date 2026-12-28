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
 * and, for the run page and the Measures tab (trinity-enterprise#1639, #1554):
 *   events    GET …/by-slug/{slug}/runs/{run_no}/events?latest=N        (Record)
 *   step      GET …/by-slug/{slug}/runs/{run_no}/steps/{key}[?values=true]
 *   measures  GET …/by-slug/{slug}/measures?days=&version=             (Measures tab)
 *
 * and, for the create-and-change form (trinity-enterprise#1655):
 *   catalog   GET  /catalog                 (playbooks, who must agree, limit numbers, examples)
 *   form      GET  /{id}/form               (the latest saved version, to prefill an edit)
 *   check     POST /check[?workflow_id=]    (every refusal by step + who must agree; writes nothing)
 * and the two saves through the existing acts: create = POST "" (declare),
 * change = PUT /{id} (save a version), with the limits act PUT /{id}/limits
 * called first on an edit whose limits changed (a save never changes limits).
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
import { track } from '@/utils/productAnalytics'

const BASE = '/api/enterprise/workflows'
export const POLL_MS = 30000
export const DEBOUNCE_MS = 400
export const RECORD_LATEST = 8
export const VALUES_REFUSED =
  "You can't read these values: only people who can open the step's agent may read them."

const enc = (s) => encodeURIComponent(String(s))

// trinity-enterprise#1872: a run's state as product analytics names its end. `completed` is finished;
// `failed` and `rejected` are failed; `stopped` can still be retried and `cancelled` was a person's
// choice, so neither is reported as an end.
const RUN_ENDED = { completed: 'finished', failed: 'failed', rejected: 'failed' }

/** A fresh Idempotency-Key for one start a person asked for (randomUUID needs a secure context). */
export function newStartKey() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return `wf-start:${crypto.randomUUID()}`
  return `wf-start:${Date.now().toString(36)}${Math.random().toString(36).slice(2, 12)}`
}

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
  // trinity-enterprise#1655: the Archived filter reads only the archived ones.
  async list(opts = {}) {
    const { data } = await api.get(BASE, opts.archived ? { params: { archived: true } } : undefined)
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
    return { open: open.data?.runs || [], ended: ended.data?.runs || [], queue_text: open.data?.queue_text || '' }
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
    for (const s of Array.isArray(r.page_steps) ? r.page_steps : []) {
      states[s.key] = RUN_STEP_STATE[s.state] || 'unknown'
    }
    const steps = (wf.data?.steps || []).map((s) => ({ ...s }))
    for (const s of steps) if (!states[s.key]) states[s.key] = 'not_started'
    return {
      ...r,
      title: r.label,
      workflowName: r.workflow?.name || wf.data?.name,
      summary: [r.state_text, r.stop_reason_text].filter(Boolean).join(' — '),
      steps,
      states,
      pageSteps: Array.isArray(r.page_steps) ? r.page_steps : [],
    }
  },
  async events(slug, runNo, latest) {
    const params = latest ? { latest } : {}
    const { data } = await api.get(`${BASE}/by-slug/${enc(slug)}/runs/${enc(runNo)}/events`, { params })
    return data
  },
  async step(slug, runNo, key, values = false) {
    const params = values ? { values: true } : {}
    const { data } = await api.get(`${BASE}/by-slug/${enc(slug)}/runs/${enc(runNo)}/steps/${enc(key)}`, { params })
    return data
  },
  async measures(slug, days, version) {
    const params = {}
    if (days) params.days = days
    if (version) params.version = version
    const { data } = await api.get(`${BASE}/by-slug/${enc(slug)}/measures`, { params })
    return data
  },
  async setup(slug) {
    const { data } = await api.get(`${BASE}/by-slug/${enc(slug)}/setup`)
    return data
  },
  async catalog() {
    const { data } = await api.get(`${BASE}/catalog`)
    return data
  },
  async form(slug) {
    const wf = await api.get(`${BASE}/by-slug/${enc(slug)}`)
    const id = wf.data?.id
    if (!id) throw new Error('This workflow was not found.')
    const { data } = await api.get(`${BASE}/${enc(id)}/form`)
    return data
  },
  async check(body, workflowId) {
    const params = workflowId ? { workflow_id: workflowId } : {}
    const { data } = await api.post(`${BASE}/check`, body, { params })
    return data
  },
}

/** A save's refusal as the form shows it: the code, the server's sentence and the step it concerns. */
export function refusalOf(e) {
  const d = e?.response?.data?.detail
  if (d && typeof d === 'object') {
    const { code = null, message, step, station, ...extra } = d
    return { ...extra, code, message: messageOf(e), step: step ?? station ?? null }
  }
  return { code: null, message: messageOf(e, 'The platform refused this.'), step: null }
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
    listArchived: false, // trinity-enterprise#1655: the list's Archived filter, off by default
    workflow: blank(), // data: the overview body
    board: blank(), // data: { open: [run card], ended: [run card], queue_text }
    run: blank(), // data: the run page body + { title, workflowName, summary, steps, states, pageSteps }
    events: blank(), // data: { events: [...], total, latest, more_text }
    step: blank(), // data: one step's sentences and tries (values only when asked and allowed)
    measures: blank(), // data: the Measures body
    eventsFull: false,
    stepRef: null,
    measuresRef: null,
    setup: blank(), // data: the setup body
    catalog: blank(), // data: the form's catalog (ent#1655)
    form: blank(), // data: the latest saved version to prefill an edit (ent#1655)
    formSlug: null,
    workflowSlug: null,
    boardSlug: null,
    setupSlug: null,
    runRef: null,
    changes: 0,
    lastChange: null,
  }),
  actions: {
    async loadList() {
      await runLoad(this.list, () => reader.list({ archived: this.listArchived }))
    },
    /** The Archived filter: a different set, so the list starts over (an older read lands in the old slot). */
    async setListArchived(on) {
      if (this.listArchived === !!on) return
      this.listArchived = !!on
      this.list = blank()
      await this.loadList()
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
        this.events = blank()
        this.step = blank()
        this.stepRef = null
        this.eventsFull = false
        this.runRef = ref
      }
      const was = this.run.hasLoaded && this.runRef === ref ? this.run.data?.state : null
      await runLoad(this.run, () => reader.run(slug, runNo))
      // Reported once, when this page sees a run it watched while open reach its end.
      const outcome = RUN_ENDED[this.run.data?.state]
      if (outcome && was && !RUN_ENDED[was] && was !== 'cancelled') track('workflow_run_ended', { outcome })
    },
    /** The run's Record: the latest 8, or every event once "Full history" is open. */
    async loadEvents(slug, runNo, full = this.eventsFull) {
      this.eventsFull = Boolean(full)
      await runLoad(this.events, () => reader.events(slug, runNo, this.eventsFull ? null : RECORD_LATEST))
    },
    /** One step's panel; `values` asks for the values (a 404 means the person may not read them). */
    async loadStep(slug, runNo, key, values = false) {
      const ref = `${slug}#${runNo}#${key}`
      if (this.stepRef !== ref) {
        this.step = blank()
        this.stepRef = ref
      }
      if (!values) {
        await runLoad(this.step, () => reader.step(slug, runNo, key, false))
        return { ok: !this.step.error, message: this.step.error || '' }
      }
      try {
        this.step.data = await reader.step(slug, runNo, key, true)
        this.step.hasLoaded = true
        return { ok: true, message: '' }
      } catch (e) {
        return {
          ok: false,
          message: e?.response?.status === 404 ? VALUES_REFUSED : messageOf(e, VALUES_REFUSED),
        }
      }
    },
    async loadMeasures(slug, days = 30, version = '') {
      const ref = `${slug}#${days}#${version || ''}`
      if (this.measuresRef !== ref) {
        // Keep the previous period on screen while the new one loads (no reflow);
        // a different workflow starts blank.
        if (!this.measuresRef || !this.measuresRef.startsWith(`${slug}#`)) this.measures = blank()
        this.measuresRef = ref
      }
      await runLoad(this.measures, () => reader.measures(slug, days, version || null))
    },

    /**
     * The run page's actions — the module's existing routes, addressed by the
     * run id the run body carries (never rendered). Resolves to
     * `{ ok, message }`; a refusal carries the server's sentence.
     */
    async runAct(verb, opts = {}) {
      const r = this.run.data
      if (!r?.id) return { ok: false, message: 'This run is not loaded yet.' }
      const id = enc(r.id)
      const key = opts.stepKey ? enc(opts.stepKey) : ''
      const path = {
        approve: `runs/${id}/steps/${key}/approve`,
        reject: `runs/${id}/steps/${key}/reject`,
        retry: `runs/${id}/retry`,
        cancel: `runs/${id}/cancel`,
      }[verb]
      if (!path || ((verb === 'approve' || verb === 'reject') && !key)) {
        return { ok: false, message: 'Unknown action.' }
      }
      const body = verb === 'retry' ? { acknowledge_may_have_acted: opts.acknowledged === true } : {}
      try {
        await api.post(`${BASE}/${path}`, body)
      } catch (e) {
        return { ok: false, message: messageOf(e, 'The platform refused this.') }
      }
      if (verb === 'approve' || verb === 'reject') {
        track('workflow_approval_decided', { decision: verb === 'approve' ? 'approved' : 'rejected' })
      }
      const [slug, runNo] = String(this.runRef || '').split('#')
      if (slug && runNo) {
        await this.loadRun(slug, runNo)
        await this.loadEvents(slug, runNo)
      }
      return { ok: true, message: '' }
    },

    async loadSetup(slug) {
      if (this.setupSlug !== slug) {
        this.setup = blank()
        this.setupSlug = slug
      }
      await runLoad(this.setup, () => reader.setup(slug))
    },

    /**
     * Start a run / Pause / Resume / Archive / Restore — the module's own routes, addressed by the
     * workflow id the overview carries (never rendered). Resolves to
     * `{ ok, message, run }`; a refusal carries the server's sentence. A
     * start may carry `fields` (ent#1551 round 4: the overview's start_fields).
     * `opts.idempotencyKey` goes out as the Idempotency-Key header (Invariant #18): the
     * start route replays a repeated key instead of starting a second run (trinity#5252 must-fix 7).
     */
    async act(verb, body = {}, opts = {}) {
      const id = this.workflow.data?.id
      if (!id) return { ok: false, message: 'This workflow is not loaded yet.' }
      const path = { start: 'runs', pause: 'pause', resume: 'resume', archive: 'archive', restore: 'restore' }[verb]
      if (!path) return { ok: false, message: 'Unknown action.' }
      let res
      try {
        res = opts.idempotencyKey
          ? await api.post(`${BASE}/${enc(id)}/${path}`, body, { headers: { 'Idempotency-Key': opts.idempotencyKey } })
          : await api.post(`${BASE}/${enc(id)}/${path}`, body)
      } catch (e) {
        return { ok: false, message: messageOf(e, 'The platform refused this.') }
      }
      if (verb === 'start') track('workflow_run_started')
      if (this.workflowSlug) await this.loadWorkflow(this.workflowSlug)
      return { ok: true, message: '', run: res?.data?.run || null }
    },

    // --- the create-and-change form (trinity-enterprise#1655) ---
    async loadCatalog() {
      await runLoad(this.catalog, () => reader.catalog())
    },
    /**
     * The form read is a one-shot prefill, never a refresh: every call starts the slot blank, so a
     * page never prefills from an earlier visit's read (another workflow, or the version before a
     * save — trinity#5252 must-fix 4). An older read still in flight lands in the replaced slot.
     */
    async loadForm(slug) {
      this.form = blank()
      this.formSlug = slug
      await runLoad(this.form, () => reader.form(slug))
    },
    /** The check read: `{ ok, data }`, or `{ ok: false, message }` when the read itself failed. */
    async checkDeclaration(body, workflowId = null) {
      try {
        return { ok: true, data: await reader.check(body, workflowId) }
      } catch (e) {
        return { ok: false, message: messageOf(e, 'Could not check this workflow.') }
      }
    },
    /** Create: the existing declare. Resolves `{ ok, workflow }` or `{ ok: false, refusal }`. */
    async createWorkflow(body) {
      try {
        const { data } = await api.post(BASE, body)
        track('workflow_created')
        return { ok: true, workflow: data?.workflow || data || null }
      } catch (e) {
        return { ok: false, refusal: refusalOf(e) }
      }
    },
    /** Change: the existing save-version. */
    async saveVersion(workflowId, body) {
      try {
        const { data } = await api.put(`${BASE}/${enc(workflowId)}`, body)
        return { ok: true, data }
      } catch (e) {
        return { ok: false, refusal: refusalOf(e) }
      }
    },
    /** The limits act, on an edit whose limits changed. */
    async setLimits(workflowId, limits) {
      try {
        const { data } = await api.put(`${BASE}/${enc(workflowId)}/limits`, limits)
        return { ok: true, data }
      } catch (e) {
        return { ok: false, refusal: refusalOf(e) }
      }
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
