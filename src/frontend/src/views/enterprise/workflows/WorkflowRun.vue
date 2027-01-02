<script setup>
/**
 * Enterprise › Workflows › one workflow › one run (trinity-enterprise#1551, #1639).
 *
 * Header sentence, "Where this run is" (the flow diagram coloured for this
 * run), the Steps table, the selected-step panel (sentences; values only on
 * request, a refusal said plainly), the "Waiting on you" card (Approve /
 * Reject only when `may` allows, otherwise who it waits for), the stopped
 * line (Retry with the acknowledgement tick when required, Cancel run behind
 * a confirm) and the Record with a "Full history" expansion. Every word on
 * screen is one of the server's text fields — never a key, id, slug or code.
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import NavBar from '@/components/NavBar.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import { CheckIcon, ClockIcon, ChevronRightIcon, LockClosedIcon, XMarkIcon } from '@heroicons/vue/20/solid'
import WorkflowKindIcon from '@/components/workflows/WorkflowKindIcon.vue'
import WorkflowPerson from '@/components/workflows/WorkflowPerson.vue'
import WorkflowLegend from '@/components/workflows/WorkflowLegend.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import { useWorkflowsStore, follow } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { KIND_VARIANT, runVariant, seatShort, shortName } from './workflowWords'
import WorkflowPageState from './WorkflowPageState.vue'
import { startedByAgent } from './workflowStarters'

const route = useRoute()
const store = useWorkflowsStore()

const slug = computed(() => String(route.params.slug || ''))
const runNo = computed(() => String(route.params.runNo || ''))
const selected = ref(null)
const values = ref(null) // { ok, message } after "Read it"
const reading = ref(false)

// A re-read keeps values a person asked for: it asks for them again, and when they can no longer
// be given the reason shows and "Read it" comes back (trinity#5252 smaller 5).
async function loadStep() {
  if (!selected.value) return
  if (!values.value?.ok) return store.loadStep(slug.value, runNo.value, selected.value)
  const key = selected.value
  const res = await store.loadStep(slug.value, runNo.value, key, true)
  if (!res.ok && selected.value === key && values.value?.ok) {
    values.value = res
    await store.loadStep(slug.value, runNo.value, key)
  }
}
function load() {
  if (!slug.value || !runNo.value) return
  store.loadRun(slug.value, runNo.value)
  store.loadEvents(slug.value, runNo.value)
  loadStep()
}
watch([slug, runNo], () => {
  selected.value = null
  values.value = null
  load()
}, { immediate: true })
let stop = null
onMounted(() => (stop = follow(load)))
onUnmounted(() => stop && stop())

const run = computed(() => store.run.data)
const steps = computed(() => (Array.isArray(run.value?.steps) ? run.value.steps : []))
const pageSteps = computed(() => (Array.isArray(run.value?.pageSteps) ? run.value.pageSteps : []))
const view = computed(() => viewState({ ...store.run, count: steps.value.length + pageSteps.value.length }))
const workflowName = computed(() => run.value?.workflowName || 'Workflow')
const title = computed(() => run.value?.title || 'Run')
const header = computed(() => run.value?.header || {})
const may = computed(() => run.value?.may || {})
const mayText = computed(() => run.value?.may_text || {})
const waitsFor = computed(() => run.value?.waits_for || null)
const stopLine = computed(() => run.value?.stop_line || '')
const decision = computed(() => run.value?.decision || null)
// The approval card is the thing asked of the person: when there is a decision
// it and the Record sit side by side ABOVE the full-width Steps table;
// otherwise the Record (and any "Waiting on" card) sits below it (#1639).
// The table's State badge is a short word; the long sentence stays in Result.
const stateBadgeText = (s) => (s.state === 'awaiting_approval' ? 'Waiting' : s.state_text)
// Cost: the amount for an AI step, a plain "None" for a script or a person
// step with the server's sentence as the cell's title.
// Cost: the amount for an AI step, an en dash for a script or a person step
// with the server's sentence as the cell's title.
const costCell = (s) => (s.kind === 'ai' ? { text: s.cost_text || '', title: undefined } : { text: '–', title: s.cost_text || undefined })
// Who: for a person step the person who decides today (as the diagram box draws
// it), else the seat in short words without an avatar (#1639).
function whoCell(s) {
  if (s.kind !== 'person') return { person: s.who || '' }
  const step = steps.value.find((x) => x.key === s.key)
  const decider = (step?.approval?.deciders_email || [])[0]
  if (decider) return { person: decider }
  return { seat: seatShort(s.who || step?.approval?.text) || 'A person', title: s.who || step?.approval?.text || undefined }
}
// Result: empty while the step waits or is not reached — the state icon says it.
const resultOf = (s) => (iconOf(s) === 'waiting' || iconOf(s) === 'not_started' ? '' : s.result_summary || s.result_text || '')
const doneCount = computed(() => pageSteps.value.filter((s) => s.state === 'accepted' || s.state === 'skipped').length)

const STATE_VARIANT = {
  accepted: 'success', skipped: 'neutral', awaiting_approval: 'urgent', held: 'info', admitted: 'info',
  dispatched: 'info', checking: 'info', failed: 'danger', refused: 'danger', rejected: 'neutral',
  cancelled: 'neutral', pending: 'neutral',
}

// The meta row: who started it, when, how long, what AI cost — short items, sentences as titles.
const meta = computed(() => {
  const h = header.value
  if (!run.value) return null
  // A run an agent started reads "Started by <its label>", never its owner (ent#1655).
  const agent = startedByAgent(h)
  return {
    who: agent ? '' : h.started_by_email || '',
    whoText: agent || (h.started_by_email ? '' : String(h.started_by_text || '').replace(/^Started /, '').replace(/\.$/, '')),
    at: h.started_at_text || '',
    // "Started" once: beside "Started by <label>" the time stands alone (ent#1655 F2).
    atLabel: /^Started\b/.test(agent || '') ? '' : 'Started',
    took: h.seconds_text || '',
    tookTitle: [h.machine_text, h.person_wait_text].filter(Boolean).join(' '),
    cost: h.cost_text || '',
  }
})
// The run's steps by state: an icon per row of the Steps table.
const STATE_ICON = {
  accepted: 'done', skipped: 'done', awaiting_approval: 'waiting', held: 'working', admitted: 'working', dispatched: 'working',
  checking: 'working', failed: 'stopped', refused: 'stopped', rejected: 'stopped', cancelled: 'stopped', pending: 'not_started',
}
const iconOf = (s) => STATE_ICON[s.state] || 'not_started'
const RECORD_SHOWN = 5
// The server keeps the record oldest first; the card reads newest first, the latest five (#1639).
const newestFirst = computed(() => [...events.value].reverse())
const shownEvents = computed(() => (store.eventsFull ? newestFirst.value : newestFirst.value.slice(0, RECORD_SHOWN)))
// The time column: the clock on one line; a short day too when the lines span days.
const utc = (e) => { const d = new Date(e?.at || ''); return Number.isNaN(d.getTime()) ? null : d }
const spansDays = computed(() => new Set(shownEvents.value.map((e) => String(e.at || '').slice(0, 10))).size > 1)
function timeOf(e) {
  const d = utc(e)
  const said = (String(e.at_text || '').match(/\d{1,2}:\d{2}/) || [])[0]
  if (!d) return said || e.at_text || ''
  const clock = said || `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`
  return spansDays.value ? `${d.toLocaleDateString('en-GB', { weekday: 'short', timeZone: 'UTC' })} ${clock}` : clock
}
// Who did it, unless it was the platform itself.
const actorOf = (e) => (!e.who_email && (!e.who_text || e.who_text === 'Trinity') ? '' : shortName(e.who_email || e.who_text))
const eventsTotal = computed(() => store.events.data?.total ?? events.value.length)

const headerSentence = computed(() => {
  const h = header.value
  if (!run.value) return ''
  const parts = []
  const by = startedByAgent(h) ||
    (h.started_by_email ? `${String(h.started_by_text || '').replace(/\.$/, '')} by ${h.started_by_email}` : h.started_by_text)
  const at = h.started_at_text || ''
  if (by) parts.push(`${String(by).replace(/\.$/, '')}${at ? ` at ${at}` : ''}.`)
  if (h.seconds_text) parts.push(`${run.value.state === 'running' ? 'Running for' : 'Took'} ${h.seconds_text}:`)
  if (h.machine_text) parts.push(h.machine_text)
  if (h.person_wait_text) parts.push(h.person_wait_text)
  if (h.cost_text) parts.push(`AI cost: ${String(h.cost_text).replace(/\.$/, '')}.`)
  return parts.join(' ')
})

// --- the selected step --------------------------------------------------------------------
const selectedRow = computed(() => pageSteps.value.find((s) => s.key === selected.value) || null)
const stepData = computed(() => (store.stepRef?.endsWith(`#${selected.value}`) ? store.step.data : null))
const stepView = computed(() => viewState({ ...store.step, count: stepData.value ? 1 : 0 }))
function select(key) {
  if (!key || key === selected.value) return
  selected.value = key
  values.value = null
  loadStep()
}
async function readValues() {
  reading.value = true
  values.value = await store.loadStep(slug.value, runNo.value, selected.value, true)
  reading.value = false
}
const shownValues = computed(() => {
  const d = stepData.value
  if (!values.value?.ok || !d) return null
  return { given: d.given_values || {}, produced: d.produced_values || {} }
})
const fmt = (v) => (typeof v === 'string' ? v : JSON.stringify(v))

// --- waiting on you -----------------------------------------------------------------------
const waitingKey = computed(() => (waitsFor.value?.keys || [])[0] || null)
const waitingStep = computed(() => steps.value.find((s) => s.key === waitingKey.value) || null)
const canDecide = computed(() => Boolean(may.value.approve || may.value.reject))
const approveConsequence = computed(() => {
  const k = waitingKey.value
  if (!k) return ''
  const next = steps.value.filter((s) => (s.after || []).includes(k))
  if (!next.length) return 'Approving lets the run go on.'
  const names = next.map((s) => s.name).join(', ')
  const once = next.filter((s) => s.irreversible)
  return once.length
    ? `Approving lets ${names} run. ${once.map((s) => s.irreversible_text || 'It cannot be undone.').join(' ')}`
    : `Approving lets ${names} run. It can be undone by a later step only if the workflow has one.`
})

// --- actions ------------------------------------------------------------------------------
const acting = ref('')
const refusal = ref('')
const acknowledged = ref(false)
const confirmingCancel = ref(false)
// Reject ends the run for good: it asks first, in words on screen (trinity#5252 smaller 6).
const confirmingReject = ref(false)
const rejectText = computed(() => mayText.value.reject || 'Rejecting ends the run; it cannot be resumed.')
async function act(verb, opts = {}) {
  acting.value = verb
  refusal.value = ''
  const res = await store.runAct(verb, opts)
  acting.value = ''
  if (!res.ok) refusal.value = res.message
  if (verb === 'cancel') confirmingCancel.value = false
  if (verb === 'reject') confirmingReject.value = false
  if (verb === 'retry') acknowledged.value = false
}
const retryBlocked = computed(() => may.value.retry_needs_acknowledgement && !acknowledged.value)

// --- record -------------------------------------------------------------------------------
const events = computed(() => (Array.isArray(store.events.data?.events) ? store.events.data.events : []))
const eventsView = computed(() => viewState({ ...store.events, count: events.value.length }))
function toggleHistory() {
  store.loadEvents(slug.value, runNo.value, !store.eventsFull)
}
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-4 sm:p-6 max-w-6xl mx-auto">
      <nav class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-2" aria-label="Breadcrumb">
        <router-link to="/enterprise/workflows" class="hover:underline">Workflows</router-link> /
        <router-link :to="`/enterprise/workflows/${encodeURIComponent(slug)}`" class="hover:underline">{{ workflowName }}</router-link> / {{ title }}
      </nav>
      <div class="flex flex-wrap items-center justify-between gap-3 mb-2">
        <div class="flex min-w-0 items-center gap-3">
          <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100" data-testid="workflow-run-title">{{ title }}</h1>
          <BaseBadge v-if="run?.state_text" :variant="runVariant(run)" data-testid="workflow-run-state">{{ run.state_text }}</BaseBadge>
        </div>
        <BaseButton v-if="may.cancel && !confirmingCancel" variant="secondary" data-testid="run-cancel" @click="confirmingCancel = true">Cancel run</BaseButton>
      </div>
      <div class="flex min-h-[1.5rem] flex-wrap items-center gap-x-5 gap-y-1 text-[13px] text-gray-600 dark:text-gray-400 mb-4" :title="headerSentence" data-testid="workflow-run-header">
        <template v-if="meta">
          <WorkflowPerson v-if="meta.who" :name="meta.who" class="text-gray-900 dark:text-gray-100" data-testid="run-meta-who" />
          <span v-else-if="meta.whoText" class="text-gray-900 dark:text-gray-100">{{ meta.whoText }}</span>
          <span v-if="meta.at">{{ meta.atLabel ? `${meta.atLabel} ` : '' }}<span class="text-gray-900 dark:text-gray-100">{{ meta.at }}</span></span>
          <span v-if="meta.took" class="inline-flex items-center gap-1" :title="meta.tookTitle || undefined">
            <ClockIcon class="h-3.5 w-3.5" aria-hidden="true" /><span class="tabular-nums text-gray-900 dark:text-gray-100">{{ meta.took }}</span>
          </span>
          <span v-if="meta.cost">AI cost <span class="tabular-nums text-gray-900 dark:text-gray-100">{{ meta.cost }}</span></span>
          <span class="sr-only" data-testid="workflow-times-utc">Times in UTC</span>
        </template>
      </div>

      <div v-if="confirmingCancel" role="alertdialog" aria-labelledby="run-cancel-q" class="mb-3 rounded-lg border border-status-danger-300 dark:border-status-danger-700 bg-status-danger-50 dark:bg-status-danger-500/10 p-3" data-testid="run-cancel-confirm">
        <p id="run-cancel-q" class="text-sm font-medium text-gray-900 dark:text-gray-100" title="Its unfinished steps will not run, and a cancelled run cannot be resumed or retried.">Cancel {{ title }}?</p>
        <div class="flex flex-wrap gap-2 mt-3">
          <BaseButton variant="danger" :loading="acting === 'cancel'" data-testid="run-cancel-yes" @click="act('cancel')">Cancel the run</BaseButton>
          <BaseButton variant="secondary" @click="confirmingCancel = false">Keep it running</BaseButton>
        </div>
      </div>
      <p v-if="refusal" role="alert" class="mb-3 text-sm text-status-danger-700 dark:text-status-danger-400" data-testid="run-refusal">{{ refusal }}</p>

      <WorkflowPageState
        :state="view.state"
        :stale="view.stale"
        subject="this run"
        :error="store.run.error || ''"
        :retrying="store.run.loading"
        empty-title="This run has no steps"
        empty-message="The workflow it started from had no steps at the time. Go back to the workflow to start a new run."
        @retry="load()"
      >
        <div v-if="stopLine" class="mb-4 flex flex-wrap items-center gap-3 rounded-lg border border-status-danger-300 dark:border-status-danger-700 px-4 py-3" data-testid="run-stop-line">
          <p class="min-w-0 flex-1 text-sm font-medium text-status-danger-700 dark:text-status-danger-400">{{ stopLine }}</p>
          <span class="sr-only" data-testid="run-retry-text">{{ mayText.retry }}</span>
          <template v-if="may.retry">
            <label v-if="may.retry_needs_acknowledgement" class="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200" :title="mayText.retry">
              <input v-model="acknowledged" type="checkbox" class="rounded" data-testid="run-retry-ack" />
              Running it again is safe
            </label>
            <BaseButton :disabled="retryBlocked" :loading="acting === 'retry'" :title="mayText.retry" data-testid="run-retry" @click="act('retry', { acknowledged })">Retry</BaseButton>
          </template>
        </div>

        <BaseCard class="mb-4">
          <div class="flex flex-wrap items-center justify-between gap-2 mb-2">
            <h2 class="text-base font-[650] text-gray-900 dark:text-gray-100" data-testid="run-done-count">{{ doneCount }} of {{ pageSteps.length }} steps done</h2>
            <WorkflowLegend />
          </div>
          <WorkflowFlowDiagram :steps="steps" :states="run?.states || {}" :selected-key="selected" selectable label="Where this run is" @select="select" />
        </BaseCard>

        <div class="grid gap-4 lg:grid-cols-3 items-start">
          <div class="space-y-4 min-w-0 lg:col-span-2 lg:order-1 order-2" data-testid="run-main">
            <BaseCard>
              <h2 class="text-base font-[650] text-gray-900 dark:text-gray-100 mb-2">Steps</h2>
              <div class="overflow-x-auto" data-testid="run-steps-scroll">
                <table class="w-full min-w-[40rem] table-fixed text-sm" data-testid="run-steps">
                  <colgroup>
                    <col style="width: 2rem" /><col style="width: 27%" /><col style="width: 17%" /><col style="width: 11%" /><col /><col style="width: 10%" /><col style="width: 2rem" />
                  </colgroup>
                  <thead>
                    <tr class="text-left text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400">
                      <th class="h-9 font-medium"><span class="sr-only">State</span></th>
                      <th class="h-9 pr-3 font-medium">Step</th>
                      <th class="h-9 pr-3 font-medium">Who</th>
                      <th class="h-9 pr-3 font-medium text-right">Time</th>
                      <th class="h-9 pr-3 font-medium" data-testid="run-steps-result-head">Result</th>
                      <th class="h-9 pr-1 font-medium text-right">Cost</th>
                      <th class="h-9"><span class="sr-only">Detail</span></th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="s in pageSteps"
                      :key="s.key"
                      :aria-selected="s.key === selected ? 'true' : 'false'"
                      tabindex="0"
                      :class="['h-11 border-t border-gray-200 dark:border-gray-750 cursor-pointer', s.key === selected ? 'bg-gray-100 dark:bg-gray-750' : 'hover:bg-gray-50 dark:hover:bg-gray-800/60', iconOf(s) === 'not_started' ? 'opacity-50' : '']"
                      data-testid="run-step-row"
                      @click="select(s.key)"
                      @keydown.enter="select(s.key)"
                    >
                      <td :title="s.state_text" data-testid="run-step-state" :data-state="iconOf(s)">
                        <CheckIcon v-if="iconOf(s) === 'done'" class="h-4 w-4 text-status-success-600 dark:text-status-success-400" aria-hidden="true" />
                        <ClockIcon v-else-if="iconOf(s) === 'waiting'" class="h-4 w-4 text-status-urgent-600 dark:text-status-urgent-400" aria-hidden="true" />
                        <XMarkIcon v-else-if="iconOf(s) === 'stopped'" class="h-4 w-4 text-status-danger-600 dark:text-status-danger-400" aria-hidden="true" />
                        <span v-else-if="iconOf(s) === 'working'" class="block h-2.5 w-2.5 ml-0.5 rounded-full bg-status-info-500" aria-hidden="true" />
                        <span v-else class="block h-2.5 w-2.5 ml-0.5 rounded-full border border-gray-400 dark:border-gray-500" aria-hidden="true" />
                        <span class="sr-only">{{ stateBadgeText(s) }}</span>
                      </td>
                      <td class="pr-3">
                        <span class="flex min-w-0 items-center gap-2">
                          <WorkflowKindIcon :kind="s.kind" :label="s.kind_label" size="sm" />
                          <span class="truncate font-[650] text-gray-900 dark:text-gray-100" :title="s.name">{{ s.name }}</span>
                        </span>
                      </td>
                      <td class="pr-3 text-gray-800 dark:text-gray-200" data-testid="run-step-who">
                        <WorkflowPerson v-if="whoCell(s).person !== undefined" :name="whoCell(s).person" class="max-w-full" />
                        <span v-else class="block truncate" :title="whoCell(s).title">{{ whoCell(s).seat }}</span>
                      </td>
                      <td class="pr-3 text-right tabular-nums" :class="iconOf(s) === 'waiting' ? 'text-status-urgent-700 dark:text-status-urgent-400' : 'text-gray-700 dark:text-gray-300'">{{ s.seconds_text || '' }}</td>
                      <td class="pr-3 truncate text-gray-700 dark:text-gray-300" :title="resultOf(s) ? s.result_text || s.result_summary || undefined : undefined" data-testid="run-step-result">{{ resultOf(s) }}</td>
                      <td class="pr-1 text-right tabular-nums text-gray-700 dark:text-gray-300 truncate" :title="costCell(s).title" data-testid="run-step-cost">{{ costCell(s).text }}</td>
                      <td class="text-right">
                        <button type="button" class="inline-flex text-gray-400 hover:text-gray-700 dark:text-gray-500 dark:hover:text-gray-200" :aria-label="`Open ${s.name}`" data-testid="run-step-open" @click.stop="select(s.key)">
                          <ChevronRightIcon class="h-4 w-4" aria-hidden="true" />
                        </button>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </BaseCard>

            <BaseCard v-if="selectedRow" data-testid="run-step-panel">
              <div class="flex flex-wrap items-center gap-2 mb-3">
                <WorkflowKindIcon :kind="selectedRow.kind" :label="selectedRow.kind_label" />
                <h2 class="text-base font-[650] text-gray-900 dark:text-gray-100">{{ selectedRow.name }}</h2>
                <BaseBadge size="sm" dot :variant="STATE_VARIANT[selectedRow.state] || 'neutral'">{{ selectedRow.state_text }}</BaseBadge>
                <router-link v-if="selectedRow.execution?.link" :to="selectedRow.execution.link" class="ml-auto whitespace-nowrap text-[12.5px] text-action-primary-600 dark:text-action-primary-300 hover:underline" data-testid="run-step-work">See the work</router-link>
              </div>
              <div v-if="stepView.state === 'loading'" class="min-h-[6rem] text-sm text-gray-600 dark:text-gray-400" aria-busy="true">Loading this step…</div>
              <p v-else-if="stepView.state === 'failed'" role="alert" class="text-sm text-status-danger-700 dark:text-status-danger-400">{{ store.step.error }}</p>
              <template v-else-if="stepData">
                <div class="grid gap-3 sm:grid-cols-3">
                  <div class="rounded-lg border border-gray-200 dark:border-gray-700 p-3">
                    <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">Given</p>
                    <p class="text-sm text-gray-800 dark:text-gray-200" data-testid="step-given">{{ stepData.given_text }}</p>
                    <dl v-if="shownValues" class="mt-2 text-[12.5px] text-gray-700 dark:text-gray-300">
                      <div v-for="(v, k) in shownValues.given" :key="k"><dt class="inline font-medium">{{ k }}:</dt> <dd class="inline break-words">{{ fmt(v) }}</dd></div>
                    </dl>
                  </div>
                  <div class="rounded-lg border border-gray-200 dark:border-gray-700 p-3">
                    <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">Produced</p>
                    <p class="text-sm text-gray-800 dark:text-gray-200" data-testid="step-produced">{{ stepData.produced_text }}</p>
                    <dl v-if="shownValues" class="mt-2 text-[12.5px] text-gray-700 dark:text-gray-300">
                      <div v-for="(v, k) in shownValues.produced" :key="k"><dt class="inline font-medium">{{ k }}:</dt> <dd class="inline break-words">{{ fmt(v) }}</dd></div>
                    </dl>
                  </div>
                  <div class="rounded-lg border border-gray-200 dark:border-gray-700 p-3">
                    <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">Tries</p>
                    <p class="text-sm text-gray-800 dark:text-gray-200">{{ stepData.tries_text }}</p>
                    <ol class="mt-1 text-[12.5px] text-gray-700 dark:text-gray-300 space-y-1">
                      <li v-for="t in stepData.tries || []" :key="t.attempt + t.kind" data-testid="step-try">
                        <template v-if="t.text">{{ t.kind_text }} {{ t.text }}</template>
                        <template v-else>{{ t.kind_text }} {{ t.outcome_text }}<template v-if="t.seconds_text"> in {{ t.seconds_text }}</template>.<template v-if="t.why_text"> {{ t.why_text }}</template></template>
                      </li>
                    </ol>
                  </div>
                </div>
                <div class="mt-3 flex flex-wrap items-center gap-3">
                  <BaseButton v-if="!values?.ok" variant="secondary" size="sm" :loading="reading" :title="stepData.values_text" data-testid="step-read" @click="readValues">Read it</BaseButton>
                  <span class="sr-only" data-testid="step-values-text">{{ stepData.values_text }}</span>
                </div>
                <p v-if="values && !values.ok" role="alert" class="mt-2 text-sm text-status-danger-700 dark:text-status-danger-400" data-testid="step-values-refused">{{ values.message }}</p>
              </template>
            </BaseCard>
          </div>

          <div class="space-y-4 min-w-0 lg:order-2 order-1" data-testid="run-aside">
            <BaseCard v-if="decision && !stopLine" class="border" :class="decision.may_decide ? 'border-status-urgent-500 dark:border-status-urgent-400' : ''" :data-testid="decision.may_decide ? 'run-waiting-on-you' : 'run-decision-other'">
              <div class="flex items-center gap-2.5 mb-2">
                <WorkflowKindIcon kind="person" />
                <h2 class="min-w-0 truncate text-base font-[650] text-gray-900 dark:text-gray-100" :title="decision.title">{{ decision.title }}</h2>
              </div>
              <!-- trinity#5252 must-fix 8: the server's sentence, made from THIS run's version, is the
                   line shown. The page's step list is the workflow's current version, so names drawn
                   from it could be another version's next step, without its "cannot be undone". -->
              <p v-if="decision.text" class="text-sm text-gray-700 dark:text-gray-300" data-testid="run-decision-text">{{ decision.text }}</p>
              <!-- abilityai/trinity-enterprise#1549: the steps approving lets run, from THIS run's version
                   (decision.next_steps), each marked when it cannot be undone. -->
              <ul v-if="(decision.next_steps || []).length" class="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[12.5px]" aria-label="Approving lets these steps run" data-testid="run-decision-next-steps">
                <li v-for="s in decision.next_steps" :key="s.key" class="inline-flex min-w-0 items-center gap-1.5" data-testid="run-decision-next-step">
                  <span class="truncate text-gray-900 dark:text-gray-100" data-testid="run-decision-next-step-name">{{ s.name }}</span>
                  <span v-if="s.irreversible" class="inline-flex flex-none items-center gap-1 text-status-danger-700 dark:text-status-danger-400" data-testid="run-decision-cannot-undo"><LockClosedIcon class="h-3.5 w-3.5" aria-hidden="true" />Cannot be undone</span>
                </li>
              </ul>
              <div v-if="(may.approve || may.reject) && !confirmingReject" class="grid grid-cols-2 gap-2 mt-3">
                <BaseButton v-if="may.approve" :loading="acting === 'approve'" data-testid="run-approve" @click="act('approve', { stepKey: waitingKey })">Approve</BaseButton>
                <BaseButton v-if="may.reject" variant="secondary" :class="may.approve ? '' : 'col-span-2'" data-testid="run-reject" @click="confirmingReject = true">Reject</BaseButton>
              </div>
              <div v-if="confirmingReject" role="alertdialog" aria-labelledby="run-reject-q" class="mt-3 rounded-lg border border-status-danger-300 dark:border-status-danger-700 bg-status-danger-50 dark:bg-status-danger-500/10 p-3" data-testid="run-reject-confirm">
                <p id="run-reject-q" class="text-sm text-gray-900 dark:text-gray-100">{{ rejectText }}</p>
                <div class="mt-2 flex flex-wrap gap-2">
                  <BaseButton variant="danger" size="sm" :loading="acting === 'reject'" data-testid="run-reject-yes" @click="act('reject', { stepKey: waitingKey })">Reject and end the run</BaseButton>
                  <BaseButton variant="secondary" size="sm" data-testid="run-reject-keep" @click="confirmingReject = false">Keep it waiting</BaseButton>
                </div>
              </div>
              <!-- trinity-enterprise#1749: the starter is told why they cannot approve, in a line they see. -->
              <p v-if="decision.starter_text" class="mt-3 text-sm text-gray-700 dark:text-gray-300" data-testid="run-decision-starter">{{ decision.starter_text }}</p>
              <p v-if="!decision.may_decide && (decision.waits_for_text || decision.why_not_text)" class="mt-3 truncate text-[12.5px] text-gray-600 dark:text-gray-400" :title="[decision.waits_for_text, decision.why_not_text].filter(Boolean).join(' ')" data-testid="run-decision-waits-for">{{ decision.waits_for_text || decision.why_not_text }}</p>
              <span v-if="decision.why_not_text" class="sr-only" data-testid="run-approve-text">{{ decision.why_not_text }}</span>
            </BaseCard>
            <BaseCard v-else-if="waitsFor && waitsFor.kind === 'person' && canDecide && !stopLine" class="border border-status-urgent-500 dark:border-status-urgent-400" data-testid="run-waiting-on-you">
              <div class="flex items-center gap-2.5 mb-2">
                <WorkflowKindIcon kind="person" />
                <h2 class="min-w-0 truncate text-base font-[650] text-gray-900 dark:text-gray-100">Approve {{ waitingStep?.name || 'this step' }}?</h2>
              </div>
              <p class="text-sm text-gray-700 dark:text-gray-300" :title="[waitsFor.text, mayText.reject].filter(Boolean).join(' ')" data-testid="run-approve-consequence">{{ approveConsequence }}</p>
              <div v-if="!confirmingReject" class="grid grid-cols-2 gap-2 mt-3">
                <BaseButton v-if="may.approve" :loading="acting === 'approve'" data-testid="run-approve" @click="act('approve', { stepKey: waitingKey })">Approve</BaseButton>
                <BaseButton v-if="may.reject" variant="secondary" data-testid="run-reject" @click="confirmingReject = true">Reject</BaseButton>
              </div>
              <div v-if="confirmingReject" role="alertdialog" aria-labelledby="run-reject-q" class="mt-3 rounded-lg border border-status-danger-300 dark:border-status-danger-700 bg-status-danger-50 dark:bg-status-danger-500/10 p-3" data-testid="run-reject-confirm">
                <p id="run-reject-q" class="text-sm text-gray-900 dark:text-gray-100">{{ rejectText }}</p>
                <div class="mt-2 flex flex-wrap gap-2">
                  <BaseButton variant="danger" size="sm" :loading="acting === 'reject'" data-testid="run-reject-yes" @click="act('reject', { stepKey: waitingKey })">Reject and end the run</BaseButton>
                  <BaseButton variant="secondary" size="sm" data-testid="run-reject-keep" @click="confirmingReject = false">Keep it waiting</BaseButton>
                </div>
              </div>
              <p v-if="!may.approve" class="mt-2 truncate text-[12.5px] text-gray-600 dark:text-gray-400" :title="mayText.approve" data-testid="run-approve-text">{{ mayText.approve }}</p>
            </BaseCard>
            <BaseCard v-else-if="waitsFor" data-testid="run-waits-for">
              <p class="text-sm text-gray-800 dark:text-gray-200">{{ waitsFor.text }}</p>
              <p v-if="(waitsFor.people_email || []).length" class="mt-2 flex flex-wrap gap-2 text-[12.5px] text-gray-700 dark:text-gray-300">
                <WorkflowPerson v-for="e in waitsFor.people_email" :key="e" :name="e" />
              </p>
              <p v-if="waitsFor.kind === 'person' && !stopLine" class="mt-2 truncate text-[12.5px] text-gray-600 dark:text-gray-400" :title="mayText.approve" data-testid="run-approve-text">{{ mayText.approve }}</p>
            </BaseCard>

            <BaseCard data-testid="run-record">
              <div class="flex items-baseline justify-between gap-2 mb-2">
                <h2 class="text-base font-[650] text-gray-900 dark:text-gray-100">Activity</h2>
                <button
                  v-if="store.events.data && (store.eventsFull || store.events.data.more_text || events.length > 5)"
                  type="button"
                  class="text-[12.5px] text-action-primary-600 dark:text-action-primary-300 hover:underline"
                  :aria-expanded="store.eventsFull ? 'true' : 'false'"
                  :title="store.events.data.more_text || undefined"
                  data-testid="run-record-full"
                  @click="toggleHistory"
                >{{ store.eventsFull ? 'Latest' : `All ${eventsTotal}` }}</button>
              </div>
              <p v-if="eventsView.state === 'loading'" class="text-sm text-gray-600 dark:text-gray-400 min-h-[4rem]">Loading…</p>
              <p v-else-if="eventsView.state === 'failed'" role="alert" class="text-sm text-status-danger-700 dark:text-status-danger-400">{{ store.events.error }}</p>
              <p v-else-if="eventsView.state === 'empty'" class="text-sm text-gray-500 dark:text-gray-400">–</p>
              <ol v-else class="max-h-[28rem] overflow-y-auto" data-testid="run-record-list">
                <li v-for="e in shownEvents" :key="e.id" class="flex h-7 items-center gap-3 text-[13px] text-gray-800 dark:text-gray-200" :title="[e.text, actorOf(e) && e.who_text].filter(Boolean).join(' ')">
                  <span class="flex-none whitespace-nowrap tabular-nums text-gray-500 dark:text-gray-400" :class="spansDays ? 'w-[4.5rem]' : 'w-11'" :title="e.at_text || undefined" data-testid="run-record-time">{{ timeOf(e) }}</span>
                  <span class="min-w-0 truncate"><span data-testid="run-record-text">{{ e.text }}</span><template v-if="actorOf(e)"> <span class="text-gray-500 dark:text-gray-400" data-testid="run-record-who">{{ actorOf(e) }}</span></template></span>
                </li>
              </ol>
            </BaseCard>
          </div>
        </div>
      </WorkflowPageState>
    </div>
  </div>
</template>
