<template>
  <!--
    #4962 — the platform-alert re-notify window. Hours an open platform alert
    must keep recurring before agents subscribed to it hear about it again
    (agent.alert.persisting), and again after each further multiple; 0 turns it
    off. Read and written through the admin-gated ops-config endpoint, beside
    the operator-queue aging bound, on the BaseInput primitive.
  -->
  <div class="flex items-start justify-between gap-4 pt-4 mt-4 border-t border-gray-200 dark:border-gray-700" data-testid="alert-renotify-setting">
    <div class="flex-1 min-w-0">
      <BaseInput
        id="alert-renotify-hours"
        v-model="draft"
        type="number"
        label="Re-notify subscribers about a recurring alert (hours)"
        help="While a platform alert stays open and keeps recurring, agents subscribed to it are told again after this many hours, and again after each further multiple. 0 turns it off."
        :error="error"
        :disabled="saving || !loaded"
        min="0"
        max="8760"
        step="1"
        inputmode="numeric"
        data-testid="alert-renotify-hours"
        @change="save"
      />
    </div>
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import api from '../../api'
import BaseInput from '../base/BaseInput.vue'
import { readOpsInt, opsIntValue } from '../../utils/opsSettings'

const OPS_KEY = 'platform_alert_renotify_hours'
const DEFAULT_HOURS = 6

const draft = ref(String(DEFAULT_HOURS))
const loaded = ref(false)
const saving = ref(false)
const error = ref('')

async function load() {
  try {
    const { data } = await api.get('/api/settings/ops/config')
    draft.value = String(readOpsInt(data, OPS_KEY, DEFAULT_HOURS))
  } catch (e) {
    error.value = 'Could not load the current value; showing the default.'
  } finally {
    loaded.value = true
  }
}

async function save() {
  saving.value = true
  error.value = ''
  try {
    await api.put('/api/settings/ops/config', { settings: { [OPS_KEY]: opsIntValue(draft.value) } })
    draft.value = opsIntValue(draft.value)
  } catch (e) {
    const detail = e?.response?.data?.detail
    error.value = (detail && typeof detail === 'object' ? detail.message : detail)
      || 'Could not save. Enter a whole number of hours between 0 and 8760 (0 turns it off).'
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>
