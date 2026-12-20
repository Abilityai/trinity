<template>
  <!-- ADDON-001 — the actions an add-on declares. A `danger` action asks for
       its confirm text to be typed; the backend refuses it without that text
       too, so the dialog is a courtesy, not the gate (principle 19). -->
  <div data-testid="addon-actions">
    <ul class="divide-y divide-gray-200 dark:divide-gray-750">
      <li v-for="a in actions" :key="a.id" class="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0">
        <div class="min-w-0">
          <p class="text-sm font-medium text-gray-900 dark:text-gray-100">{{ a.label }}</p>
          <p v-if="a.description" class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{{ a.description }}</p>
          <p
            v-if="results[a.id]"
            class="mt-1 text-xs"
            :class="results[a.id].ok ? 'text-status-success-700 dark:text-status-success-400' : 'text-status-danger-700 dark:text-status-danger-400'"
            role="status"
            :data-testid="`addon-action-result-${a.id}`"
          >{{ results[a.id].text }}</p>
        </div>
        <BaseButton
          :variant="a.danger ? 'danger' : 'secondary'"
          size="sm"
          :loading="busy === a.id"
          loading-label="Running…"
          :disabled="busy !== null && busy !== a.id"
          :data-testid="`addon-action-${a.id}`"
          @click="start(a)"
        >{{ a.label }}</BaseButton>
      </li>
    </ul>

    <BaseModal
      v-model="confirmOpen"
      :labelledby="`addon-confirm-title-${addonId}`"
      panel-class="relative w-full max-w-md rounded-lg bg-white p-6 shadow-xl dark:bg-gray-800"
    >
      <form v-if="pending" @submit.prevent="confirmRun">
        <h3 :id="`addon-confirm-title-${addonId}`" class="text-lg font-semibold text-gray-900 dark:text-gray-100">{{ pending.label }}?</h3>
        <p class="mt-2 text-sm text-gray-600 dark:text-gray-300">
          {{ pending.description || 'This action changes how the add-on behaves right away.' }}
        </p>
        <div class="mt-4">
          <BaseInput
            :id="`addon-confirm-input-${addonId}`"
            v-model="typed"
            :label="`Type ${pending.confirm_text} to confirm`"
            data-testid="addon-confirm-input"
          />
        </div>
        <div class="mt-6 flex justify-end gap-3">
          <BaseButton ref="cancelBtn" variant="secondary" data-destructive @click="confirmOpen = false">Cancel</BaseButton>
          <BaseButton
            type="submit"
            variant="danger"
            :disabled="typed !== pending.confirm_text"
            data-testid="addon-confirm-run"
          >{{ pending.label }}</BaseButton>
        </div>
      </form>
    </BaseModal>
  </div>
</template>

<script setup>
import { reactive, ref } from 'vue'
import BaseButton from '../base/BaseButton.vue'
import BaseInput from '../base/BaseInput.vue'
import BaseModal from '../base/BaseModal.vue'
import { useAddonsStore } from '../../stores/addons'

const props = defineProps({
  addonId: { type: String, required: true },
  actions: { type: Array, default: () => [] },
})

const store = useAddonsStore()
const busy = ref(null)
const results = reactive({})
const confirmOpen = ref(false)
const pending = ref(null)
const typed = ref('')

function start(action) {
  results[action.id] = null
  if (action.danger) {
    pending.value = action
    typed.value = ''
    confirmOpen.value = true
    return
  }
  run(action, null)
}

function confirmRun() {
  const a = pending.value
  if (!a || typed.value !== a.confirm_text) return
  confirmOpen.value = false
  run(a, typed.value)
}

async function run(action, confirm) {
  busy.value = action.id
  try {
    const r = await store.runAction(props.addonId, action.id, confirm)
    results[action.id] = {
      ok: r?.ok !== false,
      text: r?.message || (r?.ok === false ? 'The add-on reported that it did not complete.' : 'Done.'),
    }
  } catch (e) {
    results[action.id] = { ok: false, text: e.message }
  } finally {
    busy.value = null
  }
}
</script>
