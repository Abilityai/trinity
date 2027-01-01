<script setup>
/**
 * The Board tab of one workflow (trinity-enterprise#1551; redesign pass of
 * chain-ent1549, mockup v2 "4-board"): a "Waiting to start" column and one
 * per step. A column with no run collapses to a thin strip (kind icon, 0, the
 * name written vertically); the columns with runs share the width. A card is
 * the run number, its starter and the time it has been here. The finished
 * runs follow as one-line rows. Step keys only group the cards; never rendered.
 */
import { computed } from 'vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import { ClockIcon } from '@heroicons/vue/20/solid'
import WorkflowKindIcon from '@/components/workflows/WorkflowKindIcon.vue'
import WorkflowPerson from '@/components/workflows/WorkflowPerson.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { runDot } from './workflowWords'
import { startedByAgent } from './workflowStarters'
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
  // trinity#5252 smaller 7: an open run on no column above (a step its own version has and the
  // current one does not, or between two steps) still gets a card, in a column shown only then.
  const shown = new Set(steps.map((s) => s.key))
  const other = open.value.filter((r) => r.state !== 'queued' && !shown.has(r.at_step?.key))
  return [
    {
      id: 'queue',
      name: 'Waiting to start',
      sub: store.board.data?.queue_text || '',
      runs: open.value.filter((r) => r.state === 'queued'),
    },
    ...steps.map((s) => ({ id: s.key, name: s.name, step: s, runs: byKey[s.key] || [] })),
    ...(other.length
      ? [{ id: 'other', other: true, name: 'Elsewhere', sub: 'On a step of an earlier version, or between two steps.', runs: other }]
      : []),
  ]
})
// Where an "Elsewhere" run is: its own step's name (from its own version), else between steps.
const placeOf = (r) => r.at_step?.name || 'Between steps'

const counts = computed(() => ({
  open: open.value.length,
  waiting: open.value.filter((r) => r.at_step?.step_state === 'awaiting_approval').length,
  stopped: open.value.filter((r) => r.state === 'stopped').length,
}))

