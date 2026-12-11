<script setup>
/**
 * Enterprise › Workflows › one workflow › Measures (trinity-enterprise#1554).
 *
 * Period (7 / 30 / 90 days) and version pickers; five tiles (Typical time,
 * Slowest 1 in 10, Right first time, Runs, AI cost); typical time in each
 * step as one horizontal bar per step, machine time and person wait in the
 * two chart colours with a legend; the longest-wait sentence; typical time by
 * day as bars with a thin labelled mark on the day a version began; the
 * step-by-step table. Too few runs: the server's sentence and no percentile.
 * Cost "not recorded" where null; token counts are not kept. Plain divs, no
 * chart dependency; colours are the status-info / status-urgent tokens.
 */
import { computed, ref, watch } from 'vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseSegmented from '@/components/base/BaseSegmented.vue'
import BaseSelect from '@/components/base/BaseSelect.vue'
import SkeletonLoader from '@/components/SkeletonLoader.vue'
import LoadFailed from '@/components/LoadFailed.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { KIND_VARIANT } from './workflowWords'

const props = defineProps({
  slug: { type: String, required: true },
  wf: { type: Object, default: null },
})
const store = useWorkflowsStore()

const PERIODS = [
  { value: '7', label: '7 days' },
  { value: '30', label: '30 days' },
  { value: '90', label: '90 days' },
]
const days = ref('30')
const version = ref('')
function load() {
  if (props.slug) store.loadMeasures(props.slug, Number(days.value), version.value)
}
watch([() => props.slug, days, version], load, { immediate: true })
defineExpose({ load })

const versions = computed(() => {
  const n = Number(props.wf?.version_no || 0)
  return Array.from({ length: n }, (_, i) => n - i)
})

const m = computed(() => store.measures.data)
const steps = computed(() => (Array.isArray(m.value?.steps) ? m.value.steps : []))
const perDay = computed(() => (Array.isArray(m.value?.per_day) ? m.value.per_day : []))
const view = computed(() => viewState({ ...store.measures, count: m.value?.counts?.started || 0 }))
const lead = computed(() => m.value?.lead_time || {})
const enough = computed(() => Boolean(lead.value.enough))
const rft = computed(() => m.value?.right_first_time || {})
const counts = computed(() => m.value?.counts || {})

const money = (x) => `$${Number(x).toFixed(2)}`
const aiCost = computed(() => {
  const known = steps.value.filter((s) => s.cost !== null && s.cost !== undefined)
  return known.length ? known.reduce((a, s) => a + Number(s.cost), 0) : null
})
const anyAi = computed(() => steps.value.some((s) => s.kind === 'ai'))
const aiCostValue = computed(() => {
  // The server's words for the tile win: "No AI steps" or the money text.
  if (m.value?.ai_cost?.text) return m.value.ai_cost.text
  if (!anyAi.value) return 'No AI steps'
  return aiCost.value === null ? 'Not recorded' : money(aiCost.value)
})
const tiles = computed(() => [
  { label: 'Typical time', value: enough.value ? lead.value.median_text : 'Too few runs', detail: enough.value ? 'From the start of a run to its end' : lead.value.text, testid: 'tile-typical' },
  { label: 'Slowest 1 in 10', value: enough.value ? lead.value.p90_text : '—', detail: enough.value ? 'Take longer than this' : 'Not shown until enough runs complete.', testid: 'tile-p90' },
  { label: 'Right first time', value: rft.value.share === null || rft.value.share === undefined ? '—' : `${Math.round(rft.value.share * 100)}%`, detail: rft.value.text, testid: 'tile-rft' },
  { label: 'Runs', value: String(counts.value.started ?? 0), detail: counts.value.text, testid: 'tile-runs' },
  { label: 'AI cost', value: aiCostValue.value, detail: 'Token counts are not kept; scripts and people cost nothing here.', testid: 'tile-cost' },
])

// One bar per step: machine time (steps that run) and person wait (approvals).
const maxStep = computed(() => Math.max(1, ...steps.value.map((s) => s.typical_seconds || 0)))
const pct = (x, max) => `${Math.max(x ? 0.6 : 0, Math.min(100, (100 * (x || 0)) / max))}%`

// Typical time by day: one evenly spaced column per day the server returns,
// its short day label under it (the server's `label`), the value written over
// the tallest bar and the latest one, a baseline tick on a day with no
// finished run, and a version mark kept inside the plot.
const hasRun = (d) => Boolean(d.runs) && d.typical_seconds != null
const maxDay = computed(() => Math.max(1, ...perDay.value.map((d) => (hasRun(d) ? d.typical_seconds : 0))))
const labelled = computed(() => {
  const days = perDay.value
  const out = new Set()
  let top = -1
  days.forEach((d, i) => {
    if (hasRun(d) && (top < 0 || d.typical_seconds > days[top].typical_seconds)) top = i
  })
  if (top >= 0) out.add(top)
  for (let i = days.length - 1; i >= 0; i--) {
    if (hasRun(days[i])) { out.add(i); break }
  }
  return out
})
const barHeight = (d) => `${Math.max(2, Math.min(100, (100 * d.typical_seconds) / maxDay.value))}%`
// Day labels under the plot: past eight days, every other day (counted back
// from the last, so the last is always labelled); past 32 days the stride
// widens so at most 16 labels share the row and none overlap (#1639).
function dayLabelShown(i) {
  const n = perDay.value.length
  if (n <= 8) return true
  const stride = Math.max(2, Math.ceil(n / 16))
  return (n - 1 - i) % stride === 0
}

