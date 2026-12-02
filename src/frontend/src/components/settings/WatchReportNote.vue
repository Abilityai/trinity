<template>
  <!-- Health reports to your assistant (trinity-enterprise#1428): shown only when the instance offers them -->
  <div v-if="watch.report" class="space-y-2" data-testid="watch-report-line">
    <p class="text-xs text-gray-500 dark:text-gray-400">
      <template v-if="watch.report.sending === true">
        Health reports to your assistant are sent to {{ receiver }} and continue when usage sharing is off.
      </template>
      <template v-else-if="watch.report.sending === false">
        Health reports to your assistant are not being sent now. If your assistant turns them on, they
        go to {{ receiver }}, whether usage sharing is on or off.
      </template>
      <!-- "unknown" (or no answer): the instance has not heard from the gateway, so claim neither -->
      <template v-else>
        Trinity can't tell right now whether health reports to your assistant are being sent. If they are,
        they go to {{ receiver }}, whether usage sharing is on or off.
      </template>
      They hold states, counts, the names of your agents and the IDs of their schedules: no conversation
      text, file content or secret values.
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
import { receiverLabel } from '../onboarding/telemetryConsent'

const watch = useAssistantWatchStore()
// Named as the usage-sharing line names its receiver: the origin, or "an unknown receiver".
const receiver = computed(() => receiverLabel(watch.report?.receiver))
// Built by the instance, not sent: exactly what a report would hold now.
const reportText = computed(() => {
  const report = watch.report?.report
  return report ? JSON.stringify(report, null, 2) : 'The report could not be built just now.'
})

onMounted(() => { watch.loadReport() })
</script>
