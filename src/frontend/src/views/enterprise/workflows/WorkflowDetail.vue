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
import BaseInput from '@/components/base/BaseInput.vue'
import BaseModal from '@/components/base/BaseModal.vue'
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
const opened = ref(null)
async function act(verb) {
  acting.value = verb
  refusal.value = ''
  if (verb === 'start') opened.value = null
  const res = await store.act(verb)
  acting.value = ''
  if (!res.ok) refusal.value = res.message
  else if (verb === 'start' && res.run?.run_no) opened.value = res.run.run_no
}

// ent#1551 round 4: a start that needs fields asks for them first.
const startFields = computed(() => (Array.isArray(wf.value?.start_fields) ? wf.value.start_fields : []))
const asking = ref(false)
const values = ref({})
const askRefusal = ref('')
const NUMERIC = new Set(['number', 'integer'])
function startRun() {
  if (!startFields.value.length) return act('start')
  values.value = Object.fromEntries(startFields.value.map((f) => [f.name, f.type === 'boolean' ? false : '']))
  askRefusal.value = ''
  opened.value = null
  asking.value = true
}
async function submitStart() {
  askRefusal.value = ''
  const fields = {}
  for (const f of startFields.value) {
    const raw = values.value[f.name]
    if (f.type === 'boolean') { fields[f.name] = !!raw; continue }
    if (raw === '' || raw === null || raw === undefined || String(raw).trim() === '') {
      askRefusal.value = `Fill in ${f.label}.`
      return
    }
    if (NUMERIC.has(f.type)) {
      const n = Number(raw)
      if (!Number.isFinite(n) || (f.type === 'integer' && !Number.isInteger(n))) {
        askRefusal.value = `${f.label} must be ${f.type === 'integer' ? 'a whole number' : 'a number'}.`
        return
      }
      fields[f.name] = n
    } else fields[f.name] = String(raw)
  }
  acting.value = 'start'
  const res = await store.act('start', { fields })
  acting.value = ''
  if (!res.ok) { askRefusal.value = res.message; return }
  asking.value = false
  if (res.run?.run_no) opened.value = res.run.run_no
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
          <BaseButton v-if="may.start" :loading="acting === 'start'" @click="startRun()">Start a run</BaseButton>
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
      <p v-if="opened" class="mb-2 text-sm text-gray-700 dark:text-gray-200" data-testid="workflow-start-opened">
        <router-link :to="`/enterprise/workflows/${slug}/runs/${opened}`" class="font-medium text-action-primary hover:underline">Open Run {{ opened }}</router-link>
      </p>
      <BaseModal v-model="asking" labelledby="workflow-start-title" :close-on-backdrop="false"
                 panel-class="relative w-full max-w-md rounded-lg bg-white p-6 shadow-xl dark:bg-gray-800">
        <form data-testid="workflow-start-dialog" novalidate @submit.prevent="submitStart()" @keydown.enter.prevent="submitStart()">
          <h2 id="workflow-start-title" class="text-lg font-semibold text-gray-900 dark:text-gray-100 mb-1">Start a run</h2>
          <p class="text-sm text-gray-600 dark:text-gray-300 mb-4">This workflow needs these to start.</p>
          <div class="space-y-3">
            <template v-for="f in startFields" :key="f.name">
              <label v-if="f.type === 'boolean'" class="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-100">
                <input :id="`workflow-start-field-${f.name}`" v-model="values[f.name]" type="checkbox"
                       :data-testid="`workflow-start-field-${f.name}`" />
                {{ f.label }}
              </label>
              <BaseInput v-else :id="`workflow-start-field-${f.name}`" v-model="values[f.name]" :label="f.label"
                         :type="f.type === 'number' || f.type === 'integer' ? 'number' : 'text'"
                         :step="f.type === 'integer' ? '1' : undefined" required
                         :data-testid="`workflow-start-field-${f.name}`" />
            </template>
          </div>
          <p v-if="askRefusal" role="alert" class="mt-3 text-sm text-status-danger-700 dark:text-status-danger-400" data-testid="workflow-start-refusal">
            {{ askRefusal }}
          </p>
          <div class="mt-5 flex justify-end gap-2">
            <BaseButton type="button" variant="secondary" data-testid="workflow-start-cancel" @click="asking = false">Cancel</BaseButton>
            <BaseButton type="button" :loading="acting === 'start'" data-testid="workflow-start-submit" @click="submitStart()">Start</BaseButton>
          </div>
        </form>
      </BaseModal>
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
