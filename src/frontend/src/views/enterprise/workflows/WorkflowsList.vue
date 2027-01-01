<script setup>
/**
 * Enterprise › Workflows — All workflows (trinity-enterprise#1551; redesign
 * pass of chain-ent1549, mockup v2 "1-all-workflows").
 * Reached from the Workflows card on the Enterprise page; nothing in the top menu.
 *
 * Picture first: one table on one grid. A workflow's state is the dot by its
 * name, its steps an icon strip, its agents an avatar stack, the runs waiting
 * on a person a chip, the last run a state dot with its label and time, and
 * right first time a small bar with the number. Every explanation is a
 * `title`. Only the server's words and names are rendered; the slug is used
 * for the link and never shown.
 * trinity-enterprise#1655: an "Archived" filter, off by default, shows only the
 * archived workflows (they leave the default list; nothing is deleted).
 */
import { computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import NavBar from '@/components/NavBar.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import WorkflowKindIcon from '@/components/workflows/WorkflowKindIcon.vue'
import WorkflowPerson from '@/components/workflows/WorkflowPerson.vue'
import WorkflowLegend from '@/components/workflows/WorkflowLegend.vue'
import { useWorkflowsStore, follow } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { STATUS_DOT, runDot } from './workflowWords'
import WorkflowPageState from './WorkflowPageState.vue'

const store = useWorkflowsStore()
const router = useRouter()
// trinity-enterprise#1655: a workflow is created here, in the app.
const NEW = '/enterprise/workflows/new'
const create = () => router.push(NEW)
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
const emptyText = computed(() => store.list.data?.empty_text || '')
const archived = computed(() => store.listArchived)
const toggleArchived = () => store.setListArchived(!store.listArchived)

const MAX_AVATARS = 4
const rft = (w) => (w.right_first_time?.share != null ? Math.round(w.right_first_time.share * 100) : null)
const rftBar = (p) => (p >= 80 ? 'bg-status-success-500' : 'bg-status-urgent-500')
const linkOf = (w) => `/enterprise/workflows/${encodeURIComponent(w.slug)}`
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-4 sm:p-6 max-w-6xl mx-auto">
      <div class="flex flex-wrap items-center justify-between gap-3 mb-4">
        <h1 class="flex items-baseline gap-2 text-2xl font-bold text-gray-900 dark:text-gray-100">
          Workflows
          <span v-if="view.state === 'ready'" class="text-sm font-normal tabular-nums text-gray-500 dark:text-gray-400" data-testid="workflow-count">{{ items.length }}</span>
        </h1>
        <div class="flex items-center gap-3">
          <WorkflowLegend />
          <BaseButton
            variant="secondary"
            size="sm"
            :aria-pressed="archived ? 'true' : 'false'"
            :class="archived ? 'ring-2 ring-action-primary-500/40 dark:ring-action-primary-400/40' : ''"
            data-testid="workflow-filter-archived"
            @click="toggleArchived()"
          >Archived</BaseButton>
          <BaseButton data-testid="workflow-new" @click="create()">New workflow</BaseButton>
        </div>
      </div>
      <WorkflowPageState
        :state="view.state"
        :stale="view.stale"
        subject="workflows"
        :error="store.list.error || ''"
        :retrying="store.list.loading"
        :empty-title="archived ? 'No archived workflows' : 'Create your first workflow'"
        :empty-message="archived ? '' : emptyText"
        @retry="store.loadList()"
      >
        <template #empty-action>
          <BaseButton v-if="!archived" data-testid="workflow-new-empty" @click="create()">New workflow</BaseButton>
        </template>
        <BaseCard class="!p-0 overflow-hidden">
          <div class="overflow-x-auto max-h-[70vh] overflow-y-auto">
            <table class="w-full min-w-[56rem] table-fixed text-sm" data-testid="workflow-list">
              <colgroup>
                <col style="width: 21%" />
                <col style="width: 21%" />
                <col style="width: 11%" />
                <col style="width: 6%" />
                <col style="width: 9%" />
                <col style="width: 17%" />
                <col style="width: 15%" />
              </colgroup>
              <thead>
                <tr class="text-left text-[11px] uppercase tracking-wide text-gray-500 dark:text-gray-400">
                  <th class="h-10 px-4 font-medium">Workflow</th>
                  <th class="h-10 pr-3 font-medium">Steps</th>
                  <th class="h-10 pr-3 font-medium">Agents</th>
                  <th class="h-10 pr-3 font-medium text-right">Open</th>
                  <th class="h-10 pr-3 font-medium">Waiting</th>
                  <th class="h-10 pr-3 font-medium" title="Times in UTC" data-testid="workflow-times-utc">Last run</th>
                  <th class="h-10 pr-4 font-medium text-right">Right first time</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="w in items" :key="w.slug" class="h-12 border-t border-gray-200 dark:border-gray-750" data-testid="workflow-row">
                  <td class="px-4">
                    <span class="flex min-w-0 items-center gap-2">
                      <span
                        class="h-2 w-2 flex-none rounded-full"
                        :class="STATUS_DOT[w.status] || STATUS_DOT.not_active"
                        :title="w.status_text"
                        data-testid="workflow-status-dot"
                      ><span class="sr-only">{{ (w.status_text || '').split(':')[0] }}</span></span>
                      <router-link :to="linkOf(w)" class="truncate font-[650] text-action-primary-700 dark:text-action-primary-300 hover:underline" :title="w.name">{{ w.name }}</router-link>
                    </span>
                  </td>
                  <td class="pr-3">
                    <span class="flex items-center gap-1 overflow-hidden" data-testid="workflow-step-strip">
                      <template v-for="(s, i) in w.steps || []" :key="i">
                        <span v-if="i" class="h-px w-1.5 flex-none bg-gray-300 dark:bg-gray-600" aria-hidden="true" />
                        <WorkflowKindIcon :kind="s.kind" size="sm" :label="`${s.name}: ${s.kind_label}`" />
                      </template>
                    </span>
                  </td>
                  <td class="pr-3">
                    <span class="flex items-center -space-x-1" data-testid="workflow-agents" :title="(w.agents || []).join(', ')">
                      <WorkflowPerson v-for="a in (w.agents || []).slice(0, MAX_AVATARS)" :key="a" :name="a" bare />
                      <span v-if="(w.agents || []).length > MAX_AVATARS" class="pl-2 text-[11px] text-gray-500 dark:text-gray-400">+{{ w.agents.length - MAX_AVATARS }}</span>
                    </span>
                  </td>
                  <td class="pr-3 text-right tabular-nums text-gray-900 dark:text-gray-100">{{ w.open_runs || 0 }}</td>
                  <td class="pr-3">
                    <BaseBadge v-if="w.waiting_on_person" variant="urgent" class="tabular-nums" :title="`${w.waiting_on_person} waiting on a person`" data-testid="workflow-waiting">{{ w.waiting_on_person }}</BaseBadge>
                    <span v-else class="text-gray-400 dark:text-gray-500">–</span>
                  </td>
                  <td class="pr-3">
                    <span v-if="w.last_run" class="flex min-w-0 items-center gap-2" :title="w.last_run.state_text" data-testid="workflow-last-run">
                      <span class="h-2 w-2 flex-none rounded-full" :class="runDot(w.last_run)" data-testid="workflow-last-run-state"><span class="sr-only">{{ w.last_run.state_text }}</span></span>
                      <span class="flex-none text-gray-900 dark:text-gray-100">{{ w.last_run.label }}</span>
                      <span class="truncate text-gray-500 dark:text-gray-400">{{ w.last_run.at_text || '' }}</span>
                    </span>
                    <span v-else class="text-gray-400 dark:text-gray-500">–</span>
                  </td>
                  <td class="pr-4" :title="w.right_first_time?.text">
                    <span v-if="rft(w) != null" class="flex items-center justify-end gap-3" data-testid="workflow-rft">
                      <span class="h-1.5 w-16 overflow-hidden rounded-full bg-gray-100 dark:bg-gray-750" aria-hidden="true">
                        <span class="block h-full rounded-full" :class="rftBar(rft(w))" :style="{ width: `${rft(w)}%` }" />
                      </span>
                      <span class="w-10 text-right tabular-nums text-gray-900 dark:text-gray-100">{{ rft(w) }}%</span>
                    </span>
                    <span v-else class="block text-right text-gray-400 dark:text-gray-500" data-testid="workflow-rft">–</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </BaseCard>
      </WorkflowPageState>
    </div>
  </div>
</template>
