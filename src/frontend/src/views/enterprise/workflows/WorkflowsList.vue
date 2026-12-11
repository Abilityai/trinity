<script setup>
/**
 * Enterprise › Workflows — All workflows (trinity-enterprise#1551).
 * Reached from the Workflows card on the Enterprise page; nothing in the top menu.
 *
 * Three tiles, the table of the approved mockup (step strip, agents, open
 * runs, waiting on a person, last run, right first time, state, saved by) and
 * the "who creates workflows" note. Only the server's words and names are
 * rendered; the slug is used for the link and never shown.
 */
import { computed, onMounted, onUnmounted } from 'vue'
import NavBar from '@/components/NavBar.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import { useWorkflowsStore, follow } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { KIND_VARIANT, STATUS_VARIANT, kindShort, runVariant } from './workflowWords'
import WorkflowPageState from './WorkflowPageState.vue'

const store = useWorkflowsStore()
let stop = null
onMounted(() => {
  store.loadList()
  stop = follow(() => store.loadList())
})
onUnmounted(() => stop && stop())

const items = computed(() => {
  const d = store.list.data
  return Array.isArray(d?.workflows) ? d.workflows : []
})
const view = computed(() => viewState({ ...store.list, count: items.value.length }))
const emptyText = computed(
  () => store.list.data?.empty_text || 'Ask one of your agents to set up a workflow; it will appear here.'
)

const tiles = computed(() => {
  const ws = items.value
  const paused = ws.filter((w) => w.status === 'paused').length
  const active = ws.filter((w) => w.status === 'active').length
  const open = ws.reduce((n, w) => n + (w.open_runs || 0), 0)
  const withOpen = ws.filter((w) => (w.open_runs || 0) > 0).length
  const waiting = ws.reduce((n, w) => n + (w.waiting_on_person || 0), 0)
  const waitingIn = ws.filter((w) => (w.waiting_on_person || 0) > 0).map((w) => w.name)
  return [
    { label: 'Workflows', value: ws.length, detail: `${active} active, ${paused} paused` },
    { label: 'Open runs', value: open, detail: `Across ${withOpen} workflow${withOpen === 1 ? '' : 's'}` },
    {
      label: 'Waiting on a person',
      value: waiting,
      detail: waiting ? `In ${waitingIn.join(', ')}` : 'Nobody is waited on.',
      tone: waiting ? 'urgent' : null,
    },
  ]
})

const LEGEND = [
  { kind: 'script', short: 'S', text: 'a script' },
  { kind: 'ai', short: 'AI', text: 'an AI step' },
  { kind: 'person', short: 'P', text: 'a person decides' },
]

