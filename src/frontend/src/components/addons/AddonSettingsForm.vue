<template>
  <!-- ADDON-001 — an add-on's settings, rendered from the schema its manifest
       declares. The draft opens pre-filled with what the add-on reports
       (principle 3); each field is pre-checked the way the backend will check it
       (principle 17); the backend validates again before forwarding. -->
  <div :data-testid="`addon-settings-${addonId}`">
    <div v-if="!entry.hasLoaded && !entry.error" aria-busy="true" class="space-y-4" data-testid="addon-settings-loading">
      <span class="sr-only">Loading settings…</span>
      <div v-for="n in 3" :key="n" aria-hidden="true">
        <div class="h-3 w-24 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
        <div class="mt-2 h-9 w-full rounded-md bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
      </div>
    </div>

    <LoadFailed
      v-else-if="entry.error && !entry.data"
      dense
      title="Couldn't load settings"
      message="Trinity could not read this add-on's settings. The add-on may be stopped."
      :detail="entry.error"
      @retry="store.fetchSettings(addonId)"
    />

    <form v-else class="space-y-5" novalidate @submit.prevent="save">
      <div v-for="f in fields" :key="f.key" :data-testid="`addon-field-${f.key}`">
        <div v-if="f.control === 'toggle'" class="flex items-start justify-between gap-4">
          <div class="min-w-0">
            <p class="text-sm font-medium text-gray-700 dark:text-gray-300">{{ f.label }}</p>
            <p v-if="f.help" class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{{ f.help }}</p>
          </div>
          <BaseToggle
            :model-value="draft[f.key] === true"
            :aria-label="f.label"
            :disabled="f.readOnly || entry.saving"
            @update:model-value="(v) => set(f, v)"
          />
        </div>
        <BaseSelect
          v-else-if="f.control === 'select'"
          :id="`addon-${addonId}-${f.key}`"
          :model-value="draft[f.key]"
          :label="f.label"
          :help="f.help"
          :error="errors[f.key]"
          :disabled="f.readOnly || entry.saving"
          @update:model-value="(v) => set(f, v)"
        >
          <option v-for="o in f.options" :key="o" :value="o">{{ o }}</option>
        </BaseSelect>
        <BaseInput
          v-else
          :id="`addon-${addonId}-${f.key}`"
          :model-value="draft[f.key]"
          :type="f.control === 'number' ? 'number' : 'text'"
          :label="f.label"
          :help="fieldHelp(f)"
          :error="errors[f.key]"
          :disabled="f.readOnly || entry.saving"
          @update:model-value="(v) => set(f, v)"
        />
      </div>

      <div class="flex flex-wrap items-center gap-3 pt-1">
        <BaseButton
          type="submit"
          :disabled="!dirty || hasErrors"
          :loading="entry.saving"
          loading-label="Saving…"
          data-testid="addon-settings-save"
        >Save settings</BaseButton>
        <BaseButton v-if="dirty && !entry.saving" variant="ghost" @click="discard">Discard changes</BaseButton>
        <p
          v-if="savedNote"
          class="text-sm text-status-success-700 dark:text-status-success-400"
          role="status"
          data-testid="addon-settings-saved"
        >{{ savedNote }}</p>
        <p
          v-else-if="entry.data?.note"
          class="text-sm text-gray-600 dark:text-gray-300"
          data-testid="addon-settings-note"
        >{{ entry.data.note }}</p>
      </div>
      <InlineError :message="entry.saveError ? 'The add-on did not save these settings.' : ''" :detail="entry.saveError" @dismiss="dismissError" />
    </form>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import BaseButton from '../base/BaseButton.vue'
import BaseInput from '../base/BaseInput.vue'
import BaseSelect from '../base/BaseSelect.vue'
import BaseToggle from '../base/BaseToggle.vue'
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import { useAddonsStore } from '../../stores/addons'
import { changedValues, coerce, fieldError, formFields, initialDraft } from '../../utils/addons'

const props = defineProps({ addonId: { type: String, required: true } })

const store = useAddonsStore()
const entry = computed(() => store.settings[props.addonId] || {})
const fields = computed(() => formFields(entry.value.data?.schema))
const values = computed(() => entry.value.data?.values || {})

const draft = reactive({})
// What the form opened with. A change is measured against this, not against
// the add-on's raw values, so a field the add-on did not report (and the admin
// did not touch) is neither sent nor blocks saving the others.
const baseline = ref({})
const savedNote = ref('')

function reset() {
  for (const k of Object.keys(draft)) delete draft[k]
  baseline.value = initialDraft(fields.value, values.value)
  Object.assign(draft, baseline.value)
}
// Re-seed when the add-on's answer changes (first load, after a save).
watch(() => entry.value.data, reset, { immediate: true })

const changes = computed(() => changedValues(fields.value, baseline.value, draft))
const errors = computed(() => {
  const out = {}
  for (const f of fields.value) {
    if (!(f.key in changes.value)) continue
    const e = fieldError(f, draft[f.key])
    if (e) out[f.key] = e
  }
  return out
})
const hasErrors = computed(() => Object.keys(errors.value).length > 0)
const dirty = computed(() => Object.keys(changes.value).length > 0)

function fieldHelp(f) {
  const range = f.control === 'number' && (f.min !== null || f.max !== null)
    ? `Allowed: ${f.min ?? '…'}–${f.max ?? '…'}.`
    : ''
  return [f.help, range, f.readOnly ? 'Read-only.' : ''].filter(Boolean).join(' ')
}

function set(f, raw) {
  savedNote.value = ''
  draft[f.key] = coerce(f, raw)
}

function discard() {
  reset()
}

function dismissError() {
  if (store.settings[props.addonId]) store.settings[props.addonId].saveError = ''
}

async function save() {
  if (!dirty.value || hasErrors.value) return
  const n = Object.keys(changes.value).length
  const ok = await store.saveSettings(props.addonId, { ...changes.value })
  if (ok) savedNote.value = `Saved ${n} setting${n === 1 ? '' : 's'}.` + (entry.value.data?.note ? ` ${entry.value.data.note}` : '')
}

onMounted(() => {
  store.fetchSettings(props.addonId)
})
</script>
