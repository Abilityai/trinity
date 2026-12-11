<script setup>
/**
 * Enterprise › Workflows › one workflow (trinity-enterprise#1551).
 *
 * The header (name, state, version, schedule; Start a run / Pause / Resume
 * shown only when the overview's `may` flag allows it, and a refusal shown in
 * the server's own sentence) over four tabs: Flow, Board, Measures, Setup.
 * While open, the page re-reads on a heard workflow change and every 30 s.
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import NavBar from '@/components/NavBar.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import OverflowTabs from '@/components/OverflowTabs.vue'
import { useWorkflowsStore, follow } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import { STATUS_VARIANT } from './workflowWords'
import WorkflowPageState from './WorkflowPageState.vue'
import WorkflowFlowTab from './WorkflowFlowTab.vue'
import WorkflowBoardTab from './WorkflowBoardTab.vue'
import WorkflowSetupTab from './WorkflowSetupTab.vue'
import WorkflowMeasuresTab from './WorkflowMeasuresTab.vue'

const route = useRoute()
const store = useWorkflowsStore()

const TABS = [
  { id: 'flow', label: 'Flow' },
  { id: 'board', label: 'Board' },
  { id: 'measures', label: 'Measures' },
  { id: 'setup', label: 'Setup' },
]
const tab = ref('flow')
const measuresTab = ref(null)
const slug = computed(() => String(route.params.slug || ''))

function loadTab() {
  if (!slug.value) return
  if (tab.value === 'board' && store.loadBoard) store.loadBoard(slug.value)
  if (tab.value === 'setup' && store.loadSetup) store.loadSetup(slug.value)
  if (tab.value === 'measures' && measuresTab.value) measuresTab.value.load()
}
function reload() {
  if (!slug.value) return
  store.loadWorkflow(slug.value)
  loadTab()
}

watch(slug, (s) => s && store.loadWorkflow(s), { immediate: true })
watch(tab, loadTab)
let stop = null
onMounted(() => (stop = follow(reload)))
onUnmounted(() => stop && stop())

const wf = computed(() => store.workflow.data)
const steps = computed(() => (Array.isArray(wf.value?.steps) ? wf.value.steps : []))
const view = computed(() => viewState({ ...store.workflow, count: steps.value.length }))
const title = computed(() => wf.value?.name || 'Workflow')
const may = computed(() => wf.value?.may || {})
const statusWord = computed(() => (wf.value?.status_text || '').split(':')[0])

const acting = ref('')
const refusal = ref('')
async function act(verb) {
  acting.value = verb
  refusal.value = ''
  const res = await store.act(verb)
  acting.value = ''
  if (!res.ok) refusal.value = res.message
}
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-4 sm:p-6 max-w-6xl mx-auto">
      <nav class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-2" aria-label="Breadcrumb">
        <router-link to="/enterprise" class="hover:underline">Enterprise</router-link> /
        <router-link to="/enterprise/workflows" class="hover:underline">Workflows</router-link> / {{ title }}
      </nav>
      <div class="flex flex-wrap items-start justify-between gap-3 mb-1">
        <div class="flex flex-wrap items-center gap-2 min-w-0">
          <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100" data-testid="workflow-title">{{ title }}</h1>
          <template v-if="wf">
            <BaseBadge :variant="STATUS_VARIANT[wf.status] || 'neutral'" :title="wf.status_text" data-testid="workflow-status">{{ statusWord }}</BaseBadge>
            <BaseBadge v-if="wf.version_no" variant="neutral">Version {{ wf.version_no }}</BaseBadge>
          </template>
        </div>
        <div v-if="wf" class="flex flex-wrap gap-2" data-testid="workflow-actions">
          <BaseButton v-if="may.pause" variant="secondary" :loading="acting === 'pause'" @click="act('pause')">Pause</BaseButton>
          <BaseButton v-if="may.resume" variant="secondary" :loading="acting === 'resume'" @click="act('resume')">Resume</BaseButton>
          <BaseButton v-if="may.start" :loading="acting === 'start'" @click="act('start')">Start a run</BaseButton>
        </div>
      </div>
      <p class="text-sm text-gray-600 dark:text-gray-300 min-h-[1.25rem]" data-testid="workflow-schedule">{{ wf?.schedule_text || '' }}</p>
      <p class="text-sm text-gray-600 dark:text-gray-300 mb-2 min-h-[1.25rem]">
        <template v-if="wf?.saved_by_email">Saved by {{ wf.saved_by_email }}. </template>
        <template v-if="wf">People watch and approve here; agents create and change the workflow.</template>
      </p>
      <p class="text-[11.5px] text-gray-500 dark:text-gray-400 mb-2" data-testid="workflow-times-utc">Times in UTC</p>
      <p v-if="refusal" role="alert" class="mb-2 text-sm text-status-danger-700 dark:text-status-danger-400" data-testid="workflow-refusal">
        {{ refusal }}
      </p>
      <OverflowTabs v-model="tab" :tabs="TABS" tablist-label="Workflow views" class="mb-4" />
      <WorkflowPageState
        :state="view.state"
        :stale="view.stale"
        subject="this workflow"
        :error="store.workflow.error || ''"
        :retrying="store.workflow.loading"
        empty-title="This workflow has no steps yet"
        empty-message="Ask the agent that owns it to add its first step."
        @retry="reload()"
      >
        <WorkflowFlowTab v-if="tab === 'flow'" :wf="wf" :slug="slug" @board="tab = 'board'" />
        <WorkflowBoardTab v-else-if="tab === 'board'" :wf="wf" :slug="slug" />
        <WorkflowSetupTab v-else-if="tab === 'setup'" :slug="slug" />
        <WorkflowMeasuresTab v-else ref="measuresTab" :slug="slug" :wf="wf" />
      </WorkflowPageState>
    </div>
  </div>
</template>
