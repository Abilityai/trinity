<script setup>
/**
 * The Board tab of one workflow (trinity-enterprise#1551): a "Waiting to
 * start" column and one per step, a card per open run where it is now, and
 * the finished runs below. A wide board scrolls inside its own bounded
 * region, never the page. Step keys only group the cards; never rendered.
 */
import { computed } from 'vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { KIND_VARIANT, RUN_VARIANT, runVariant } from './workflowWords'
import WorkflowPageState from './WorkflowPageState.vue'

const props = defineProps({
  wf: { type: Object, required: true },
  slug: { type: String, required: true },
})
const store = useWorkflowsStore()

const open = computed(() => (Array.isArray(store.board.data?.open) ? store.board.data.open : []))
const ended = computed(() => (Array.isArray(store.board.data?.ended) ? store.board.data.ended : []))
const view = computed(() => viewState({ ...store.board, count: 1 }))

const columns = computed(() => {
  const steps = Array.isArray(props.wf.steps) ? props.wf.steps : []
  const byKey = {}
  for (const r of open.value) {
    const k = r.at_step?.key
    if (k != null) (byKey[k] ||= []).push(r)
  }
  return [
    {
      id: 'queue',
      name: 'Waiting to start',
      sub: store.board.data?.queue_text || '',
      runs: open.value.filter((r) => r.state === 'queued'),
    },
    ...steps.map((s) => ({ id: s.key, name: s.name, step: s, runs: byKey[s.key] || [] })),
  ]
})

// Up to eight columns share the width equally (min 128px each, gap 8px) so
// they fit the 1104px content area; beyond eight the board scrolls (#1639).
const FIT_COLUMNS = 8
const gridStyle = computed(() => {
  const n = columns.value.length || 1
  return n <= FIT_COLUMNS
    ? { gridTemplateColumns: `repeat(${n}, minmax(128px, 1fr))` }
    : { gridTemplateColumns: `repeat(${n}, 176px)` }
})
const counts = computed(() => ({
  open: open.value.length,
  waiting: open.value.filter((r) => r.at_step?.step_state === 'awaiting_approval').length,
  stopped: open.value.filter((r) => r.state === 'stopped').length,
}))

function badge(r) {
  if (r.display_state === 'waiting_on_person') return { text: r.state_text, variant: 'urgent' }
  if (r.state === 'running' && r.at_step?.step_state === 'awaiting_approval') return { text: r.at_step.step_state_text, variant: 'urgent' }
  return { text: r.state_text, variant: RUN_VARIANT[r.state] || 'neutral' }
}
function why(r) {
  if (r.state === 'stopped') return r.stop_reason_text || ''
  if (r.state === 'queued') return r.queue?.text || ''
  return ''
}
function here(r) {
  if (r.state === 'queued') return r.queue?.queued_at_text ? `Waiting since ${r.queue.queued_at_text}` : ''
  if (r.at_step?.seconds_text) return `${r.at_step.seconds_text} here`
  return ''
}
function cardBorder(r) {
  if (r.state === 'stopped') return 'border-status-danger-500 dark:border-status-danger-400'
  if (r.at_step?.step_state === 'awaiting_approval') return 'border-status-urgent-500 dark:border-status-urgent-400'
  if (r.state === 'running') return 'border-status-info-500 dark:border-status-info-400'
  return 'border-gray-200 dark:border-gray-750'
}
const startedBy = (r) => r.started_by_text || r.started_by_email || 'An agent'
const runLink = (r) => `/enterprise/workflows/${encodeURIComponent(props.slug)}/runs/${encodeURIComponent(r.run_no)}`
</script>

