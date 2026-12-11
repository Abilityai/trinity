/**
 * Declared workflows — the page store for the Enterprise › Workflows screens
 * (trinity-enterprise#1551).
 *
 * Three surfaces, each with the standard flags (`hasLoaded`, `error`,
 * `loading`) so the views decide loading / empty / failed / ready through
 * `utils/loadingState.js::viewState` and never from list length alone.
 *
 * The read itself is a seam: `setReader({ list, workflow, run })` installs
 * the functions that fetch, each returning the plain-words shape the screens
 * render. This slice ships the screens without a reader; until one is
 * installed every load ends FAILED with a message that says so — never a
 * synthetic empty list, which would claim "you have no workflows".
 */
import { defineStore } from 'pinia'

export const NO_READER_MESSAGE = "Workflows can't be read on this instance yet."

let reader = null
export function setReader(r) {
  reader = r || null
}

function blank() {
  return { data: null, hasLoaded: false, loading: false, error: null }
}

async function runLoad(slot, fn) {
  slot.loading = true
  try {
    if (!fn) throw new Error(NO_READER_MESSAGE)
    slot.data = await fn()
    slot.error = null
    slot.hasLoaded = true
  } catch (e) {
    // A failed refresh keeps what is on screen (stale); a failed first load is 'failed'.
    slot.error = e?.message || 'The request failed.'
  } finally {
    slot.loading = false
  }
}

export const useWorkflowsStore = defineStore('workflows', {
  state: () => ({
    list: blank(),       // data: [{ slug, name, summary? }]
    workflow: blank(),   // data: { name, summary?, steps: [...], pills? }
    run: blank(),        // data: { title, workflowName, summary?, steps: [...], states }
    workflowSlug: null,
    runRef: null,
    changes: 0,
    lastChange: null,
  }),
  actions: {
    async loadList() {
      await runLoad(this.list, reader?.list && (() => reader.list()))
    },
    async loadWorkflow(slug) {
      if (this.workflowSlug !== slug) {
        this.workflow = blank()
        this.workflowSlug = slug
      }
      await runLoad(this.workflow, reader?.workflow && (() => reader.workflow(slug)))
    },
    async loadRun(slug, runNo) {
      const ref = `${slug}#${runNo}`
      if (this.runRef !== ref) {
        this.run = blank()
        this.runRef = ref
      }
      await runLoad(this.run, reader?.run && (() => reader.run(slug, runNo)))
    },
    // The run screens follow a thin ``workflow_changed`` event (ids only, #918).
    onWorkflowChanged(data) {
      const workflowId = data?.workflow_id
      if (!workflowId) return
      this.lastChange = { workflowId, runId: data.run_id ?? null }
      this.changes += 1
    },
  },
})