function why(r) {
  if (r.state === 'stopped') return r.stop_reason_text || ''
  if (r.state === 'queued') return r.queue?.text || ''
  return ''
}
function here(r) {
  if (r.state === 'queued') return r.queue?.queued_at_text || ''
  return r.at_step?.seconds_text || ''
}
const waiting = (r) => r.at_step?.step_state === 'awaiting_approval'
function cardTitle(r) {
  return [r.state_text, why(r), r.at_step?.others_text].filter(Boolean).join(' ')
}
// The person shown on a column header: who decides an approval, else the step's agent.
const whoOf = (s) => (s?.approval?.deciders_email || [])[0] || s?.agent || ''
function cardBorder(r) {
  if (r.state === 'stopped') return 'border-status-danger-500 dark:border-status-danger-400'
  if (r.at_step?.step_state === 'awaiting_approval') return 'border-status-urgent-500 dark:border-status-urgent-400'
  if (r.state === 'running') return 'border-status-info-500 dark:border-status-info-400'
  return 'border-gray-200 dark:border-gray-750'
}
const colBorder = (c) => (c.runs.some(waiting) ? 'border-status-urgent-500 dark:border-status-urgent-400' : 'border-gray-200 dark:border-gray-750')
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
    <div class="flex flex-wrap items-center justify-between gap-2 mb-3" data-testid="workflow-board-counts">
      <p class="text-[12.5px] text-gray-600 dark:text-gray-400">{{ counts.open }} open run{{ counts.open === 1 ? '' : 's' }}</p>
      <span class="flex gap-2">
        <BaseBadge v-if="counts.waiting" variant="urgent">{{ counts.waiting }} waiting on a person</BaseBadge>
        <BaseBadge v-if="counts.stopped" variant="danger">{{ counts.stopped }} stopped</BaseBadge>
      </span>
    </div>

    <div class="overflow-x-auto mb-4" role="region" aria-label="Open runs by step" tabindex="0" data-testid="workflow-board">
      <div class="flex min-h-[22rem] gap-2 pb-1" data-testid="workflow-board-grid">
        <section
          v-for="c in columns"
          :key="c.id"
          class="rounded-lg border bg-white dark:bg-gray-800"
          :class="[c.runs.length ? 'min-w-[12rem] flex-1 p-3' : 'w-12 flex-none py-3', colBorder(c)]"
          :title="c.runs.length ? undefined : [c.name, c.sub].filter(Boolean).join(': ')"
          :data-empty="c.runs.length ? undefined : 'true'"
          :data-other="c.other ? 'true' : undefined"
          data-testid="workflow-board-column"
        >
          <template v-if="!c.runs.length">
            <div class="flex h-full flex-col items-center gap-2">
              <WorkflowKindIcon :kind="c.step ? c.step.kind : 'queue'" :label="c.step?.kind_label || 'Waiting to start'" size="sm" />
              <span class="text-[12px] tabular-nums text-gray-500 dark:text-gray-400">0</span>
              <h3 class="truncate text-[12.5px] font-[650] text-gray-600 dark:text-gray-300 [writing-mode:vertical-rl]">{{ c.name }}</h3>
            </div>
          </template>
          <template v-else>
            <header class="mb-3 flex min-w-0 items-center gap-2" :title="c.sub || undefined">
              <WorkflowKindIcon :kind="c.step ? c.step.kind : c.other ? 'unknown' : 'queue'" :label="c.step?.kind_label || (c.other ? c.name : 'Waiting to start')" />
              <h3 class="truncate text-sm font-[650] text-gray-900 dark:text-gray-100" :title="c.name">{{ c.name }}</h3>
              <WorkflowPerson v-if="c.step && whoOf(c.step)" :name="whoOf(c.step)" class="text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="workflow-board-column-meta" />
              <span class="ml-auto text-[12.5px] tabular-nums text-gray-600 dark:text-gray-400">{{ c.runs.length }}</span>
            </header>
            <ul class="grid gap-2 [grid-template-columns:repeat(auto-fill,minmax(10.5rem,1fr))]">
              <li v-for="r in c.runs" :key="r.run_no">
                <div class="rounded-md border bg-gray-50 dark:bg-gray-900 px-3 py-2" :class="[c.other ? 'min-h-[4.5rem]' : 'h-[4.5rem]', cardBorder(r)]" :title="cardTitle(r)" data-testid="workflow-board-card">
                  <div class="flex items-center justify-between gap-2">
                    <router-link :to="runLink(r)" class="truncate text-sm font-[650] text-action-primary-700 dark:text-action-primary-300 hover:underline">{{ r.label }}</router-link>
                    <span v-if="here(r)" class="inline-flex flex-none items-center gap-1 text-[12px] tabular-nums" :class="waiting(r) ? 'text-status-urgent-700 dark:text-status-urgent-400' : 'text-gray-600 dark:text-gray-400'">
                      <ClockIcon class="h-3 w-3" aria-hidden="true" />{{ here(r) }}
                    </span>
                  </div>
                  <div class="mt-1.5 flex min-w-0 items-center gap-2 text-[12.5px] text-gray-700 dark:text-gray-300">
                    <span v-if="startedByAgent(r)" class="truncate" :title="startedByAgent(r)" data-testid="workflow-run-started-by-agent">{{ startedByAgent(r) }}</span><WorkflowPerson v-else :name="startedBy(r)" />
                    <span v-if="r.at_step?.others" class="ml-auto text-gray-500 dark:text-gray-400">+{{ r.at_step.others }}</span>
                  </div>
                  <p v-if="c.other" class="mt-1 truncate text-[12.5px] text-gray-600 dark:text-gray-400" :title="placeOf(r)" data-testid="workflow-board-place">{{ placeOf(r) }}</p>
                  <span v-if="why(r)" class="sr-only" data-testid="workflow-board-why">{{ why(r) }}</span>
                </div>
              </li>
            </ul>
          </template>
        </section>
      </div>
    </div>

    <BaseCard data-testid="workflow-finished">
      <h3 class="text-base font-[650] text-gray-900 dark:text-gray-100 mb-1">Finished</h3>
      <p v-if="!ended.length" class="py-2 text-sm text-gray-500 dark:text-gray-400">–</p>
      <table v-else class="w-full table-fixed text-sm">
        <colgroup><col style="width: 16%" /><col style="width: 22%" /><col style="width: 26%" /><col style="width: 22%" /><col style="width: 14%" /></colgroup>
        <tbody>
          <tr v-for="r in ended" :key="r.run_no" class="h-11 border-t border-gray-200 dark:border-gray-750 first:border-t-0">
            <td class="pr-3 font-[650]">
              <router-link :to="runLink(r)" class="text-action-primary-700 dark:text-action-primary-300 hover:underline">{{ r.label }}</router-link>
            </td>
            <td class="pr-3 text-gray-800 dark:text-gray-200"><span v-if="startedByAgent(r)" class="block max-w-full truncate" :title="startedByAgent(r)" data-testid="workflow-run-started-by-agent">{{ startedByAgent(r) }}</span><WorkflowPerson v-else :name="startedBy(r)" class="max-w-full" /></td>
            <td class="pr-3" :title="r.stop_reason_text || undefined">
              <span class="flex min-w-0 items-center gap-2 text-gray-800 dark:text-gray-200">
                <span class="h-2 w-2 flex-none rounded-full" :class="runDot(r)" aria-hidden="true" /><span class="truncate">{{ r.state_text }}</span>
              </span>
            </td>
            <td class="pr-3 truncate text-gray-600 dark:text-gray-400">{{ r.finished_at_text || r.stopped_at_text || '' }}</td>
            <td class="text-right tabular-nums text-gray-700 dark:text-gray-300">{{ r.seconds_text || '' }}</td>
          </tr>
        </tbody>
      </table>
    </BaseCard>
  </WorkflowPageState>
</template>
