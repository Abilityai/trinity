<script setup>
/**
 * Enterprise › Workflows › one workflow (trinity-enterprise#1551).
 * Tabs Flow, Board, Measures, Setup. This slice draws the Flow tab; the other
 * three say plainly that they are not built yet.
 */
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import NavBar from '@/components/NavBar.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import OverflowTabs from '@/components/OverflowTabs.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import WorkflowPageState from './WorkflowPageState.vue'

const route = useRoute()
const store = useWorkflowsStore()

const TABS = [
  { id: 'flow', label: 'Flow' },
  { id: 'board', label: 'Board' },
  { id: 'measures', label: 'Measures' },
  { id: 'setup', label: 'Setup' },
]
const tab = ref('flow')
const selected = ref(null)

watch(
  () => route.params.slug,
  (slug) => {
    if (slug) store.loadWorkflow(String(slug))
  },
  { immediate: true }
)

const wf = computed(() => store.workflow.data)
const steps = computed(() => (Array.isArray(wf.value?.steps) ? wf.value.steps : []))
const view = computed(() => viewState({ ...store.workflow, count: steps.value.length }))
const title = computed(() => wf.value?.name || 'Workflow')
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-6 max-w-6xl mx-auto">
      <nav class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-2" aria-label="Breadcrumb">
        <router-link to="/enterprise" class="hover:underline">Enterprise</router-link> /
        <router-link to="/enterprise/workflows" class="hover:underline">Workflows</router-link> / {{ title }}
      </nav>
      <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100 mb-1" data-testid="workflow-title">{{ title }}</h1>
      <p class="text-sm text-gray-600 dark:text-gray-300 mb-4 min-h-[1.25rem]">{{ wf?.summary || '' }}</p>
      <OverflowTabs v-model="tab" :tabs="TABS" tablist-label="Workflow views" class="mb-4" />
      <WorkflowPageState
        :state="view.state"
        :stale="view.stale"
        subject="this workflow"
        :error="store.workflow.error || ''"
        :retrying="store.workflow.loading"
        empty-title="This workflow has no steps yet"
        empty-message="Ask the agent that owns it to add its first step."
        @retry="store.loadWorkflow(String(route.params.slug))"
      >
        <BaseCard v-if="tab === 'flow'">
          <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-3">The flow</h2>
          <WorkflowFlowDiagram
            :steps="steps"
            :pills="wf?.pills || {}"
            selectable
            :selected-key="selected"
            label="The flow"
            @select="selected = $event"
          />
        </BaseCard>
        <BaseCard v-else>
          <p class="text-sm text-gray-600 dark:text-gray-300" data-testid="workflow-tab-not-built">
            This view is not built yet. The Flow tab shows the steps.
          </p>
        </BaseCard>
      </WorkflowPageState>
    </div>
  </div>
</template>
