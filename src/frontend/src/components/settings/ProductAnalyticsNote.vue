<template>
  <!-- Product analytics (trinity-enterprise#1872). Every word here is served by
       the private module as it came (no trim, no rewrite, never HTML): a person
       who needs consent gets a switch with the served label and on/off line;
       everyone else gets the served note; nothing served → nothing rendered. -->
  <div v-if="mode === 'switch'" class="flex flex-col gap-1" data-testid="product-analytics-consent">
    <div class="flex items-start gap-2.5">
      <BaseToggle
        :model-value="checked"
        :aria-label="text.switch"
        :disabled="busy"
        @update:model-value="choose"
      />
      <span class="whitespace-pre-wrap text-[13.5px] text-gray-900 dark:text-gray-100" data-testid="product-analytics-switch-label">{{ text.switch }}</span>
    </div>
    <p v-if="line" class="whitespace-pre-wrap text-xs text-gray-600 dark:text-gray-300" data-testid="product-analytics-switch-line">{{ line }}</p>
    <p v-if="error" class="text-xs text-status-danger-600 dark:text-status-danger-400" role="alert" data-testid="product-analytics-error">{{ error }}</p>
  </div>
  <p v-else-if="mode === 'note'" class="whitespace-pre-wrap text-xs text-gray-600 dark:text-gray-300" data-testid="product-analytics-note">{{ text.note }}</p>
</template>

<script setup>
import { computed, ref } from 'vue'
import BaseToggle from '../base/BaseToggle.vue'
import { useProductAnalyticsStore } from '../../stores/productAnalytics'

// The app's existing generic line for a setting that was not saved; no new
// sentence about analytics is written here (ruling: the words are served).
const NOT_SAVED = 'Could not save the setting.'

const analytics = useProductAnalyticsStore()
const busy = ref(false)
const error = ref('')
// A withdrawal the server could not record stays off here (it was stopped locally).
const heldOff = ref(false)

const served = (v) => (typeof v === 'string' && v.length > 0 ? v : '')
const text = computed(() => {
  const t = analytics.consent?.text || {}
  return { switch: served(t.switch), on: served(t.on), off: served(t.off), note: served(t.note) }
})

const mode = computed(() => {
  if (!analytics.offered || !analytics.consent) return ''
  if (analytics.consent.required === true) return text.value.switch ? 'switch' : ''
  return text.value.note ? 'note' : ''
})

const checked = computed(() => !heldOff.value && analytics.consent?.state === 'agreed')
const line = computed(() => (checked.value ? text.value.on : text.value.off))

async function choose(agreed) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const result = await analytics.decide(agreed)
    if (result?.ok) {
      heldOff.value = false
    } else if (result?.status === 409) {
      // The text changed: the store has read it again; the switch shows what is recorded.
      heldOff.value = false
    } else {
      heldOff.value = !agreed
      error.value = NOT_SAVED
    }
  } finally {
    busy.value = false
  }
}
</script>
