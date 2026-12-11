<script setup>
/**
 * The Setup tab of one workflow (trinity-enterprise#1551), read-only: the
 * current version in plain words and as a table of steps, when it starts and
 * its limits in words, the version history with who saved and who accepted
 * each and the change sentence, and what the workflow may do. Every sentence
 * is the server's; no key or code is rendered.
 */
import { computed } from 'vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import WorkflowPageState from './WorkflowPageState.vue'

const props = defineProps({ slug: { type: String, required: true } })
const store = useWorkflowsStore()

const d = computed(() => store.setup.data || {})
const steps = computed(() => (Array.isArray(d.value.steps) ? d.value.steps : []))
const words = computed(() => (Array.isArray(d.value.plain_words) ? d.value.plain_words : []))
const versions = computed(() => (Array.isArray(d.value.versions) ? d.value.versions : []))
const mayDo = computed(() => (Array.isArray(d.value.may_do) ? d.value.may_do : []))
const view = computed(() => viewState({ ...store.setup, count: steps.value.length + versions.value.length }))
const accepted = (v) => (v.accepted_by_email || []).join(', ')
</script>

<template>
  <WorkflowPageState
    :state="view.state"
    :stale="view.stale"
    subject="the setup"
    :error="store.setup.error || ''"
    :retrying="store.setup.loading"
    empty-title="Nothing is set up yet"
    empty-message="This workflow has no version yet. Ask the agent that owns it to declare its steps."
    @retry="store.loadSetup(props.slug)"
  >
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-4" data-testid="workflow-setup">
      <div class="lg:col-span-2 space-y-4">
        <BaseCard>
          <h3 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-2">In plain words</h3>
          <ol class="list-decimal pl-5 space-y-1 text-sm text-gray-800 dark:text-gray-200" data-testid="workflow-setup-words">
            <li v-for="(w, i) in words" :key="i">{{ w }}</li>
          </ol>
        </BaseCard>
        <BaseCard>
          <h3 class="text-lg font-[650] text-gray-900 dark:text-gray-100">
            {{ d.describes_version_no ? `What version ${d.describes_version_no} says` : 'What it says' }}
          </h3>
          <p class="text-[12.5px] text-gray-600 dark:text-gray-300 mb-3">{{ d.read_only_text }}</p>
          <dl class="grid grid-cols-1 sm:grid-cols-[8rem_1fr] gap-x-4 gap-y-2 text-sm mb-4">
            <dt class="text-gray-600 dark:text-gray-400">Starts</dt>
            <dd class="text-gray-900 dark:text-gray-100" data-testid="workflow-setup-starts">{{ d.schedule_text }}</dd>
            <dt class="text-gray-600 dark:text-gray-400">Limits</dt>
            <dd class="text-gray-900 dark:text-gray-100" data-testid="workflow-setup-limits">{{ d.limits_text }}</dd>
          </dl>
          <div class="overflow-x-auto">
            <table class="w-full text-sm" data-testid="workflow-setup-steps">
              <thead>
                <tr class="text-left text-[11.5px] uppercase tracking-wide text-gray-600 dark:text-gray-400">
                  <th class="py-2 pr-3">Step</th>
                  <th class="py-2 pr-3">Who runs it</th>
                  <th class="py-2 pr-3">Skill</th>
                  <th class="py-2 pr-3">Kind</th>
                  <th class="py-2 pr-3">Runs after</th>
                  <th class="py-2">Notes</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(s, i) in steps" :key="i" class="border-t border-gray-200 dark:border-gray-750 align-top">
                  <td class="py-2 pr-3 font-[550] text-gray-900 dark:text-gray-100">{{ s.name }}</td>
                  <td class="py-2 pr-3">{{ s.approval ? s.approval.text : s.agent }}</td>
                  <td class="py-2 pr-3">{{ s.playbook_name || '' }}</td>
                  <td class="py-2 pr-3">{{ s.kind_label }}</td>
                  <td class="py-2 pr-3">{{ (s.after_names || []).join(' and ') || 'The start' }}</td>
                  <td class="py-2" :class="s.irreversible_text ? 'text-status-danger-700 dark:text-status-danger-400' : ''">{{ s.irreversible_text || '' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </BaseCard>
      </div>

      <div class="space-y-4">
        <BaseCard>
          <h3 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-2">Versions</h3>
          <ol class="space-y-3" data-testid="workflow-setup-versions">
            <li v-for="v in versions" :key="v.version_no" class="text-sm">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-[650] text-gray-900 dark:text-gray-100">Version {{ v.version_no }}</span>
                <BaseBadge v-if="v.current" variant="success">Current</BaseBadge>
                <BaseBadge v-else variant="neutral">{{ v.state_text }}</BaseBadge>
              </div>
              <p class="text-[12.5px] text-gray-600 dark:text-gray-400">
                Saved by {{ v.saved_by_email || 'an agent' }}{{ v.saved_at_text ? `, ${v.saved_at_text}` : '' }}
              </p>
              <ul v-if="v.changes && v.changes.length" class="list-disc pl-5 text-gray-800 dark:text-gray-200 space-y-0.5" data-testid="workflow-setup-changes">
                <li v-for="(c, i) in v.changes" :key="i">{{ c }}</li>
              </ul>
              <p v-else class="text-gray-800 dark:text-gray-200">{{ v.change_text }}</p>
              <p v-if="accepted(v)" class="text-[12.5px] text-gray-600 dark:text-gray-400">
                Accepted by {{ accepted(v) }}{{ v.accepted_at_text ? `, ${v.accepted_at_text}` : '' }}
              </p>
            </li>
          </ol>
        </BaseCard>

        <BaseCard>
          <h3 class="text-lg font-[650] text-gray-900 dark:text-gray-100 mb-2">What this workflow may do</h3>
          <p v-if="!mayDo.length" class="text-sm text-gray-600 dark:text-gray-300">Nothing is allowed yet.</p>
          <ul v-else class="space-y-2 text-sm" data-testid="workflow-setup-may-do">
            <li v-for="(m, i) in mayDo" :key="i">
              <p class="text-gray-800 dark:text-gray-200">{{ m.text }}</p>
              <BaseBadge size="sm" :variant="m.state === 'approved' ? 'success' : 'neutral'">{{ m.state_text }}</BaseBadge>
            </li>
          </ul>
        </BaseCard>
      </div>
    </div>
  </WorkflowPageState>
</template>
