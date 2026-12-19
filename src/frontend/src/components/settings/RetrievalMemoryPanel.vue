<template>
  <!--
    Retrieval memory (trinity-enterprise#1022, MEM-002) — the platform switch
    and its honest status. Off by default. The switch is a plain system setting
    (`trinity_memory_enabled`) written through the settings store; the status
    line comes from GET /api/settings/memory and says why memory cannot run
    when it cannot (no embedding model, no platform Anthropic key), rather
    than reporting an "on" that does nothing.
  -->
  <div class="bg-white dark:bg-gray-800 shadow dark:shadow-gray-900 rounded-lg" data-testid="retrieval-memory-panel">
    <div class="px-6 py-4 border-b border-gray-200 dark:border-gray-700">
      <h2 class="text-lg font-medium text-gray-900 dark:text-white">{{ t('settings.retrievalMemory.title') }}</h2>
      <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
        {{ t('settings.retrievalMemory.description') }}
      </p>
    </div>

    <div class="p-6 space-y-4">
      <div v-if="error" class="text-sm text-status-danger-600 dark:text-status-danger-400">{{ error }}</div>

      <div class="flex items-start justify-between gap-4">
        <div class="min-w-0">
          <p class="text-sm font-medium text-gray-900 dark:text-gray-100">{{ t('settings.retrievalMemory.remember') }}</p>
          <p class="mt-0.5 text-xs text-gray-500 dark:text-gray-400" data-testid="retrieval-memory-status">
            <template v-if="view.state === 'loading'">{{ t('settings.retrievalMemory.checking') }}</template>
            <template v-else-if="!status.enabled">
              {{ t('settings.retrievalMemory.off') }}
            </template>
            <template v-else-if="!status.available">
              {{ t('settings.retrievalMemory.unavailable', { reason: status.reason || t('settings.retrievalMemory.unavailableDefault') }) }}
            </template>
            <template v-else>
              {{ status.fact_count === 1 ? t('settings.retrievalMemory.onCount', { count: status.fact_count }) : t('settings.retrievalMemory.onCountPlural', { count: status.fact_count }) }}
              <template v-if="status.last_retained_at">{{ t('settings.retrievalMemory.lastCaptured', { when: fmt(status.last_retained_at) }) }}</template>
              <template v-else>{{ t('settings.retrievalMemory.nothingCaptured') }}</template>
              <template v-if="status.reason">{{ t('settings.retrievalMemory.reasonSuffix', { reason: status.reason }) }}</template>
            </template>
          </p>
        </div>
        <BaseToggle
          :model-value="!!status.enabled"
          :disabled="saving || view.state === 'loading'"
          :aria-label="t('settings.retrievalMemory.remember')"
          data-testid="retrieval-memory-toggle"
          @update:model-value="toggle"
        />
      </div>

      <!--
        trinity-enterprise#1027: which credential the backend's own model calls
        run on — memory extraction, conversation summaries, thread titles, the
        compatibility checks: one knob for the one door. Editable while
        the platform switch is off (the value is saved and applies once it is
        on). The status slot is always rendered at one line so changing the
        option never moves the row (principle 29).
      -->
      <div class="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between sm:gap-4" data-testid="retrieval-memory-extractor-row">
        <div class="min-w-0 sm:flex-1">
          <p class="text-sm font-medium text-gray-900 dark:text-gray-100">{{ t('settings.retrievalMemory.extractorTitle') }}</p>
          <p class="mt-0.5 text-[12.5px] text-gray-500 dark:text-gray-400">
            {{ t('settings.retrievalMemory.extractorBody') }}<template v-if="view.state !== 'loading' && !status.enabled">{{ t('settings.retrievalMemory.extractorSaved') }}</template>
          </p>
          <p class="mt-1 min-h-[18px] text-[12.5px]" :class="extractorStatus.warn ? 'text-status-warning-700 dark:text-status-warning-400' : 'text-gray-500 dark:text-gray-400'" data-testid="retrieval-memory-extractor-status">{{ extractorStatus.text }}</p>
          <InlineError
            v-if="extractorError"
            class="mt-2"
            :message="extractorError"
            @dismiss="extractorError = ''"
          />
        </div>
        <BaseSelect
          :model-value="status.credential_mode || 'auto'"
          :disabled="savingExtractor || view.state === 'loading'"
          size="sm"
          :aria-label="t('settings.retrievalMemory.extractorTitle')"
          data-testid="retrieval-memory-extractor"
          @update:model-value="setExtractor"
        >
          <option value="auto">{{ t('settings.retrievalMemory.optionAuto') }}</option>
          <option value="subscription">{{ t('settings.retrievalMemory.optionSubscription') }}</option>
          <option value="platform_key">{{ t('settings.retrievalMemory.optionPlatform') }}</option>
        </BaseSelect>
      </div>

      <p v-if="view.state !== 'loading' && status.enabled" class="text-xs text-gray-500 dark:text-gray-400">
        {{ t('settings.retrievalMemory.modelLine', { model: status.embedding_model, backend: status.backend, limit: status.daily_retain_limit }) }}
      </p>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { useI18n } from '../../i18n'
import api from '../../api'
import BaseToggle from '../base/BaseToggle.vue'
import BaseSelect from '../base/BaseSelect.vue'
import InlineError from '../InlineError.vue'
import { useSettingsStore } from '../../stores/settings'
import { viewState } from '../../utils/loadingState'

const { t } = useI18n()
const settingsStore = useSettingsStore()
const status = ref({ enabled: false, available: false, reason: null, fact_count: 0, credential_mode: 'auto', platform_key: false })
const loading = ref(false)
const hasLoaded = ref(false)
const saving = ref(false)
const savingExtractor = ref(false)
const error = ref('')
const extractorError = ref('')

// Honest status for the extractor choice (ent#1027): the one case that
// captures nothing is said in the warning tier; the slot is always one line.
const extractorStatus = computed(() => {
  if (view.value.state === 'loading') return { text: '', warn: false }
  const mode = status.value.credential_mode || 'auto'
  if (mode === 'platform_key' && !status.value.platform_key) return { text: t('settings.retrievalMemory.noPlatformKey'), warn: true }
  if (mode === 'subscription') return { text: t('settings.retrievalMemory.subscriptionOnly'), warn: false }
  if (mode === 'platform_key') return { text: t('settings.retrievalMemory.platformEvery'), warn: false }
  return { text: status.value.platform_key ? t('settings.retrievalMemory.autoWithKey') : t('settings.retrievalMemory.autoNoKey'), warn: false }
})
// Loading means "no data yet" (design-system p13/p14): a refresh after the
// toggle swaps values in place and never replaces the status with a spinner.
const view = computed(() => viewState({ loading: loading.value, hasLoaded: hasLoaded.value, error: error.value || null }))

function fmt(iso) {
  try { return new Date(iso).toLocaleString() } catch { return iso }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const { data } = await api.get('/api/settings/memory')
    status.value = data || status.value
    hasLoaded.value = true
  } catch (e) {
    error.value = t('settings.retrievalMemory.readFailed')
  } finally {
    loading.value = false
  }
}

async function toggle(next) {
  saving.value = true
  error.value = ''
  try {
    await settingsStore.updateSetting('trinity_memory_enabled', next ? 'true' : 'false')
    await load()
  } catch (e) {
    error.value = t('settings.retrievalMemory.toggleFailed')
  } finally {
    saving.value = false
  }
}

async function setExtractor(value) {
  savingExtractor.value = true
  extractorError.value = ''
  try {
    await settingsStore.updateSetting('trinity_model_credential', value)
    await load()
  } catch (e) {
    extractorError.value = t('settings.retrievalMemory.extractorFailed')
    await load()
  } finally {
    savingExtractor.value = false
  }
}

onMounted(load)
</script>
