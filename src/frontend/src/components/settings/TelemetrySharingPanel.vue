<template>
  <div class="bg-white dark:bg-gray-800 shadow dark:shadow-gray-900 rounded-lg">
    <div class="px-6 py-4 border-b border-gray-200 dark:border-gray-700">
      <h2 class="text-lg font-medium text-gray-900 dark:text-white">{{ t('settings.usageSharing.title') }}</h2>
      <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
        {{ t('settings.usageSharing.introBefore') }}<span class="font-medium">{{ t('settings.usageSharing.introEmphasis') }}</span>{{ t('settings.usageSharing.introAfter') }}
      </p>
    </div>

    <div class="p-6 space-y-5">
      <div v-if="store.error" class="text-sm text-status-danger-600 dark:text-status-danger-400">
        {{ store.error }}
      </div>

      <!-- Hard-disabled by config -->
      <div
        v-if="store.status.hard_disabled"
        class="rounded-md border border-status-warning-100 dark:border-status-warning-500/30 bg-status-warning-100/60 dark:bg-status-warning-500/16 px-4 py-3 text-sm text-status-warning-700 dark:text-status-warning-300"
      >
        {{ t('settings.usageSharing.hardDisabled', { flags: 'TELEMETRY_SHARING_ENABLED=false / DO_NOT_TRACK' }) }}
      </div>

      <!-- Toggle -->
      <div class="flex items-start justify-between gap-4">
        <div>
          <p class="text-sm font-medium text-gray-900 dark:text-gray-100">{{ t('settings.usageSharing.shareAnonymous') }}</p>
          <p class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
            <template v-if="store.status.enabled">
              {{ t('settings.usageSharing.onSince', { when: fmt(store.status.consent_at) }) }}
              <template v-if="store.status.last_shared_at">{{ t('settings.usageSharing.lastDelivered', { when: fmt(store.status.last_shared_at), receiver: receiverLabel(store.status.last_shared_host) }) }}</template>
              <template v-else>{{ t('settings.usageSharing.nothingDelivered') }}</template>
            </template>
            <template v-else>{{ t('settings.usageSharing.currentlyOff') }}</template>
          </p>
        </div>
        <button
          type="button"
          :disabled="store.saving || store.status.hard_disabled"
          @click="toggle"
          :class="[
            'relative inline-flex h-6 w-11 flex-shrink-0 rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-action-primary-500 focus:ring-offset-2 dark:focus:ring-offset-gray-800 disabled:opacity-40',
            store.status.enabled ? 'bg-action-primary-600' : 'bg-gray-300 dark:bg-gray-600',
          ]"
          role="switch"
          :aria-checked="store.status.enabled"
        >
          <span
            :class="['inline-block h-5 w-5 transform rounded-full bg-white transition-transform mt-0.5',
                     store.status.enabled ? 'translate-x-5' : 'translate-x-0.5']"
          ></span>
        </button>
      </div>

      <!-- What the health report to your assistant holds (trinity-enterprise#1428) -->
      <WatchReportNote />

      <!-- Backfill selection (only meaningful when turning on) -->
      <div v-if="!store.status.enabled && !store.status.hard_disabled" class="flex items-center gap-2 text-sm">
        <label class="text-gray-600 dark:text-gray-300">{{ t('settings.usageSharing.backfillPrefix') }}</label>
        <select v-model.number="backfillDays" class="text-sm rounded-md border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-gray-100">
          <option :value="7">{{ t('settings.usageSharing.days', { count: 7 }) }}</option>
          <option :value="30">{{ t('settings.usageSharing.days', { count: 30 }) }}</option>
          <option :value="90">{{ t('settings.usageSharing.days', { count: 90 }) }}</option>
          <option :value="0">{{ t('settings.usageSharing.noHistory') }}</option>
        </select>
        <span class="text-gray-600 dark:text-gray-300">{{ t('settings.usageSharing.backfillSuffix') }}</span>
      </div>

      <!-- Share identity (ent#437) -->
      <div class="text-xs text-gray-500 dark:text-gray-400">
        <span class="font-medium text-gray-700 dark:text-gray-300">{{ t('settings.usageSharing.shareId') }}</span>
        <code v-if="store.status.sharing_id" class="ml-1 rounded bg-gray-100 dark:bg-gray-750 px-1 py-0.5 text-gray-700 dark:text-gray-300">{{ store.status.sharing_id }}</code>
        <span v-else class="ml-1">{{ t('settings.usageSharing.shareIdNone') }}</span>
        <span class="block mt-0.5">
          {{ t('settings.usageSharing.shareIdNote') }}
        </span>
      </div>

      <!-- What's shared / inspectable preview -->
      <details class="rounded-md border border-gray-200 dark:border-gray-700">
        <summary class="cursor-pointer px-4 py-2 text-sm font-medium text-gray-700 dark:text-gray-300">
          {{ t('settings.usageSharing.inspectSummary') }}
        </summary>
        <div class="px-4 pb-4 pt-1">
          <p class="text-xs text-gray-500 dark:text-gray-400 mb-2">
            {{ t('settings.usageSharing.inspectBody') }}
          </p>
          <pre class="max-h-72 overflow-auto rounded bg-gray-50 dark:bg-gray-900 p-3 text-xs text-gray-700 dark:text-gray-300"><code>{{ prettyPreview }}</code></pre>
        </div>
      </details>

      <!-- Recent sends (ent#437) — inspect AFTER the fact -->
      <div>
        <p class="text-sm font-medium text-gray-900 dark:text-gray-100">{{ t('settings.usageSharing.recentSends') }}</p>
        <p class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{{ receiverLine }}</p>
        <p
          v-if="!store.status.recent_sends.length"
          class="mt-2 text-xs text-gray-500 dark:text-gray-400"
        >
          {{ t('settings.usageSharing.nothingSent', { limit: RECENT_LIMIT }) }}
        </p>
        <ul v-else class="mt-2 divide-y divide-gray-200 dark:divide-gray-750 rounded-md border border-gray-200 dark:border-gray-750">
          <li v-for="(send, i) in store.status.recent_sends" :key="i" class="px-3 py-2 text-xs">
            <details>
              <summary class="cursor-pointer flex flex-wrap items-center gap-2 text-gray-700 dark:text-gray-300">
                <BaseBadge :variant="send.ok ? 'success' : 'warning'" dot>{{ send.ok ? t('settings.usageSharing.delivered') : t('settings.usageSharing.notDelivered') }}</BaseBadge>
                <span class="tabular-nums" :title="send.sent_at">{{ fmt(send.sent_at) }}</span>
                <span class="text-gray-500 dark:text-gray-400">
                  {{ send.backfill ? t('settings.usageSharing.backfill') : t('settings.usageSharing.heartbeat') }} · {{ t('settings.usageSharing.windowTo', { days: send.window_days, receiver: receiverLabel(send.host) }) }}
                  <template v-if="send.http_status"> · HTTP {{ send.http_status }}</template>
                  <template v-else-if="send.error"> · {{ send.error }}</template>
                </span>
              </summary>
              <pre class="mt-2 max-h-56 overflow-auto rounded bg-gray-50 dark:bg-gray-900 p-2 text-gray-700 dark:text-gray-300"><code>{{ payloadText(send) }}</code></pre>
            </details>
          </li>
        </ul>
      </div>

      <p class="text-xs text-gray-500 dark:text-gray-400">
        {{ t('settings.usageSharing.reversible') }}
        <a href="https://github.com/abilityai/trinity/blob/main/docs/PRODUCT_EVENTS.md" target="_blank" rel="noopener" class="underline">{{ t('settings.usageSharing.schemaLink') }}</a>.
      </p>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useI18n } from '../../i18n'
import { useTelemetrySharingStore } from '../../stores/telemetrySharing'
import BaseBadge from '../base/BaseBadge.vue'
import WatchReportNote from './WatchReportNote.vue'
import { receiverCopy, receiverLabel } from '../onboarding/telemetryConsent'

const RECENT_LIMIT = 5

const { t } = useI18n()
const store = useTelemetrySharingStore()
const backfillDays = ref(30)

const prettyPreview = computed(() =>
  store.payloadPreview ? JSON.stringify(store.payloadPreview, null, 2) : t('settings.usageSharing.previewEmpty')
)

// #2571: the line is decided from what the newest attempt RECORDED (its origin),
// never from the address configured now — those differ after a test against a
// local sink, and that is exactly when the old sentence lied. Every value here
// is the backend's verdict; the panel only renders.
const receiverLine = computed(() =>
  receiverCopy(store.status.receiver_hint, {
    host: store.status.receiver_host,
    configuredHost: store.status.configured_host,
    mismatch: store.status.receiver_mismatch,
    enabled: store.status.enabled,
  })
)

function pretty(obj) {
  try { return JSON.stringify(obj, null, 2) } catch { return String(obj) }
}

// #2618: an attempt that failed BEFORE a payload was built (a settings read, the
// share-id claim, the aggregate build) is logged with `payload: null`. The
// disclosure must say so rather than open onto the word "null".
function payloadText(send) {
  if (send.payload) return pretty(send.payload)
  return t('settings.usageSharing.noPayload', { error: send.error ? ` (${send.error})` : '' })
}

function fmt(iso) {
  if (!iso) return '—'
  try { return new Date(iso).toLocaleString() } catch { return iso }
}

async function toggle() {
  const enabling = !store.status.enabled
  const ok = await store.setConsent(enabling, enabling ? backfillDays.value : null)
  if (ok) store.load({ preview: true, force: true })
}

onMounted(() => {
  store.load({ preview: true })
})
</script>
