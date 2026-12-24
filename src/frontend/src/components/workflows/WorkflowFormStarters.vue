<script setup>
/**
 * "Who can start a run" in the workflow form (trinity-enterprise#1655):
 * the workflow's owner, its stop owner and admins always can; "These agents too" picks
 * agents from the catalog by their labels. The page owns the picked list
 * (agent names) and passes it in; it is edited in place, like the schedule
 * state. The server's refusal for a named agent shows here as its sentence.
 * No name, key or code is drawn where a label exists.
 */
import { computed } from 'vue'
import { CheckIcon } from '@heroicons/vue/20/solid'
import BaseCard from '@/components/base/BaseCard.vue'
import { AGENTS_LINE, PEOPLE_LINE, STARTERS_TITLE } from '@/views/enterprise/workflows/workflowStarters'

const props = defineProps({
  picked: { type: Array, required: true }, // agent names, edited in place
  choices: { type: Array, default: () => [] }, // [{ agent, label }]
  refusal: { type: String, default: '' },
})

const on = (agent) => props.picked.includes(agent)
function toggle(agent, checked) {
  const i = props.picked.indexOf(agent)
  if (checked && i < 0) props.picked.push(agent)
  else if (!checked && i >= 0) props.picked.splice(i, 1)
}
const none = computed(() => !props.choices.length)
</script>

<template>
  <BaseCard data-testid="wf-form-starters">
    <fieldset>
      <legend class="mb-3 text-base font-[650] text-gray-900 dark:text-gray-100">{{ STARTERS_TITLE }}</legend>
      <p class="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200">
        <CheckIcon class="h-4 w-4 flex-none text-status-success-600 dark:text-status-success-400" aria-hidden="true" />
        <span data-testid="wf-form-starters-people">{{ PEOPLE_LINE }}</span>
      </p>
      <p class="mt-3 text-[12.5px] font-[550] text-gray-700 dark:text-gray-300">{{ AGENTS_LINE }}</p>
      <p v-if="none" class="mt-1 text-[12.5px] text-gray-500 dark:text-gray-400">No agent you can open yet.</p>
      <ul v-else class="mt-1 max-h-48 space-y-1 overflow-y-auto" :aria-label="AGENTS_LINE">
        <li v-for="c in choices" :key="c.agent">
          <label class="flex min-w-0 items-center gap-2 text-sm text-gray-800 dark:text-gray-200" data-testid="wf-form-starter-option">
            <input type="checkbox" :checked="on(c.agent)" @change="toggle(c.agent, $event.target.checked)" />
            <span class="truncate" :title="c.label">{{ c.label }}</span>
          </label>
        </li>
      </ul>
    </fieldset>
    <p v-if="refusal" role="alert" class="mt-3 text-[12.5px] text-status-danger-700 dark:text-status-danger-400" data-testid="wf-form-starters-refusal">{{ refusal }}</p>
  </BaseCard>
</template>