const linkOf = (w) => `/enterprise/workflows/${encodeURIComponent(w.slug)}`
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-4 sm:p-6 max-w-6xl mx-auto">
      <nav class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-2" aria-label="Breadcrumb">
        <router-link to="/enterprise" class="hover:underline">Enterprise</router-link> / Workflows
      </nav>
      <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100 mb-1">Workflows</h1>
      <p class="text-sm text-gray-600 dark:text-gray-300">
        Repeatable work that runs across agents, step by step, with every step recorded.
      </p>
      <p class="text-[11.5px] text-gray-500 dark:text-gray-400 mb-6" data-testid="workflow-times-utc">Times in UTC</p>
      <WorkflowPageState
        :state="view.state"
        :stale="view.stale"
        subject="workflows"
        :error="store.list.error || ''"
        :retrying="store.list.loading"
        empty-title="No workflows yet"
        :empty-message="emptyText"
        @retry="store.loadList()"
      >
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-4 mb-6" data-testid="workflow-list-tiles">
          <BaseCard v-for="t in tiles" :key="t.label">
            <p class="text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">{{ t.label }}</p>
            <p class="text-2xl font-bold text-gray-900 dark:text-gray-100">{{ t.value }}</p>
            <p
              class="text-[12.5px]"
              :class="t.tone === 'urgent' ? 'text-status-urgent-700 dark:text-status-urgent-400' : 'text-gray-600 dark:text-gray-300'"
            >{{ t.detail }}</p>
          </BaseCard>
        </div>

        <BaseCard>
          <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100">All workflows</h2>
          <p class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-3">
            {{ items.length }} shown: the ones whose agents you can open.
          </p>
          <div class="overflow-x-auto max-h-[70vh] overflow-y-auto">
            <table class="w-full text-sm" data-testid="workflow-list">
              <thead>
                <tr class="text-left text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">
                  <th class="py-2 pr-3">Workflow</th>
                  <th class="py-2 pr-3">Steps, in order</th>
                  <th class="py-2 pr-3">Agents</th>
                  <th class="py-2 pr-3 text-right">Open</th>
                  <th class="py-2 pr-3">Needs a person</th>
                  <th class="py-2 pr-3">Last run</th>
                  <th class="py-2 pr-3">Right first time</th>
                  <th class="py-2 pr-3">State</th>
                  <th class="py-2">Saved by</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="w in items" :key="w.slug" class="border-t border-gray-200 dark:border-gray-750 align-top">
                  <td class="py-2 pr-3 font-[550]">
                    <router-link :to="linkOf(w)" class="text-action-primary-700 dark:text-action-primary-300 hover:underline">{{ w.name }}</router-link>
                  </td>
                  <td class="py-2 pr-3">
                    <span class="inline-flex flex-wrap items-center gap-1" data-testid="workflow-step-strip">
                      <template v-for="(s, i) in w.steps || []" :key="i">
                        <span v-if="i" class="text-gray-500 dark:text-gray-400" aria-hidden="true">›</span>
                        <BaseBadge size="sm" :variant="KIND_VARIANT[s.kind] || 'neutral'" :title="`${s.name}: ${s.kind_label}`">
                          {{ s.short || kindShort(s.kind_label) }}<span class="sr-only">: {{ s.name }}</span>
                        </BaseBadge>
                      </template>
                    </span>
                  </td>
                  <td class="py-2 pr-3 text-gray-700 dark:text-gray-300">{{ (w.agents || []).join(', ') }}</td>
                  <td class="py-2 pr-3 text-right tabular-nums">{{ w.open_runs || 0 }}</td>
                  <td class="py-2 pr-3">
                    <BaseBadge v-if="w.waiting_on_person" variant="urgent">{{ w.waiting_on_person }} waiting</BaseBadge>
                  </td>
                  <td class="py-2 pr-3 text-gray-700 dark:text-gray-300">
                    <template v-if="w.last_run">{{ w.last_run.label }}<template v-if="w.last_run.at_text">, {{ w.last_run.at_text }}</template>
                      <BaseBadge v-if="w.last_run.state_text" size="sm" class="ml-1" :variant="runVariant(w.last_run)" data-testid="workflow-last-run-state">{{ w.last_run.state_text }}</BaseBadge>
                    </template>
                    <template v-else>No runs yet</template>
                  </td>
                  <td class="py-2 pr-3" :title="w.right_first_time?.text">
                    {{ w.right_first_time?.share != null ? `${Math.round(w.right_first_time.share * 100)}%` : 'No runs yet' }}
                  </td>
                  <td class="py-2 pr-3">
                    <BaseBadge :variant="STATUS_VARIANT[w.status] || 'neutral'" :title="w.status_text">
                      {{ (w.status_text || '').split(':')[0] }}
                    </BaseBadge>
                  </td>
                  <td class="py-2 text-gray-700 dark:text-gray-300" data-testid="workflow-saved-by">{{ w.saved_by_text || '' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12.5px] text-gray-600 dark:text-gray-300" data-testid="workflow-kind-legend">
            <span v-for="k in LEGEND" :key="k.kind" class="inline-flex items-center gap-1">
              <BaseBadge size="sm" :variant="KIND_VARIANT[k.kind]">{{ k.short }}</BaseBadge>{{ k.text }}
            </span>
          </p>
        </BaseCard>
      </WorkflowPageState>

      <BaseCard class="mt-6" data-testid="workflow-who-creates">
        <h2 class="text-sm font-[650] text-gray-900 dark:text-gray-100">How a workflow gets here</h2>
        <p class="mt-1 text-[12.5px] text-gray-600 dark:text-gray-300">
          You describe the work to an agent or the assistant. It sets up the workflow: the steps, which agent runs each,
          and where a person must approve. You see it here before its first run, and every change is a new version.
          People watch and approve here; agents create and change the workflows.
        </p>
      </BaseCard>
    </div>
  </div>
</template>
