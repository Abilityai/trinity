<script setup>
/**
 * The Setup tab of one workflow (trinity-enterprise#1551; redesign pass of
 * chain-ent1549, mockup v2 "6-setup"), read-only.
 *
 * Limits as a four-number strip (how a run starts, open runs, runs waiting on
 * a person, starts per period — the server's sentences as titles); the
 * current version drawn with each agent's skill under the step name; the
 * versions as a timeline whose changes fold behind "N steps changed"; the
 * permissions as one line, "All N steps are allowed", that opens the list (a
 * step that is not allowed shows open). Every word is the server's; no key or
 * code is rendered.
 */
import { computed, ref } from 'vue'
import { CheckIcon, ChevronRightIcon, ExclamationTriangleIcon } from '@heroicons/vue/20/solid'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import WorkflowPerson from '@/components/workflows/WorkflowPerson.vue'
import WorkflowLegend from '@/components/workflows/WorkflowLegend.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import WorkflowPageState from './WorkflowPageState.vue'
import { STARTERS_TITLE } from './workflowStarters'

const props = defineProps({ slug: { type: String, required: true } })
// trinity-enterprise#1655: a workflow is changed in the app, through the form.
const editTo = computed(() => `/enterprise/workflows/${encodeURIComponent(props.slug)}/edit`)
const store = useWorkflowsStore()

const d = computed(() => store.setup.data || {})
const steps = computed(() => (Array.isArray(d.value.steps) ? d.value.steps : []))
const versions = computed(() => (Array.isArray(d.value.versions) ? d.value.versions : []))
const mayDo = computed(() => (Array.isArray(d.value.may_do) ? d.value.may_do : []))
const view = computed(() => viewState({ ...store.setup, count: steps.value.length + versions.value.length }))

// A step's author instructions and fixed values, where the Setup read returns them.
const valueText = (spec) => {
  if (spec && typeof spec === 'object') {
    if ('value' in spec) return String(spec.value)
    if (spec.from) return `${spec.from.step_name || spec.from.step} · ${String(spec.from.field || '').replace(/_/g, ' ')}`
    if (spec.text != null) return String(spec.text)
    return ''
  }
  return String(spec ?? '')
}
// The Setup read returns `fixed_values` ({name: value}); `values` / `with` are older shapes.
const valuesOf = (st) => {
  const v = st.fixed_values ?? st.values ?? st.with
  if (Array.isArray(v)) return v.map((x) => ({ name: String(x.label || x.name || '').replace(/_/g, ' '), text: valueText(x.text ?? x.value ?? x) }))
  if (v && typeof v === 'object') return Object.entries(v).map(([n, spec]) => ({ name: n.replace(/_/g, ' '), text: valueText(spec) }))
  return []
}
const authored = computed(() =>
  steps.value.map((st) => ({ name: st.name, instructions: st.instructions || '', values: valuesOf(st) })).filter((st) => st.instructions || st.values.length)
)

// The schedule in the server's own plain words (ent#1655): it never carries the cron.
const scheduleWords = computed(() => d.value.schedule_text || '')
const startsValue = computed(() => {
  if (!d.value.schedule) return 'By hand'
  // An archived workflow's schedule is stopped, whatever its switch says (ent#1655 F2).
  if (d.value.archived) return 'Stopped while archived'
  return d.value.schedule_on === false || d.value.schedule?.enabled === false ? 'On a schedule, switched off' : 'On a schedule'
})
// Who can start a run: the server's sentence; the named agents by their labels.
const starterLabels = computed(() => (Array.isArray(d.value.starters) ? d.value.starters.map((s) => s.label || s.agent) : []))
const PERIOD = { hour: 'an hour', day: 'a day' }
const limits = computed(() => {
  const l = d.value.limits || {}
  const st = l.starts || {}
  const title = d.value.limits_text || ''
  return [
    { key: 'starts', value: startsValue.value, label: 'How a run starts', title: scheduleWords.value },
    { key: 'open', value: l.open_runs ?? '–', label: 'Open runs at most', title },
    { key: 'waiting', value: l.waiting_approvals ?? '–', label: 'Waiting on a person at most', title },
    { key: 'per', value: st.count ?? '–', label: `Starts ${PERIOD[st.per] || (st.per ? `a ${st.per}` : 'a period')} at most`, title },
  ]
})

// Versions: the changes fold behind "N steps changed".
const opened = ref({})
const toggle = (no) => (opened.value = { ...opened.value, [no]: !opened.value[no] })
const accepted = (v) => (v.accepted_by_email || []).length > 0

