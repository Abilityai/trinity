<script setup>
/** The four-item key of the workflow screens (trinity-enterprise#1549 redesign). */
import { LockClosedIcon } from '@heroicons/vue/20/solid'
import WorkflowKindIcon from './WorkflowKindIcon.vue'

const KINDS = [
  { kind: 'script', text: 'Script' },
  { kind: 'ai', text: 'AI' },
  { kind: 'person', text: 'Person decides' },
]
</script>

<template>
  <p class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12.5px] text-gray-600 dark:text-gray-300" data-testid="workflow-kind-legend">
    <span v-for="k in KINDS" :key="k.kind" class="inline-flex items-center gap-1.5">
      <WorkflowKindIcon :kind="k.kind" size="sm" />{{ k.text }}
    </span>
    <span class="inline-flex items-center gap-1.5">
      <LockClosedIcon class="h-3.5 w-3.5 text-status-danger-600 dark:text-status-danger-400" aria-hidden="true" />Cannot be undone
    </span>
  </p>
</template>