// A mark in the right half of the plot writes its label to the left of the line.
const markOnLeft = (i) => i >= perDay.value.length / 2
</script>

<template>
  <div>
    <div class="flex flex-wrap items-center justify-between gap-3 mb-4">
      <p class="text-sm text-gray-600 dark:text-gray-300">How long the work takes, how often it goes right the first time, and where it waits.</p>
      <div class="flex flex-wrap items-center gap-2">
        <BaseSegmented v-model="days" :options="PERIODS" aria-label="Period" data-testid="measures-period" />
        <BaseSelect v-model="version" aria-label="Version" class="w-40" data-testid="measures-version">
          <option value="">Every version</option>
          <option v-for="v in versions" :key="v" :value="String(v)">Version {{ v }}</option>
        </BaseSelect>
      </div>
    </div>

    <div class="min-h-[20rem]" :aria-busy="view.state === 'loading'">
      <div v-if="view.state === 'loading'" data-testid="measures-loading">
        <span class="sr-only">Loading measures…</span>
        <SkeletonLoader :count="4" height="4rem" gap="0.75rem" />
      </div>
      <LoadFailed
        v-else-if="view.state === 'failed'"
        title="Couldn't load the measures"
        :message="store.measures.error || 'The request failed.'"
        :retrying="store.measures.loading"
        @retry="load()"
      />
      <div v-else-if="view.state === 'empty'" class="text-center px-4 py-12" data-testid="measures-empty">
        <p class="font-medium text-gray-900 dark:text-gray-100">No runs in this period</p>
        <p class="text-sm mt-1 text-gray-600 dark:text-gray-400">Start a run, or choose a longer period.</p>
      </div>
      <template v-else>
        <p v-if="view.stale" class="mb-3 text-[12.5px] text-status-warning-700 dark:text-status-warning-400" role="status">
          Couldn't refresh the measures — showing the last data that loaded.
        </p>
        <p class="text-[12.5px] text-gray-600 dark:text-gray-400 mb-2" data-testid="measures-period-text">{{ m.period_text }}</p>
        <p v-if="!enough" class="mb-3 text-sm text-gray-800 dark:text-gray-200" data-testid="measures-too-few">{{ lead.text }}</p>

        <div class="grid gap-3 grid-cols-2 lg:grid-cols-5 mb-4">
          <BaseCard v-for="t in tiles" :key="t.label" :data-testid="t.testid">
            <p class="text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400">{{ t.label }}</p>
            <p class="text-2xl font-bold text-gray-900 dark:text-gray-100 mt-1 tabular-nums">{{ t.value }}</p>
            <p class="text-[12.5px] text-gray-600 dark:text-gray-400 mt-1">{{ t.detail }}</p>
          </BaseCard>
        </div>

        <div class="grid gap-4 lg:grid-cols-5 mb-4">
          <BaseCard class="lg:col-span-3 min-w-0" data-testid="measures-steps-chart">
            <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100">Typical time in each step</h2>
            <div class="flex flex-wrap gap-x-4 gap-y-1 text-[12.5px] text-gray-600 dark:text-gray-400 mt-1 mb-3">
              <span class="flex items-center gap-1.5"><span class="inline-block w-2.5 h-2.5 rounded-sm bg-status-info-500" aria-hidden="true" />Machine time: an agent or a script working</span>
              <span class="flex items-center gap-1.5"><span class="inline-block w-2.5 h-2.5 rounded-sm bg-status-urgent-500" aria-hidden="true" />Person time: waiting for a decision</span>
            </div>
            <ul class="space-y-2">
              <li v-for="s in steps" :key="s.key" class="grid grid-cols-[minmax(6rem,9rem)_1fr_auto] items-center gap-3 text-sm" data-testid="measures-step-bar">
                <span class="text-gray-800 dark:text-gray-200 truncate" :title="s.name">{{ s.name }}</span>
                <span class="h-3 rounded-sm bg-gray-100 dark:bg-gray-800 overflow-hidden" role="img" :aria-label="`${s.name}: ${s.typical_text}`">
                  <span
                    class="block h-full rounded-sm"
                    :class="s.kind === 'person' ? 'bg-status-urgent-500' : 'bg-status-info-500'"
                    :data-kind="s.kind === 'person' ? 'person' : 'machine'"
                    :style="{ width: pct(s.typical_seconds, maxStep) }"
                  />
                </span>
                <span class="tabular-nums text-gray-700 dark:text-gray-300 text-right">{{ s.typical_text }}</span>
              </li>
            </ul>
            <p class="mt-4 rounded-lg border border-gray-200 dark:border-gray-700 p-3 text-sm text-gray-800 dark:text-gray-200" data-testid="measures-longest-wait">{{ m.longest_wait?.text }}</p>
          </BaseCard>

          <BaseCard class="lg:col-span-2 min-w-0" data-testid="measures-day-chart">
            <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100">Typical time by day</h2>
            <p class="text-[12.5px] text-gray-600 dark:text-gray-400 mb-3">Runs that completed, start to finish</p>
            <div
              class="relative grid gap-1 h-44 pt-5 border-b border-gray-300 dark:border-gray-600"
              :style="{ gridTemplateColumns: `repeat(${perDay.length || 1}, minmax(0, 1fr))` }"
              role="img"
              :aria-label="`Typical time by day, ${perDay.length} days`"
              data-testid="measures-day-plot"
            >
              <div v-for="(d, i) in perDay" :key="d.date" class="relative h-full flex items-end justify-center" :title="d.text" data-testid="measures-day">
                <template v-if="d.version_no">
                  <span class="absolute inset-y-0 left-1/2 w-px bg-gray-500 dark:bg-gray-400" data-testid="measures-version-mark" aria-hidden="true" />
                  <span
                    class="absolute top-0 text-[10.5px] leading-none text-gray-600 dark:text-gray-400 whitespace-nowrap"
                    :class="markOnLeft(i) ? 'right-1/2 mr-1' : 'left-1/2 ml-1'"
                    data-testid="measures-version-label"
                  >Version {{ d.version_no }}</span>
                </template>
                <span v-if="hasRun(d)" class="relative block w-3/5 max-w-[1.75rem] rounded-t-sm bg-status-info-500" :style="{ height: barHeight(d) }" data-testid="measures-day-bar">
                  <span
                    v-if="labelled.has(i)"
                    class="absolute bottom-full left-1/2 -translate-x-1/2 mb-0.5 text-[10.5px] leading-none tabular-nums text-gray-700 dark:text-gray-300 whitespace-nowrap"
                    data-testid="measures-day-value"
                  >{{ d.typical_text || '' }}</span>
                </span>
                <span v-else class="block w-2 h-0.5 rounded-sm bg-gray-400 dark:bg-gray-500" data-testid="measures-day-none" />
                <span class="sr-only">{{ d.label }} {{ d.text }}</span>
              </div>
            </div>
            <div
              class="grid gap-1 mt-1 text-[10.5px] text-gray-600 dark:text-gray-400"
              :style="{ gridTemplateColumns: `repeat(${perDay.length || 1}, minmax(0, 1fr))` }"
              aria-hidden="true"
            >
              <span v-for="(d, i) in perDay" :key="d.date" class="text-center whitespace-nowrap" data-testid="measures-day-label">{{ dayLabelShown(i) ? d.label || '' : '' }}</span>
            </div>
          </BaseCard>
        </div>

        <BaseCard data-testid="measures-table">
          <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-1">Step by step</h2>
          <p class="text-[12.5px] text-gray-600 dark:text-gray-400 mb-3">{{ counts.text }}</p>
          <div class="overflow-x-auto">
            <table class="w-full text-sm">
              <thead>
                <tr class="text-left text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400">
                  <th class="py-2 pr-3 font-medium">Step</th>
                  <th class="py-2 pr-3 font-medium">Kind</th>
                  <th class="py-2 pr-3 font-medium text-right">Times run</th>
                  <th class="py-2 pr-3 font-medium text-right">Typical time</th>
                  <th class="py-2 pr-3 font-medium text-right">Retries</th>
                  <th class="py-2 font-medium text-right">Cost</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="s in steps" :key="s.key" class="border-t border-gray-200 dark:border-gray-700" data-testid="measures-row">
                  <td class="py-2 pr-3 font-medium text-gray-900 dark:text-gray-100">{{ s.name }}</td>
                  <td class="py-2 pr-3"><BaseBadge size="sm" :variant="KIND_VARIANT[s.kind] || 'neutral'">{{ s.kind_label }}</BaseBadge></td>
                  <td class="py-2 pr-3 text-right tabular-nums text-gray-700 dark:text-gray-300">{{ s.times_run }}</td>
                  <td class="py-2 pr-3 text-right tabular-nums text-gray-700 dark:text-gray-300">{{ s.typical_text }}</td>
                  <td class="py-2 pr-3 text-right tabular-nums text-gray-700 dark:text-gray-300">{{ s.kind === 'person' ? '' : s.retries }}</td>
                  <td class="py-2 text-right text-gray-700 dark:text-gray-300">{{ s.kind === 'ai' && (s.cost === null || s.cost === undefined) ? 'Not recorded' : s.cost_text }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="text-[12.5px] text-gray-600 dark:text-gray-400 mt-3" data-testid="measures-tokens">Token counts are not kept; cost is what each AI step's runs recorded.</p>
        </BaseCard>
      </template>
    </div>
  </div>
</template>
