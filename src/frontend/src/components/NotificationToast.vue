<template>
  <!-- The ground is opaque in both themes, because the message floats over the
       page's own text (#5568, #5578). -->
  <div
    v-if="notification"
    :role="notification.type === 'error' ? 'alert' : 'status'"
    :class="[
      'fixed right-6 z-50 px-4 py-3 rounded-lg shadow-lg transition-all duration-300',
      notification.type === 'success' ? 'bg-status-success-100 dark:bg-status-success-900 border border-status-success-400 dark:border-status-success-700 text-status-success-700 dark:text-status-success-300'
        : notification.type === 'info' ? 'bg-status-info-100 dark:bg-status-info-900 border border-status-info-400 dark:border-status-info-700 text-status-info-700 dark:text-status-info-300'
        : notification.type === 'warning' ? 'max-w-md bg-status-warning-100 dark:bg-status-warning-900 border border-status-warning-400 dark:border-status-warning-700 text-status-warning-700 dark:text-status-warning-300'
        : 'bg-status-danger-100 dark:bg-status-danger-900 border border-status-danger-400 dark:border-status-danger-700 text-status-danger-700 dark:text-status-danger-300'
    ]"
  >
    <span>{{ notification.message }}</span>
    <button
      v-if="notification.type === 'error' || notification.type === 'warning'"
      type="button"
      class="ml-3 font-medium opacity-70 hover:opacity-100 focus:outline-none focus:ring-2 focus:ring-status-danger-500/40 rounded"
      aria-label="Dismiss notification"
      @click="$emit('dismiss')"
    >✕</button>
  </div>
</template>

<script setup>
/**
 * The floating message of `composables/useNotification.js`. How high it sits is
 * the host's choice, because it depends on what is in that corner of the page:
 * pass the `bottom-*` class.
 */
defineProps({
  notification: { type: Object, default: null },
})
defineEmits(['dismiss'])
</script>
