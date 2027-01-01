<script setup>
/**
 * The loading / empty / failed / ready switch shared by the three Workflows
 * page shells (trinity-enterprise#1551). One footprint for every state
 * (principle 4): a skeleton while there is no data yet, LoadFailed on a failed
 * first load, the named empty copy only after a load that succeeded with
 * nothing, and the default slot once there is data. A failed refresh with data
 * on screen keeps the data and shows a stale line above it.
 */
import LoadFailed from '@/components/LoadFailed.vue'
import SkeletonLoader from '@/components/SkeletonLoader.vue'

defineProps({
  state: { type: String, required: true }, // loading | failed | empty | ready
  stale: { type: Boolean, default: false },
  subject: { type: String, required: true }, // "workflows", "this workflow", "this run"
  error: { type: String, default: '' },
  retrying: { type: Boolean, default: false },
  emptyTitle: { type: String, default: '' },
  emptyMessage: { type: String, default: '' },
})
defineEmits(['retry'])
</script>

<template>
  <div class="min-h-[16rem]" :aria-busy="state === 'loading'">
    <div v-if="state === 'loading'" data-testid="workflow-page-loading">
      <span class="sr-only">Loading {{ subject }}…</span>
      <SkeletonLoader :count="4" height="3rem" gap="0.75rem" />
    </div>
    <LoadFailed
      v-else-if="state === 'failed'"
      :title="`Couldn't load ${subject}`"
      :message="error || 'The request failed.'"
      :retrying="retrying"
      @retry="$emit('retry')"
    />
    <div v-else-if="state === 'empty'" class="text-center px-4 py-12" data-testid="workflow-page-empty">
      <p class="font-medium text-gray-900 dark:text-gray-100">{{ emptyTitle }}</p>
      <p v-if="emptyMessage" class="text-sm mt-1 text-gray-600 dark:text-gray-400">{{ emptyMessage }}</p>
      <div v-if="$slots['empty-action']" class="mt-4"><slot name="empty-action" /></div>
    </div>
    <template v-else>
      <p v-if="stale" class="mb-3 text-[12.5px] text-status-warning-700 dark:text-status-warning-400" role="status">
        Couldn't refresh {{ subject }} — showing the last data that loaded.
      </p>
      <slot />
    </template>
  </div>
</template>
