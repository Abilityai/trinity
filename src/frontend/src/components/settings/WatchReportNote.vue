<template>
  <!-- Health reports to your assistant (trinity-enterprise#1428): shown only when the instance offers them -->
  <div v-if="watch.report" class="space-y-2" data-testid="watch-report-line">
    <p class="text-xs text-gray-500 dark:text-gray-400">
      Health reports to your assistant continue when usage sharing is off. They hold
      states and counts only: no conversation text, file content or secret values.
      Setting <code class="text-xs">DO_NOT_TRACK</code> on this instance stops them.
    </p>
    <details class="rounded-md border border-gray-200 dark:border-gray-750" data-testid="watch-report-contents">
      <summary class="cursor-pointer px-4 py-2 text-sm font-medium text-gray-600 dark:text-gray-300">
        Show what the report contains
      </summary>
      <div class="px-4 pb-4 pt-1">
        <pre class="max-h-72 overflow-auto rounded bg-gray-50 dark:bg-gray-900 p-3 text-xs text-gray-600 dark:text-gray-300"><code>{{ reportText }}</code></pre>
      </div>
    </details>
  </div>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import { useAssistantWatchStore } from '../../stores/assistantWatch'

const watch = useAssistantWatchStore()
// Built by the instance, not sent: exactly what a report would hold now.
const reportText = computed(() => JSON.stringify(watch.report?.report ?? null, null, 2))

onMounted(() => { watch.loadReport() })
</script>
