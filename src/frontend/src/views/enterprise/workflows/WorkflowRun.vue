<script setup>
/**
 * Enterprise › Workflows › one workflow › one run (trinity-enterprise#1551).
 * The flow diagram coloured by where this run is.
 */
import { computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import NavBar from '@/components/NavBar.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import WorkflowPageState from './WorkflowPageState.vue'

const route = useRoute()
const store = useWorkflowsStore()

function load() {
  const { slug, runNo } = route.params
  if (slug && runNo) store.loadRun(String(slug), String(runNo))
}
watch(() => [route.params.slug, route.params.runNo], load, { immediate: true })

const run = computed(() => store.run.data)
const steps = computed(() => (Array.isArray(run.value?.steps) ? run.value.steps : []))
const view = computed(() => viewState({ ...store.run, count: steps.value.length }))
const workflowName = computed(() => run.value?.workflowName || 'Workflow')
const title = computed(() => run.value?.title || 'Run')
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-6 max-w-6xl mx-auto">
      <nav class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-2" aria-label="Breadcrumb">
        <router-link to="/enterprise" class="hover:underline">Enterprise</router-link> /
        <router-link to="/enterprise/workflows" class="hover:underline">Workflows</router-link> /
        <router-link :to="`/enterprise/workflows/${encodeURIComponent(String(route.params.slug))}`" class="hover:underline">{{ workflowName }}</router-link> / Run
      </nav>
      <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100 mb-1" data-testid="workflow-run-title">{{ title }}</h1>
      <p class="text-sm text-gray-600 dark:text-gray-300 mb-4 min-h-[1.25rem]">{{ run?.summary || '' }}</p>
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
        <BaseCard>
          <h2 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-3">Where this run is</h2>
          <WorkflowFlowDiagram :steps="steps" :states="run?.states || {}" label="Where this run is" />
        </BaseCard>
      </WorkflowPageState>
    </div>
  </div>
</template>
