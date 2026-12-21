<template>
  <!-- Health reports to your assistant (trinity-enterprise#1428): shown only when the instance offers them -->
  <div v-if="watch.report" class="space-y-2" data-testid="watch-report-line">
    <p class="text-xs text-gray-500 dark:text-gray-400">
      <template v-if="watch.report.sending === true">
        {{ t('settings.usageSharing.watchSending', { receiver }) }}
      </template>
      <template v-else-if="watch.report.sending === false">
        {{ t('settings.usageSharing.watchNotSending', { receiver }) }}
      </template>
      <!-- "unknown" (or no answer): the instance has not heard from the gateway, so claim neither -->
      <template v-else>
        {{ t('settings.usageSharing.watchUnknown', { receiver }) }}
      </template>
      {{ t('settings.usageSharing.watchContents') }}
    </p>
    <details class="rounded-md border border-gray-200 dark:border-gray-750" data-testid="watch-report-contents">
      <summary class="cursor-pointer px-4 py-2 text-sm font-medium text-gray-600 dark:text-gray-300">
        {{ t('settings.usageSharing.watchShow') }}
      </summary>
      <div class="px-4 pb-4 pt-1">
        <pre class="max-h-72 overflow-auto rounded bg-gray-50 dark:bg-gray-900 p-3 text-xs text-gray-600 dark:text-gray-300"><code>{{ reportText }}</code></pre>
      </div>
    </details>
  </div>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import { useI18n } from '../../i18n'
import { useAssistantWatchStore } from '../../stores/assistantWatch'
import { receiverLabel } from '../onboarding/telemetryConsent'

const { t } = useI18n()
const watch = useAssistantWatchStore()
// Named as the usage-sharing line names its receiver: the origin, or "an unknown receiver".
const receiver = computed(() => receiverLabel(watch.report?.receiver))
// Built by the instance, not sent: exactly what a report would hold now.
const reportText = computed(() => {
  const report = watch.report?.report
  return report ? JSON.stringify(report, null, 2) : t('settings.usageSharing.watchUnbuilt')
})

onMounted(() => { watch.loadReport() })
</script>
