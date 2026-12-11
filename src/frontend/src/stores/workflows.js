/**
 * Workflows store: the hook the run screens follow.
 *
 * A ``workflow_changed`` WebSocket event is a thin trigger: it carries the
 * workflow id and run id only (#918, ``/ws`` is unfiltered), so a screen
 * re-reads through its own access-controlled route instead of trusting a
 * broadcast payload. ``changes`` counts every change heard; ``lastChange`` is
 * the latest; a screen watches either and re-reads when it names its workflow
 * or run.
 */
import { defineStore } from 'pinia'

export const useWorkflowsStore = defineStore('workflows', {
  state: () => ({
    changes: 0,
    lastChange: null,
  }),
  actions: {
    onWorkflowChanged(data) {
      const workflowId = data?.workflow_id
      if (!workflowId) return
      this.lastChange = { workflowId, runId: data.run_id ?? null }
      this.changes += 1
    },
  },
})
