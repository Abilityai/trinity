<script setup>
/**
 * The Flow tab of one workflow (trinity-enterprise#1551; redesign pass of
 * chain-ent1549, mockup v2 "2-flow").
 *
 * One strip of five numbers (each tile's sentence is its `title`); the
 * diagram, a count bubble on a step where runs are; a compact inspector of the
 * selected step (decides / after / unlocks, plus one short line when the
 * viewer started a run waiting there and so may not approve it); recent runs
 * as one-line rows. Step keys only drive selection and are never shown.
 */
import { computed, ref, watch } from 'vue'
import { LockClosedIcon } from '@heroicons/vue/20/solid'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import WorkflowKindIcon from '@/components/workflows/WorkflowKindIcon.vue'
import WorkflowPerson from '@/components/workflows/WorkflowPerson.vue'
import WorkflowLegend from '@/components/workflows/WorkflowLegend.vue'
import { useAuthStore } from '@/stores/auth'
import { runDot, runStateShort } from './workflowWords'
import { startedByAgent } from './workflowStarters'

const props = defineProps({
  wf: { type: Object, required: true },
  slug: { type: String, required: true },
})
const emit = defineEmits(['board'])
const auth = useAuthStore()

const steps = computed(() => (Array.isArray(props.wf.steps) ? props.wf.steps : []))
const tiles = computed(() => (Array.isArray(props.wf.tiles) ? props.wf.tiles : []))
const runs = computed(() => (Array.isArray(props.wf.recent_runs) ? props.wf.recent_runs : []))

// The strip: a short label under each number; the tile's sentence is the title.
const SHORT_LABEL = { typical_time: 'Typical time' }
// "Oldest has waited 13h." → "13h": the age chip beside the waiting count.
const oldestWait = (t) => (String(t.detail || '').match(/waited (.+?)\.?$/) || [])[1] || ''
const strip = computed(() =>
  tiles.value.map((t) => {
    const isOpen = t.key === 'open_runs' && t.limit
    return {
      key: t.key,
      label: SHORT_LABEL[t.key] || t.label,
      value: isOpen ? `${t.value ?? 0} / ${t.limit}` : t.text,
      title: t.detail || '',
      bar: isOpen ? Math.min(100, (100 * (t.value || 0)) / t.limit) : null,
      chip: t.key === 'waiting_on_person' && t.value ? oldestWait(t) : '',
    }
  })
)

