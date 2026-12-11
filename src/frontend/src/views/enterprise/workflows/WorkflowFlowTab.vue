<script setup>
/**
 * The Flow tab of one workflow (trinity-enterprise#1551): the five tiles, the
 * diagram with a count pill where open runs are, the selected step in words,
 * and the recent runs linking to the run page. Renders the overview body as
 * the server wrote it; step keys only drive selection and are never shown.
 */
import { computed, ref, watch } from 'vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import { KIND_VARIANT, RUN_VARIANT, when } from './workflowWords'

const props = defineProps({
  wf: { type: Object, required: true },
  slug: { type: String, required: true },
})
const emit = defineEmits(['board'])

const steps = computed(() => (Array.isArray(props.wf.steps) ? props.wf.steps : []))
const tiles = computed(() => (Array.isArray(props.wf.tiles) ? props.wf.tiles : []))
const runs = computed(() => (Array.isArray(props.wf.recent_runs) ? props.wf.recent_runs : []))

const pills = computed(() => {
  const out = {}
  for (const s of steps.value) {
    if (!s.open_runs) continue
    const person = s.kind === 'person'
    out[s.key] = { text: `${s.open_runs} ${person ? 'waiting' : 'running'}`, tone: person ? 'urgent' : 'info' }
  }
  return out
})

const selectedKey = ref(null)
watch(
  steps,
  (list) => {
    if (list.some((s) => s.key === selectedKey.value)) return
    const busy = list.find((s) => s.open_runs)
    selectedKey.value = (busy || list[0] || {}).key ?? null
  },
  { immediate: true }
)
const selected = computed(() => steps.value.find((s) => s.key === selectedKey.value) || null)
const releases = computed(() => {
  const s = selected.value
  if (!s) return []
  return steps.value.filter((x) => (x.after || []).includes(s.key))
})

const runLink = (r) => `/enterprise/workflows/${encodeURIComponent(props.slug)}/runs/${encodeURIComponent(r.run_no)}`
const startedBy = (r) => r.started_by_text || r.started_by_email || 'An agent'
const atStep = (r) => r.at_step?.name || r.ended_at_step?.name || ''
const TONE_INK = {
  urgent: 'text-status-urgent-700 dark:text-status-urgent-400',
}
</script>

