<template>
  <!--
    Settings → Agents: the runtime a new agent gets when neither its template
    nor the person creating it names one (abilityai/trinity-enterprise#1383).
    Semantic tokens + gray neutrals only.
  -->
  <div class="bg-white dark:bg-gray-800 shadow dark:shadow-gray-900 rounded-lg" data-testid="default-runtime-panel">
    <div class="px-6 py-4 border-b border-gray-200 dark:border-gray-700">
      <h2 class="text-lg font-medium text-gray-900 dark:text-white">Default runtime for new agents</h2>
      <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
        Used when a new agent's template declares no runtime and the person creating it picks
        none. A template that declares its own runtime keeps it. Existing agents do not change.
      </p>
    </div>

    <div class="p-6 space-y-4">
      <div v-if="view.state === 'loading'" aria-busy="true">
        <span class="sr-only">Loading the runtimes…</span>
        <SkeletonLoader :count="2" height="2rem" gap="1rem" />
      </div>

      <LoadFailed
        v-else-if="view.state === 'failed'"
        dense
        title="Couldn't load the runtimes"
        :message="loadErrorText"
        @retry="store.fetchRuntimes()"
      />

      <template v-else>
        <form class="space-y-3" @submit.prevent="save">
          <BaseSelect
            id="default-runtime"
            v-model="chosen"
            label="Runtime"
            :disabled="saving"
            data-testid="default-runtime-select"
          >
            <option v-for="r in store.runtimes" :key="r.id" :value="r.id">{{ r.label }}</option>
          </BaseSelect>

          <!-- What the chosen runtime needs, and whether this instance has it. -->
          <div class="min-h-[60px] space-y-1 text-[12.5px]" role="status" data-testid="default-runtime-needs">
            <p class="text-gray-600 dark:text-gray-300">Needs: {{ chosenRow?.needs }}</p>
            <template v-if="chosenRow && !chosenRow.available">
              <p class="text-status-warning-700 dark:text-status-warning-300">
                <span aria-hidden="true">! </span>{{ chosenRow.reason }} {{ chosenRow.fix }}
              </p>
              <p class="text-status-warning-700 dark:text-status-warning-300">
                {{ chosenRow.refused_when_unavailable
                  ? 'With this as the default, creating an agent is refused until that is fixed.'
                  : 'Agents are still created, and say what is missing on their first turn.' }}
              </p>
            </template>
          </div>

          <BaseButton
            type="submit"
            variant="secondary"
            size="sm"
            :loading="saving"
            loading-label="Saving…"
            :disabled="chosen === store.defaultRuntime"
            data-testid="default-runtime-save"
          >
            Save default
          </BaseButton>
        </form>
        <InlineError :message="saveError" @dismiss="saveError = ''" />
      </template>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRuntimesStore } from '../../stores/runtimes'
import { apiErrorMessage } from '../../utils/apiError'
import { viewState } from '../../utils/loadingState'
import BaseButton from '../base/BaseButton.vue'
import BaseSelect from '../base/BaseSelect.vue'
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import SkeletonLoader from '../SkeletonLoader.vue'

const store = useRuntimesStore()
const view = computed(() => viewState({ hasLoaded: store.hasLoaded, error: store.loadError }))
const loadErrorText = computed(() => apiErrorMessage(store.loadError, 'The request failed.'))

const chosen = ref('')
const saving = ref(false)
const saveError = ref('')
const chosenRow = computed(() => store.byId(chosen.value))

// The saved default fills the select when it loads, and again after a save.
watch(() => store.defaultRuntime, (value) => { chosen.value = value }, { immediate: true })

onMounted(() => {
  // Always read on open: another admin, or the provider panel, may have changed it.
  store.fetchRuntimes()
})

async function save() {
  if (chosen.value === store.defaultRuntime) return
  saveError.value = ''
  saving.value = true
  try {
    await store.setDefaultRuntime(chosen.value)
  } catch (e) {
    saveError.value = apiErrorMessage(e, "Couldn't save the default runtime. Try again.")
  } finally {
    saving.value = false
  }
}
</script>
