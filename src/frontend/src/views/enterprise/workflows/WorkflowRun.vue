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
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import { useWorkflowsStore, follow } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { KIND_VARIANT, runVariant } from './workflowWords'
import WorkflowPageState from './WorkflowPageState.vue'

const route = useRoute()
const store = useWorkflowsStore()

const slug = computed(() => String(route.params.slug || ''))
const runNo = computed(() => String(route.params.runNo || ''))
const selected = ref(null)
const values = ref(null) // { ok, message } after "Read it"
const reading = ref(false)

function loadStep() {
  if (selected.value) store.loadStep(slug.value, runNo.value, selected.value)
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
const layoutParts = computed(() => (decision.value && !stopLine.value ? ['aside', 'steps'] : ['steps', 'aside']))
// The table's State badge is a short word; the long sentence stays in Result.
const stateBadgeText = (s) => (s.state === 'awaiting_approval' ? 'Waiting' : s.state_text)
// Cost: the amount for an AI step, a plain "None" for a script or a person
// step with the server's sentence as the cell's title.
const costCell = (s) => (s.kind === 'ai' ? { text: s.cost_text || '', title: undefined } : { text: 'None', title: s.cost_text || undefined })
const doneCount = computed(() => pageSteps.value.filter((s) => s.state === 'accepted' || s.state === 'skipped').length)

const STATE_VARIANT = {
  accepted: 'success', skipped: 'neutral', awaiting_approval: 'urgent', held: 'info', admitted: 'info',
  dispatched: 'info', checking: 'info', failed: 'danger', refused: 'danger', rejected: 'neutral',
  cancelled: 'neutral', pending: 'neutral',
}

const headerSentence = computed(() => {
  const h = header.value
  if (!run.value) return ''
  const parts = []
  const by = h.started_by_email ? `${String(h.started_by_text || '').replace(/\.$/, '')} by ${h.started_by_email}` : h.started_by_text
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
async function act(verb, opts = {}) {
  acting.value = verb
  refusal.value = ''
  const res = await store.runAct(verb, opts)
  acting.value = ''
  if (!res.ok) refusal.value = res.message
  if (verb === 'cancel') confirmingCancel.value = false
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
        <router-link to="/enterprise" class="hover:underline">Enterprise</router-link> /
        <router-link to="/enterprise/workflows" class="hover:underline">Workflows</router-link> /
        <router-link :to="`/enterprise/workflows/${encodeURIComponent(slug)}`" class="hover:underline">{{ workflowName }}</router-link> / {{ title }}
      </nav>
      <div class="flex flex-wrap items-start justify-between gap-3 mb-1">
        <div class="flex flex-wrap items-center gap-2 min-w-0">
          <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100" data-testid="workflow-run-title">{{ title }}</h1>
          <BaseBadge v-if="run?.state_text" :variant="runVariant(run)" dot data-testid="workflow-run-state">{{ run.state_text }}</BaseBadge>
        </div>
        <BaseButton v-if="may.cancel && !confirmingCancel" variant="secondary" data-testid="run-cancel" @click="confirmingCancel = true">Cancel run</BaseButton>
      </div>
      <p class="text-sm text-gray-600 dark:text-gray-300 min-h-[1.25rem]" data-testid="workflow-run-header">{{ headerSentence }}</p>
      <p class="text-[11.5px] text-gray-500 dark:text-gray-400 mb-3" data-testid="workflow-times-utc">Times in UTC</p>

      <div v-if="confirmingCancel" role="alertdialog" aria-labelledby="run-cancel-q" class="mb-3 rounded-lg border border-status-danger-300 dark:border-status-danger-700 bg-status-danger-50 dark:bg-status-danger-500/10 p-3" data-testid="run-cancel-confirm">
        <p id="run-cancel-q" class="text-sm font-medium text-gray-900 dark:text-gray-100">Cancel {{ title }}?</p>
        <p class="text-sm text-gray-700 dark:text-gray-300 mt-1">Its unfinished steps will not run, and a cancelled run cannot be resumed or retried.</p>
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
        <div v-if="stopLine" class="mb-4 rounded-lg border border-status-danger-300 dark:border-status-danger-700 p-3" data-testid="run-stop-line">
          <p class="text-sm font-medium text-status-danger-700 dark:text-status-danger-400">{{ stopLine }}</p>
          <p class="text-sm text-gray-700 dark:text-gray-300 mt-1" data-testid="run-retry-text">{{ mayText.retry }}</p>
          <div v-if="may.retry" class="flex flex-wrap items-center gap-3 mt-3">
            <label v-if="may.retry_needs_acknowledgement" class="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200">
              <input v-model="acknowledged" type="checkbox" class="rounded" data-testid="run-retry-ack" />
              I checked: running this step again is safe.
            </label>
            <BaseButton :disabled="retryBlocked" :loading="acting === 'retry'" data-testid="run-retry" @click="act('retry', { acknowledged })">Retry</BaseButton>
          </div>
        </div>

        <BaseCard class="mb-4">
          <div class="flex flex-wrap items-baseline gap-x-3 mb-3">
            <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100">Where this run is</h2>
            <span v-if="pageSteps.length" class="text-[12.5px] text-gray-600 dark:text-gray-400">Updates as steps finish. {{ doneCount }} of {{ pageSteps.length }} steps done.</span>
          </div>
          <WorkflowFlowDiagram :steps="steps" :states="run?.states || {}" :selected-key="selected" selectable label="Where this run is" @select="select" />
        </BaseCard>

        <template v-for="part in layoutParts" :key="part">
          <div v-if="part === 'aside'" class="grid gap-4 mb-4 lg:grid-cols-2 items-start" data-testid="run-aside">
            <BaseCard v-if="decision && !stopLine && decision.may_decide" class="border border-status-urgent-300 dark:border-status-urgent-700" data-testid="run-waiting-on-you">
              <p class="text-[11px] uppercase tracking-wide text-status-urgent-700 dark:text-status-urgent-400 mb-1">Waiting on you</p>
              <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-2">{{ decision.title }}</h2>
              <p class="text-sm text-gray-700 dark:text-gray-300" data-testid="run-decision-text">{{ decision.text }}</p>
              <div class="flex flex-wrap gap-2 mt-3">
                <BaseButton v-if="may.approve" :loading="acting === 'approve'" data-testid="run-approve" @click="act('approve', { stepKey: waitingKey })">Approve</BaseButton>
                <BaseButton v-if="may.reject" variant="secondary" :loading="acting === 'reject'" data-testid="run-reject" @click="act('reject', { stepKey: waitingKey })">Reject</BaseButton>
              </div>
            </BaseCard>
            <BaseCard v-else-if="decision && !stopLine" data-testid="run-decision-other">
              <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">Waiting on a person</p>
              <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-2">{{ decision.title }}</h2>
              <p class="text-sm text-gray-700 dark:text-gray-300" data-testid="run-decision-text">{{ decision.text }}</p>
              <p v-if="decision.waits_for_text" class="text-sm text-gray-800 dark:text-gray-200 mt-2" data-testid="run-decision-waits-for">{{ decision.waits_for_text }}</p>
              <p v-if="decision.why_not_text" class="text-[12.5px] text-gray-600 dark:text-gray-400 mt-1" data-testid="run-approve-text">{{ decision.why_not_text }}</p>
              <div v-if="may.reject" class="flex flex-wrap gap-2 mt-3">
                <BaseButton variant="secondary" :loading="acting === 'reject'" data-testid="run-reject" @click="act('reject', { stepKey: waitingKey })">Reject</BaseButton>
              </div>
            </BaseCard>
            <BaseCard v-else-if="waitsFor && waitsFor.kind === 'person' && canDecide && !stopLine" class="border border-status-urgent-300 dark:border-status-urgent-700" data-testid="run-waiting-on-you">
              <p class="text-[11px] uppercase tracking-wide text-status-urgent-700 dark:text-status-urgent-400 mb-1">Waiting on you</p>
              <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-2">Approve {{ waitingStep?.name || 'this step' }}?</h2>
              <p class="text-sm text-gray-700 dark:text-gray-300">{{ waitsFor.text }}</p>
              <p class="text-sm text-gray-700 dark:text-gray-300 mt-2" data-testid="run-approve-consequence">{{ approveConsequence }}</p>
              <p class="text-sm text-gray-700 dark:text-gray-300 mt-1">{{ mayText.reject }}</p>
              <div class="flex flex-wrap gap-2 mt-3">
                <BaseButton v-if="may.reject" variant="secondary" :loading="acting === 'reject'" data-testid="run-reject" @click="act('reject', { stepKey: waitingKey })">Reject</BaseButton>
                <BaseButton v-if="may.approve" :loading="acting === 'approve'" data-testid="run-approve" @click="act('approve', { stepKey: waitingKey })">Approve</BaseButton>
              </div>
              <p v-if="!may.approve" class="text-[12.5px] text-gray-600 dark:text-gray-400 mt-2" data-testid="run-approve-text">{{ mayText.approve }}</p>
            </BaseCard>
            <BaseCard v-else-if="waitsFor" data-testid="run-waits-for">
              <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">Waiting on</p>
              <p class="text-sm text-gray-800 dark:text-gray-200">{{ waitsFor.text }}</p>
              <p v-if="(waitsFor.people_email || []).length" class="text-[12.5px] text-gray-600 dark:text-gray-400 mt-1">{{ waitsFor.people_email.join(', ') }}</p>
              <p v-if="waitsFor.kind === 'person' && !stopLine" class="text-[12.5px] text-gray-600 dark:text-gray-400 mt-2" data-testid="run-approve-text">{{ mayText.approve }}</p>
            </BaseCard>

            <BaseCard data-testid="run-record">
              <div class="flex items-baseline justify-between gap-2 mb-2">
                <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100">Record</h2>
                <button
                  v-if="store.events.data && (store.eventsFull || store.events.data.more_text)"
                  type="button"
                  class="text-sm text-action-primary-600 dark:text-action-primary-300 hover:underline"
                  :aria-expanded="store.eventsFull ? 'true' : 'false'"
                  data-testid="run-record-full"
                  @click="toggleHistory"
                >{{ store.eventsFull ? 'Latest only' : 'Full history' }}</button>
              </div>
              <p v-if="store.events.data?.more_text" class="text-[12.5px] text-gray-600 dark:text-gray-400 mb-2">{{ store.events.data.more_text }}</p>
              <p v-if="eventsView.state === 'loading'" class="text-sm text-gray-600 dark:text-gray-400 min-h-[4rem]">Loading the record…</p>
              <p v-else-if="eventsView.state === 'failed'" role="alert" class="text-sm text-status-danger-700 dark:text-status-danger-400">{{ store.events.error }}</p>
              <p v-else-if="eventsView.state === 'empty'" class="text-sm text-gray-600 dark:text-gray-400">Nothing has happened in this run yet.</p>
              <ol v-else class="space-y-1.5 max-h-[28rem] overflow-y-auto" data-testid="run-record-list">
                <li v-for="e in events" :key="e.id" class="text-[13px] text-gray-800 dark:text-gray-200 flex gap-2">
                  <span class="tabular-nums text-gray-500 dark:text-gray-400 shrink-0">{{ e.at_text || '' }}</span>
                  <span>{{ e.text }} <span class="text-gray-600 dark:text-gray-400">{{ e.who_text }}</span></span>
                </li>
              </ol>
            </BaseCard>
          </div>
          <div v-else class="space-y-4 mb-4 min-w-0" data-testid="run-main">
            <BaseCard>
              <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-3">Steps</h2>
              <div class="overflow-x-auto -mr-3 pr-3" data-testid="run-steps-scroll">
                <table class="w-full min-w-[48rem] table-fixed text-sm" data-testid="run-steps">
                  <thead>
                    <tr class="text-left text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400">
                      <th class="py-2 pr-3 font-medium" style="width: 16%">Step</th>
                      <th class="py-2 pr-3 font-medium" style="width: 15%">Who</th>
                      <th class="py-2 pr-3 font-medium" style="width: 7%">Kind</th>
                      <th class="py-2 pr-3 font-medium" style="width: 16%">State</th>
                      <th class="py-2 pr-3 font-medium text-right" style="width: 5%">Tries</th>
                      <th class="py-2 pr-3 font-medium text-right" style="width: 7%">Time</th>
                      <th class="py-2 pr-3 font-medium" style="width: 20%" data-testid="run-steps-result-head">Result</th>
                      <th class="py-2 pr-3 font-medium text-right" style="width: 7%">Cost</th>
                      <th class="py-2 font-medium" style="width: 7%">Detail</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="s in pageSteps"
                      :key="s.key"
                      :aria-selected="s.key === selected ? 'true' : 'false'"
                      tabindex="0"
                      :class="['border-t border-gray-200 dark:border-gray-700 cursor-pointer', s.key === selected ? 'bg-gray-100 dark:bg-gray-800' : 'hover:bg-gray-50 dark:hover:bg-gray-800/60']"
                      data-testid="run-step-row"
                      @click="select(s.key)"
                      @keydown.enter="select(s.key)"
                    >
                      <td class="py-2 pr-3 font-medium text-gray-900 dark:text-gray-100 break-words">{{ s.name }}</td>
                      <td class="py-2 pr-3 text-gray-700 dark:text-gray-300 whitespace-nowrap truncate" :title="s.who">{{ s.who }}</td>
                      <td class="py-2 pr-3"><BaseBadge size="sm" :variant="KIND_VARIANT[s.kind] || 'neutral'">{{ s.kind_label }}</BaseBadge></td>
                      <td class="py-2 pr-3 overflow-hidden" :title="s.state_text" data-testid="run-step-state"><BaseBadge size="sm" dot class="max-w-full overflow-hidden" :variant="STATE_VARIANT[s.state] || 'neutral'"><span class="truncate">{{ stateBadgeText(s) }}</span></BaseBadge></td>
                      <td class="py-2 pr-3 text-right tabular-nums text-gray-700 dark:text-gray-300" :title="s.tries_text">{{ s.tries || '' }}</td>
                      <td class="py-2 pr-3 text-right tabular-nums text-gray-700 dark:text-gray-300">{{ s.seconds_text || '' }}</td>
                      <td class="py-2 pr-3 text-gray-700 dark:text-gray-300 break-words">{{ s.result_summary || s.result_text }}</td>
                      <td class="py-2 pr-3 text-right tabular-nums text-gray-700 dark:text-gray-300 whitespace-nowrap truncate" :title="costCell(s).title" data-testid="run-step-cost">{{ costCell(s).text }}</td>
                      <td class="py-2 whitespace-nowrap overflow-visible" data-testid="run-step-detail">
                        <router-link v-if="s.execution?.link" :to="s.execution.link" class="whitespace-nowrap text-[12.5px] text-action-primary-600 dark:text-action-primary-300 hover:underline" data-testid="run-step-work" @click.stop>See the work</router-link>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p class="text-[12.5px] text-gray-600 dark:text-gray-400 mt-3">Select a step to read what it was given and what it produced.</p>
            </BaseCard>

            <BaseCard v-if="selectedRow" data-testid="run-step-panel">
              <div class="flex flex-wrap items-center gap-2 mb-3">
                <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100">{{ selectedRow.name }}</h2>
                <BaseBadge size="sm" :variant="KIND_VARIANT[selectedRow.kind] || 'neutral'">{{ selectedRow.kind_label }}</BaseBadge>
                <BaseBadge size="sm" dot :variant="STATE_VARIANT[selectedRow.state] || 'neutral'">{{ selectedRow.state_text }}</BaseBadge>
              </div>
              <div v-if="stepView.state === 'loading'" class="min-h-[6rem] text-sm text-gray-600 dark:text-gray-400" aria-busy="true">Loading this step…</div>
              <p v-else-if="stepView.state === 'failed'" role="alert" class="text-sm text-status-danger-700 dark:text-status-danger-400">{{ store.step.error }}</p>
              <template v-else-if="stepData">
                <div class="grid gap-3 sm:grid-cols-3">
                  <div class="rounded-lg border border-gray-200 dark:border-gray-700 p-3">
                    <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">What it was given</p>
                    <p class="text-sm text-gray-800 dark:text-gray-200" data-testid="step-given">{{ stepData.given_text }}</p>
                    <dl v-if="shownValues" class="mt-2 text-[12.5px] text-gray-700 dark:text-gray-300">
                      <div v-for="(v, k) in shownValues.given" :key="k"><dt class="inline font-medium">{{ k }}:</dt> <dd class="inline break-words">{{ fmt(v) }}</dd></div>
                    </dl>
                  </div>
                  <div class="rounded-lg border border-gray-200 dark:border-gray-700 p-3">
                    <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-1">What it produced</p>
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
                  <BaseButton v-if="!values?.ok" variant="secondary" size="sm" :loading="reading" data-testid="step-read" @click="readValues">Read it</BaseButton>
                  <p class="text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="step-values-text">{{ stepData.values_text }}</p>
                </div>
                <p v-if="values && !values.ok" role="alert" class="mt-2 text-sm text-status-danger-700 dark:text-status-danger-400" data-testid="step-values-refused">{{ values.message }}</p>
              </template>
            </BaseCard>
          </div>
        </template>
      </WorkflowPageState>
    </div>
  </div>
</template>