const pills = computed(() => {
  const out = {}
  for (const s of steps.value) {
    if (!s.open_runs) continue
    const person = s.kind === 'person'
    out[s.key] = {
      text: String(s.open_runs),
      tone: person ? 'urgent' : 'info',
      title: `${s.open_runs} ${person ? 'waiting' : 'running'}`,
    }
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
const deciders = computed(() => {
  const s = selected.value
  if (!s) return []
  if (s.approval) return s.approval.deciders_email || []
  return s.agent ? [s.agent] : []
})
// The viewer started a run that waits at this approval: they may not approve it.
const startedHere = computed(() => {
  const s = selected.value
  const me = String(auth.user?.email || '').toLowerCase()
  if (!s?.approval || !me) return null
  return runs.value.find((r) => r.at_step?.key === s.key && String(r.started_by_email || '').toLowerCase() === me) || null
})

const runLink = (r) => `/enterprise/workflows/${encodeURIComponent(props.slug)}/runs/${encodeURIComponent(r.run_no)}`
const startedBy = (r) => r.started_by_text || r.started_by_email || 'An agent'
const atStep = (r) => r.at_step?.name || ''
const ink = (r) => ((r.display_state || r.state) === 'waiting_on_person' ? 'text-status-urgent-700 dark:text-status-urgent-400' : 'text-gray-800 dark:text-gray-200')
</script>

<template>
  <div>
    <BaseCard class="!p-0 mb-4 overflow-hidden" data-testid="workflow-tiles">
      <div class="grid grid-cols-2 sm:grid-cols-5 divide-x divide-gray-200 dark:divide-gray-750">
        <div v-for="t in strip" :key="t.key" class="min-w-0 px-5 py-4" :title="t.title" data-testid="workflow-tile">
          <p class="flex items-center gap-2 text-2xl font-bold tabular-nums text-gray-900 dark:text-gray-100">
            <span class="truncate" data-testid="workflow-tile-value">{{ t.value }}</span>
            <span v-if="t.bar != null" class="h-1 w-14 flex-none overflow-hidden rounded-full bg-gray-100 dark:bg-gray-750" aria-hidden="true">
              <span class="block h-full rounded-full bg-status-urgent-500" :style="{ width: `${t.bar}%` }" />
            </span>
            <BaseBadge v-if="t.chip" variant="urgent" size="sm">{{ t.chip }}</BaseBadge>
          </p>
          <p class="truncate text-[12.5px] text-gray-600 dark:text-gray-400">{{ t.label }}</p>
        </div>
      </div>
    </BaseCard>

    <BaseCard class="mb-4">
      <div class="flex flex-wrap items-center justify-between gap-2 mb-2">
        <h2 class="text-base font-[650] text-gray-900 dark:text-gray-100" :title="wf.summary_text">Flow</h2>
        <WorkflowLegend />
      </div>
      <WorkflowFlowDiagram
        :steps="steps"
        :pills="pills"
        selectable
        :selected-key="selectedKey"
        label="The flow"
        @select="selectedKey = $event"
      />
    </BaseCard>

    <div class="grid grid-cols-1 lg:grid-cols-5 gap-4 items-start">
      <BaseCard class="lg:col-span-2" data-testid="workflow-selected-step">
        <template v-if="selected">
          <div class="flex items-center gap-2.5 mb-3">
            <WorkflowKindIcon :kind="selected.kind" :label="selected.kind_text || selected.kind_label" />
            <h3 class="min-w-0 flex-1 truncate text-base font-[650] text-gray-900 dark:text-gray-100" :title="selected.name">{{ selected.name }}</h3>
            <BaseBadge v-if="selected.open_runs" :variant="selected.kind === 'person' ? 'urgent' : 'info'" size="sm" data-testid="workflow-selected-count">
              {{ selected.open_runs }} {{ selected.kind === 'person' ? 'waiting' : 'running' }}
            </BaseBadge>
          </div>
          <dl class="grid grid-cols-[5.5rem_1fr] gap-y-2 text-sm">
            <dt class="text-gray-500 dark:text-gray-400">{{ selected.approval ? 'Decides' : 'Runs' }}</dt>
            <dd class="flex min-w-0 flex-wrap items-center gap-2 text-gray-900 dark:text-gray-100" :title="selected.approval?.text || undefined" data-testid="workflow-selected-who">
              <WorkflowPerson v-for="p in deciders" :key="p" :name="p" />
              <span v-if="!deciders.length" class="text-gray-500 dark:text-gray-400">–</span>
            </dd>
            <dt class="text-gray-500 dark:text-gray-400">After</dt>
            <dd class="truncate text-gray-900 dark:text-gray-100">{{ (selected.after_names || []).join(', ') || 'The start' }}</dd>
            <template v-if="releases.length">
              <dt class="text-gray-500 dark:text-gray-400">Unlocks</dt>
              <dd class="flex min-w-0 flex-wrap items-center gap-x-3 text-gray-900 dark:text-gray-100" data-testid="workflow-selected-unlocks">
                <span v-for="r in releases" :key="r.key" class="inline-flex items-center gap-1" :title="r.irreversible_text || undefined">
                  {{ r.name }}<LockClosedIcon v-if="r.irreversible" class="h-3.5 w-3.5 text-status-danger-600 dark:text-status-danger-400" aria-label="Cannot be undone" />
                </span>
              </dd>
            </template>
          </dl>
          <p v-if="startedHere" class="mt-3 text-[12.5px] text-status-urgent-700 dark:text-status-urgent-400" :title="selected.approval?.rule_text || undefined" data-testid="workflow-selected-starter">
            You started {{ startedHere.label }}; someone else approves it.
          </p>
          <p v-if="selected.approval?.unresolved_text" class="mt-2 truncate text-[12.5px] text-status-warning-700 dark:text-status-warning-400" :title="selected.approval.unresolved_text">
            {{ selected.approval.unresolved_text }}
          </p>
          <button
            v-if="selected.open_runs"
            type="button"
            class="mt-3 text-sm text-action-primary-700 dark:text-action-primary-300 hover:underline"
            @click="emit('board')"
          >See the {{ selected.open_runs }} run{{ selected.open_runs === 1 ? '' : 's' }} on the board</button>
        </template>
        <p v-else class="text-sm text-gray-500 dark:text-gray-400">–</p>
      </BaseCard>

      <BaseCard class="lg:col-span-3" data-testid="workflow-recent-runs">
        <div class="flex items-baseline justify-between gap-2 mb-1">
          <h3 class="text-base font-[650] text-gray-900 dark:text-gray-100">Recent runs</h3>
          <button type="button" class="text-[12.5px] text-action-primary-700 dark:text-action-primary-300 hover:underline" @click="emit('board')">All runs</button>
        </div>
        <p v-if="!runs.length" class="py-3 text-sm text-gray-500 dark:text-gray-400">No runs yet</p>
        <table v-else class="w-full table-fixed text-sm">
          <colgroup>
            <col style="width: 18%" /><col style="width: 22%" /><col style="width: 25%" /><col style="width: 20%" /><col style="width: 15%" />
          </colgroup>
          <tbody>
            <tr v-for="r in runs" :key="r.run_no" class="h-11 border-t border-gray-200 dark:border-gray-750 first:border-t-0" data-testid="workflow-recent-run">
              <td class="pr-3 font-[650]">
                <router-link :to="runLink(r)" class="text-action-primary-700 dark:text-action-primary-300 hover:underline">{{ r.label }}</router-link>
              </td>
              <td class="pr-3 text-gray-800 dark:text-gray-200"><span v-if="startedByAgent(r)" class="block max-w-full truncate" :title="startedByAgent(r)" data-testid="workflow-run-started-by-agent">{{ startedByAgent(r) }}</span><WorkflowPerson v-else :name="startedBy(r)" class="max-w-full" /></td>
              <td class="pr-3" :title="[r.state_text, r.started_at_text ? `Started ${r.started_at_text}` : ''].filter(Boolean).join('. ') || undefined">
                <span class="flex items-center gap-2 whitespace-nowrap" :class="ink(r)" :title="r.state_text || undefined" data-testid="workflow-recent-run-state">
                  <span class="h-2 w-2 flex-none rounded-full" :class="runDot(r)" aria-hidden="true" />
                  <span>{{ runStateShort(r) }}</span>
                </span>
              </td>
              <td class="pr-3 truncate text-gray-700 dark:text-gray-300" :title="atStep(r) || undefined">{{ atStep(r) }}</td>
              <td class="text-right tabular-nums text-gray-700 dark:text-gray-300">{{ r.seconds_text || '' }}</td>
            </tr>
          </tbody>
        </table>
      </BaseCard>
    </div>
  </div>
</template>
