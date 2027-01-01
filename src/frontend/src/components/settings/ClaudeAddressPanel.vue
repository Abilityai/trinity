<template>
  <!-- trinity-enterprise#1753: rendered by Settings only where the sign-in
       module is part of this build, for an administrator. -->
  <BaseCard data-testid="claude-address-panel">
    <InlineError
      v-if="store.loadError"
      message="The address couldn't be read."
      retryable
      @retry="load"
    />
    <form v-else @submit.prevent="save">
      <BaseInput
        v-model="typed"
        type="url"
        label="Address for Claude connectors (optional)"
        help="Fill this in if claude.ai reaches Trinity through a different address, such as a tunnel. It must start with https:// and end with /mcp."
        placeholder="https://your-tunnel.example.com/mcp"
        :error="error"
        :disabled="!store.hasLoaded || busy"
        @update:model-value="saved = false; error = ''"
      />
      <div class="mt-3 flex items-center gap-3">
        <BaseButton type="submit" :disabled="!changed || busy" :loading="busy" loading-label="Saving…">Save</BaseButton>
        <BaseButton v-if="store.address" variant="secondary" :disabled="busy" @click="clear">Clear</BaseButton>
        <span v-if="saved" class="text-sm text-status-success-700 dark:text-status-success-400" role="status">Saved.</span>
      </div>
    </form>
  </BaseCard>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import BaseButton from '../base/BaseButton.vue'
import BaseCard from '../base/BaseCard.vue'
import BaseInput from '../base/BaseInput.vue'
import InlineError from '../InlineError.vue'
import { useMcpSignInStore } from '../../stores/mcpSignIn'

const store = useMcpSignInStore()
const typed = ref('')
const busy = ref(false)
const saved = ref(false)
const error = ref('')

const changed = computed(() => typed.value.trim() !== '' && typed.value.trim() !== (store.address || ''))

async function load() {
  await store.fetchAddress()
  typed.value = store.address || ''
}

async function run(change) {
  busy.value = true
  error.value = ''
  saved.value = false
  try {
    await change()
    typed.value = store.address || ''
    saved.value = true
  } catch (e) {
    const detail = e?.response?.data?.detail
    error.value = typeof detail === 'string' ? detail : "The address couldn't be saved. Try again."
  } finally {
    busy.value = false
  }
}

const save = () => changed.value && run(() => store.saveAddress(typed.value.trim()))
const clear = () => run(() => store.clearAddress())

onMounted(load)
</script>