// Permissions: one line while every step is allowed; the steps that are not show open.
const notAllowed = computed(() => mayDo.value.filter((m) => m.state !== 'approved'))
const allAllowed = computed(() => mayDo.value.length > 0 && notAllowed.value.length === 0)
const showAll = ref(false)
const listed = computed(() => (showAll.value ? mayDo.value : notAllowed.value))
</script>

<template>
  <WorkflowPageState
    :state="view.state"
    :stale="view.stale"
    subject="the setup"
    :error="store.setup.error || ''"
    :retrying="store.setup.loading"
    empty-title="Nothing is set up yet"
    empty-message="This workflow has no version yet. Ask the agent that owns it to declare its steps."
    @retry="store.loadSetup(props.slug)"
  >
    <div class="space-y-4" data-testid="workflow-setup">
      <BaseCard class="!p-0 overflow-hidden" data-testid="workflow-setup-limits">
        <div class="grid grid-cols-2 sm:grid-cols-4 divide-x divide-gray-200 dark:divide-gray-750">
          <div v-for="l in limits" :key="l.key" class="min-w-0 px-5 py-4" :title="l.title || undefined" :data-testid="`workflow-setup-limit-${l.key}`">
            <p class="truncate text-2xl font-bold tabular-nums text-gray-900 dark:text-gray-100">{{ l.value }}</p>
            <p class="truncate text-[12.5px] text-gray-600 dark:text-gray-400">{{ l.label }}</p>
          </div>
        </div>
        <span class="sr-only" data-testid="workflow-setup-starts">{{ scheduleWords }}</span>
      </BaseCard>

      <BaseCard v-if="d.starters_text" data-testid="workflow-setup-starters">
        <h3 class="mb-1 text-base font-[650] text-gray-900 dark:text-gray-100">{{ STARTERS_TITLE }}</h3>
        <p class="text-sm text-gray-800 dark:text-gray-200">{{ d.starters_text }}</p>
        <ul v-if="starterLabels.length" class="mt-2 flex flex-wrap gap-2" :aria-label="STARTERS_TITLE">
          <li v-for="(l, i) in starterLabels" :key="i"><WorkflowPerson :name="l" class="text-[12.5px] text-gray-800 dark:text-gray-200" /></li>
        </ul>
      </BaseCard>

      <BaseCard>
        <div class="flex flex-wrap items-center justify-between gap-2 mb-2">
          <h3 class="text-base font-[650] text-gray-900 dark:text-gray-100">
            {{ d.describes_version_no ? `Version ${d.describes_version_no}: who runs what` : 'Who runs what' }}
          </h3>
          <div class="flex items-center gap-3">
            <WorkflowLegend />
            <router-link :to="editTo" custom v-slot="{ navigate }">
              <BaseButton variant="secondary" size="sm" data-testid="workflow-setup-edit" @click="navigate">Edit</BaseButton>
            </router-link>
          </div>
        </div>
        <div data-testid="workflow-setup-steps"><WorkflowFlowDiagram :steps="steps" sub="skill" label="Who runs what" /></div>
        <dl v-if="authored.length" class="mt-4 space-y-3 border-t border-gray-200 pt-4 text-sm dark:border-gray-750" data-testid="workflow-setup-authored">
          <div v-for="(st, i) in authored" :key="i" data-testid="workflow-setup-authored-step">
            <dt class="font-[650] text-gray-900 dark:text-gray-100">{{ st.name }}</dt>
            <dd v-if="st.instructions" class="mt-0.5 whitespace-pre-line text-gray-700 dark:text-gray-300" data-testid="workflow-setup-instructions">{{ st.instructions }}</dd>
            <dd v-for="(v, j) in st.values" :key="j" class="mt-0.5 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="workflow-setup-value">
              <span class="text-gray-800 dark:text-gray-200">{{ v.name }}</span>: {{ v.text }}
            </dd>
          </div>
        </dl>
      </BaseCard>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4 items-start">
        <BaseCard>
          <h3 class="text-base font-[650] text-gray-900 dark:text-gray-100 mb-3">Versions</h3>
          <ol class="space-y-4" data-testid="workflow-setup-versions">
            <li v-for="v in versions" :key="v.version_no" class="relative pl-6 text-sm" data-testid="workflow-setup-version">
              <span
                class="absolute left-0 top-1.5 h-2.5 w-2.5 rounded-full"
                :class="v.current ? 'bg-status-success-500' : 'border border-gray-400 dark:border-gray-500'"
                aria-hidden="true"
              />
              <div class="flex items-center gap-2">
                <span class="font-[650] text-gray-900 dark:text-gray-100">Version {{ v.version_no }}</span>
                <BaseBadge v-if="v.current" variant="success" size="sm">Current</BaseBadge>
                <BaseBadge v-else-if="v.state_text && !/^replaced\b/i.test(v.state_text)" variant="neutral" size="sm">{{ v.state_text }}</BaseBadge>
                <span class="ml-auto flex-none text-[12.5px] text-gray-500 dark:text-gray-400">{{ v.saved_at_text || '' }}</span>
              </div>
              <div class="mt-1 flex min-w-0 items-center gap-2 text-[12.5px] text-gray-600 dark:text-gray-400"
                   :title="accepted(v) ? `Accepted by ${v.accepted_by_email.join(', ')}${v.accepted_at_text ? `, ${v.accepted_at_text}` : ''}` : undefined">
                <WorkflowPerson :name="v.saved_by_email || 'an agent'" class="text-gray-900 dark:text-gray-100" />
                <span class="truncate">{{ accepted(v) ? 'saved and accepted' : 'saved' }}</span>
              </div>
              <template v-if="v.changes && v.changes.length">
                <button
                  type="button"
                  class="mt-1 inline-flex items-center gap-0.5 text-[12.5px] text-action-primary-700 dark:text-action-primary-300 hover:underline"
                  :aria-expanded="opened[v.version_no] ? 'true' : 'false'"
                  :title="v.change_text || undefined"
                  data-testid="workflow-setup-changes-toggle"
                  @click="toggle(v.version_no)"
                >{{ v.changes.length }} step{{ v.changes.length === 1 ? '' : 's' }} changed<ChevronRightIcon class="h-4 w-4 transition-transform" :class="opened[v.version_no] ? 'rotate-90' : ''" aria-hidden="true" /></button>
                <ul v-if="opened[v.version_no]" class="mt-1 list-disc pl-5 text-[12.5px] text-gray-800 dark:text-gray-200 space-y-0.5" data-testid="workflow-setup-changes">
                  <li v-for="(c, i) in v.changes" :key="i">{{ c }}</li>
                </ul>
              </template>
              <p v-else-if="v.change_text" class="mt-1 truncate text-[12.5px] text-gray-600 dark:text-gray-400" :title="v.change_text">{{ v.change_text }}</p>
            </li>
          </ol>
        </BaseCard>

        <BaseCard>
          <h3 class="text-base font-[650] text-gray-900 dark:text-gray-100 mb-3">Permissions</h3>
          <p v-if="!mayDo.length" class="text-sm text-gray-500 dark:text-gray-400" data-testid="workflow-setup-may-do-none">Nothing is allowed yet</p>
          <template v-else>
            <p class="flex items-center gap-2 text-sm font-[550] text-gray-900 dark:text-gray-100" data-testid="workflow-setup-may-do-line">
              <span
                class="inline-flex h-5 w-5 items-center justify-center rounded-full"
                :class="allAllowed ? 'bg-status-success-100 text-status-success-700 dark:bg-status-success-500/16 dark:text-status-success-300' : 'bg-status-warning-100 text-status-warning-700 dark:bg-status-warning-500/16 dark:text-status-warning-300'"
                aria-hidden="true"
              ><CheckIcon v-if="allAllowed" class="h-3.5 w-3.5" /><ExclamationTriangleIcon v-else class="h-3.5 w-3.5" /></span>
              <template v-if="allAllowed">All {{ mayDo.length }} steps are allowed</template>
              <template v-else>{{ notAllowed.length }} of {{ mayDo.length }} steps not allowed yet</template>
            </p>
            <ul v-if="listed.length" class="mt-3 space-y-2 text-sm" data-testid="workflow-setup-may-do">
              <li v-for="(m, i) in listed" :key="i" class="flex min-w-0 items-center gap-2">
                <span class="min-w-0 flex-1 truncate text-gray-800 dark:text-gray-200" :title="m.text">{{ m.text }}</span>
                <BaseBadge size="sm" :variant="m.state === 'approved' ? 'success' : 'neutral'">{{ m.state_text }}</BaseBadge>
              </li>
            </ul>
            <button
              v-if="notAllowed.length < mayDo.length"
              type="button"
              class="mt-3 inline-flex items-center gap-0.5 text-[12.5px] text-action-primary-700 dark:text-action-primary-300 hover:underline"
              :aria-expanded="showAll ? 'true' : 'false'"
              data-testid="workflow-setup-may-do-toggle"
              @click="showAll = !showAll"
            >{{ showAll ? 'Hide' : 'Show each step' }}<ChevronRightIcon class="h-4 w-4 transition-transform" :class="showAll ? 'rotate-90' : ''" aria-hidden="true" /></button>
          </template>
        </BaseCard>
      </div>
    </div>
  </WorkflowPageState>
</template>