<template>
  <WorkflowPageState
    :state="view.state"
    :stale="view.stale"
    subject="the board"
    :error="store.board.error || ''"
    :retrying="store.board.loading"
    @retry="store.loadBoard(slug)"
  >
    <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
      <p class="text-sm text-gray-700 dark:text-gray-300">Each column is a step, each card a run. Cards move by themselves as steps finish.</p>
      <div class="flex flex-wrap gap-2" data-testid="workflow-board-counts">
        <BaseBadge variant="info">{{ counts.open }} open</BaseBadge>
        <BaseBadge v-if="counts.waiting" variant="urgent">{{ counts.waiting }} waiting on a person</BaseBadge>
        <BaseBadge v-if="counts.stopped" variant="danger">{{ counts.stopped }} stopped</BaseBadge>
      </div>
    </div>

    <div class="overflow-x-auto max-h-[70vh] overflow-y-auto mb-4" role="region" aria-label="Open runs by step" tabindex="0" data-testid="workflow-board">
      <div class="grid gap-2 pb-2" :style="gridStyle" data-testid="workflow-board-grid">
        <section
          v-for="c in columns"
          :key="c.id"
          class="min-w-0 rounded-lg bg-gray-100 dark:bg-gray-800 p-2.5 break-words"
          data-testid="workflow-board-column"
        >
          <header class="mb-2 space-y-0.5">
            <div class="flex items-baseline justify-between gap-2">
              <h3 class="min-w-0 text-sm font-[650] leading-snug text-gray-900 dark:text-gray-100">{{ c.name }}</h3>
              <span class="text-[12.5px] text-gray-600 dark:text-gray-400 tabular-nums">{{ c.runs.length }}</span>
            </div>
            <p v-if="c.sub" class="text-[12px] leading-snug text-gray-600 dark:text-gray-300">{{ c.sub }}</p>
            <div v-if="c.step" class="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 min-w-0" data-testid="workflow-board-column-meta">
              <BaseBadge size="sm" :variant="KIND_VARIANT[c.step.kind] || 'neutral'">{{ c.step.kind_label }}</BaseBadge>
              <span class="min-w-0 truncate text-[12px] leading-snug text-gray-600 dark:text-gray-300" :title="c.step.agent">{{ c.step.agent }}</span>
            </div>
          </header>
          <p v-if="!c.runs.length" class="rounded-md border border-dashed border-gray-300 dark:border-gray-700 py-4 text-center text-[12.5px] text-gray-500 dark:text-gray-400">
            No runs here
          </p>
          <ul v-else class="space-y-2">
            <li v-for="r in c.runs" :key="r.run_no">
              <div class="min-w-0 rounded-md border bg-white dark:bg-gray-900 p-2 break-words" :class="cardBorder(r)" data-testid="workflow-board-card">
                <router-link :to="runLink(r)" class="text-sm font-[650] text-action-primary-700 dark:text-action-primary-300 hover:underline">{{ r.label }}</router-link>
                <p class="text-[12.5px] text-gray-700 dark:text-gray-300">{{ startedBy(r) }}</p>
                <p v-if="here(r)" class="text-[12.5px] text-gray-600 dark:text-gray-400">{{ here(r) }}</p>
                <BaseBadge class="mt-1 max-w-full whitespace-normal" :variant="badge(r).variant">{{ badge(r).text }}</BaseBadge>
                <p v-if="why(r)" class="mt-1 text-[12.5px] text-gray-700 dark:text-gray-300" data-testid="workflow-board-why">{{ why(r) }}</p>
                <p v-if="r.at_step?.others" class="mt-1 text-[12.5px] text-gray-600 dark:text-gray-400" :title="r.at_step.others_text">
                  +{{ r.at_step.others }} more
                </p>
              </div>
            </li>
          </ul>
        </section>
      </div>
    </div>

    <BaseCard data-testid="workflow-finished">
      <h3 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-2">Finished</h3>
      <p v-if="!ended.length" class="text-sm text-gray-600 dark:text-gray-300">No run has finished yet.</p>
      <div v-else class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">
              <th class="py-2 pr-3">Run</th>
              <th class="py-2 pr-3">Started by</th>
              <th class="py-2 pr-3">Ended as</th>
              <th class="py-2 pr-3">Ended</th>
              <th class="py-2 text-right">Time taken</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in ended" :key="r.run_no" class="border-t border-gray-200 dark:border-gray-750">
              <td class="py-2 pr-3 font-[550]">
                <router-link :to="runLink(r)" class="text-action-primary-700 dark:text-action-primary-300 hover:underline">{{ r.label }}</router-link>
              </td>
              <td class="py-2 pr-3">{{ startedBy(r) }}</td>
              <td class="py-2 pr-3"><BaseBadge :variant="runVariant(r)">{{ r.state_text }}</BaseBadge></td>
              <td class="py-2 pr-3">{{ r.finished_at_text || r.stopped_at_text || '' }}</td>
              <td class="py-2 text-right tabular-nums">{{ r.seconds_text || '' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </BaseCard>
  </WorkflowPageState>
</template>