<template>
  <div>
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-3 mb-4" data-testid="workflow-tiles">
      <BaseCard v-for="t in tiles" :key="t.key">
        <p class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">{{ t.label }}</p>
        <p class="text-2xl font-bold text-gray-900 dark:text-gray-100">{{ t.text }}</p>
        <p
          class="text-[12.5px]"
          :class="t.key === 'waiting_on_person' && t.value ? TONE_INK.urgent : 'text-gray-600 dark:text-gray-300'"
        >{{ t.detail }}</p>
      </BaseCard>
    </div>

    <BaseCard class="mb-4">
      <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100">The flow</h2>
      <p class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-3">
        {{ wf.summary_text }} Counts show where open runs are right now.
      </p>
      <WorkflowFlowDiagram
        :steps="steps"
        :pills="pills"
        selectable
        :selected-key="selectedKey"
        label="The flow"
        @select="selectedKey = $event"
      />
    </BaseCard>

    <div class="grid grid-cols-1 lg:grid-cols-5 gap-4">
      <BaseCard class="lg:col-span-2" data-testid="workflow-selected-step">
        <template v-if="selected">
          <p class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">Selected step</p>
          <h3 class="mt-1 text-lg font-[650] text-gray-900 dark:text-gray-100 flex items-center gap-2">
            {{ selected.name }}
            <BaseBadge size="sm" :variant="KIND_VARIANT[selected.kind] || 'neutral'">{{ selected.kind_label }}</BaseBadge>
          </h3>
          <p class="mt-2 text-sm text-gray-700 dark:text-gray-300">{{ selected.kind_text }}</p>
          <dl class="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-3 text-sm">
            <div v-if="selected.approval">
              <dt class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">Who decides</dt>
              <dd class="text-gray-900 dark:text-gray-100">{{ selected.approval.text }}</dd>
            </div>
            <div v-else-if="selected.agent">
              <dt class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">Who runs it</dt>
              <dd class="text-gray-900 dark:text-gray-100">{{ selected.agent }}</dd>
            </div>
            <div>
              <dt class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">Runs after</dt>
              <dd class="text-gray-900 dark:text-gray-100">{{ (selected.after_names || []).join(' and ') || 'The start' }}</dd>
            </div>
            <div v-if="releases.length">
              <dt class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">What it releases</dt>
              <dd class="text-gray-900 dark:text-gray-100">
                {{ releases.map((r) => r.name + (r.irreversible ? ', which cannot be undone' : '')).join('; ') }}
              </dd>
            </div>
            <div v-if="selected.approval?.rule_text">
              <dt class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">Rule</dt>
              <dd class="text-gray-900 dark:text-gray-100">{{ selected.approval.rule_text }}</dd>
            </div>
            <div v-if="selected.irreversible_text">
              <dt class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">Note</dt>
              <dd class="text-status-danger-700 dark:text-status-danger-400">{{ selected.irreversible_text }}</dd>
            </div>
          </dl>
          <p v-if="selected.approval?.unresolved_text" class="mt-2 text-[12.5px] text-status-warning-700 dark:text-status-warning-400">
            {{ selected.approval.unresolved_text }}
          </p>
          <div class="mt-3 pt-3 border-t border-gray-200 dark:border-gray-750 flex items-center justify-between gap-2">
            <p class="text-sm" :class="selected.open_runs ? TONE_INK.urgent : 'text-gray-600 dark:text-gray-300'">
              {{ selected.open_runs ? `${selected.open_runs} run${selected.open_runs === 1 ? ' is' : 's are'} here now` : 'No run is here now' }}
            </p>
            <button
              v-if="selected.open_runs"
              type="button"
              class="text-sm text-action-primary-700 dark:text-action-primary-300 hover:underline"
              @click="emit('board')"
            >See them on the board</button>
          </div>
        </template>
        <p v-else class="text-sm text-gray-600 dark:text-gray-300">Pick a step in the flow to read about it.</p>
      </BaseCard>

      <BaseCard class="lg:col-span-3" data-testid="workflow-recent-runs">
        <div class="flex items-baseline justify-between gap-2 mb-2">
          <h3 class="text-lg font-[650] text-gray-900 dark:text-gray-100">Recent runs</h3>
          <button type="button" class="text-sm text-action-primary-700 dark:text-action-primary-300 hover:underline" @click="emit('board')">
            See all on the board
          </button>
        </div>
        <p v-if="!runs.length" class="text-sm text-gray-600 dark:text-gray-300">No run yet. Start one, or wait for its schedule.</p>
        <div v-else class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">
                <th class="py-2 pr-3">Run</th>
                <th class="py-2 pr-3">Started by</th>
                <th class="py-2 pr-3">State</th>
                <th class="py-2 pr-3">At step</th>
                <th class="py-2 pr-3">Started</th>
                <th class="py-2 text-right">Time</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in runs" :key="r.run_no" class="border-t border-gray-200 dark:border-gray-750">
                <td class="py-2 pr-3 font-[550]">
                  <router-link :to="runLink(r)" class="text-action-primary-700 dark:text-action-primary-300 hover:underline">{{ r.label }}</router-link>
                </td>
                <td class="py-2 pr-3">{{ startedBy(r) }}</td>
                <td class="py-2 pr-3"><BaseBadge :variant="RUN_VARIANT[r.state] || 'neutral'">{{ r.state_text }}</BaseBadge></td>
                <td class="py-2 pr-3">{{ atStep(r) }}</td>
                <td class="py-2 pr-3">{{ when(r.started_at) }}</td>
                <td class="py-2 text-right tabular-nums">{{ r.seconds_text || '' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </BaseCard>
    </div>
  </div>
</template>
