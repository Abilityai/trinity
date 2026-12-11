<script setup>
/**
 * Enterprise › Workflows — the list of declared workflows (trinity-enterprise#1551).
 * Reached from the Workflows card on the Enterprise page; nothing in the top menu.
 */
import { computed, onMounted } from 'vue'
import NavBar from '@/components/NavBar.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import WorkflowPageState from './WorkflowPageState.vue'

const store = useWorkflowsStore()
onMounted(() => store.loadList())

const items = computed(() => (Array.isArray(store.list.data) ? store.list.data : []))
const view = computed(() => viewState({ ...store.list, count: items.value.length }))
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-6 max-w-6xl mx-auto">
      <nav class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-2" aria-label="Breadcrumb">
        <router-link to="/enterprise" class="hover:underline">Enterprise</router-link> / Workflows
      </nav>
      <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100 mb-1">Workflows</h1>
      <p class="text-sm text-gray-600 dark:text-gray-300 mb-6">
        Steps that run one after another across your agents. People watch and approve here; agents create and change the workflows.
      </p>
      <WorkflowPageState
        :state="view.state"
        :stale="view.stale"
        subject="workflows"
        :error="store.list.error || ''"
        :retrying="store.list.loading"
        empty-title="No workflows yet"
        empty-message="Ask one of your agents to set up a workflow; it will appear here."
        @retry="store.loadList()"
      >
        <ul class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4" data-testid="workflow-list">
          <li v-for="w in items" :key="w.slug">
            <router-link :to="`/enterprise/workflows/${encodeURIComponent(w.slug)}`" class="block focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 rounded-lg">
              <BaseCard>
                <h2 class="text-sm font-[550] text-gray-900 dark:text-gray-100">{{ w.name }}</h2>
                <p v-if="w.summary" class="mt-1 text-[12.5px] text-gray-600 dark:text-gray-300">{{ w.summary }}</p>
              </BaseCard>
            </router-link>
          </li>
        </ul>
      </WorkflowPageState>
    </div>
  </div>
</template>
