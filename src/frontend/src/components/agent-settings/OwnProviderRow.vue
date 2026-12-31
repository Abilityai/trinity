<template>
  <!--
    Settings › General › Model and funding › Your own model provider
    (trinity-enterprise#1385). OpenCode agents only, owner or admin only.

    The one place to say "this agent uses my own provider": an agent's `.env`
    cannot set a provider's address, because the agent can write that file.
    The address reaches the agent's container when the agent is next started
    from stopped, so a save reports a pending restart like the GitHub token.
  -->
  <SettingRow
    label="Your own model provider"
    hint="An OpenAI-compatible endpoint of yours, such as LM Studio or Ollama. The agent's .env can't set this, because the agent can write that file."
    testid="general-own-provider"
  >
    <template #value>
      <span v-if="state === 'loading'" class="block h-3 w-40 rounded bg-gray-200 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-busy="true"><span class="sr-only">Loading the agent's own provider…</span></span>
      <span v-else-if="state === 'failed'" class="text-[12.5px] text-gray-600 dark:text-gray-400">Couldn't read this agent's own provider.</span>
      <span v-else-if="!provider" class="text-sm text-gray-600 dark:text-gray-400" data-testid="own-provider-none">None</span>
      <span
        v-else
        class="min-w-0 max-w-full truncate font-mono text-[12.5px] text-gray-900 dark:text-gray-100"
        :title="`${provider.id} → ${provider.base_url}`"
        data-testid="own-provider-value"
      >{{ provider.id }} → {{ provider.base_url }}</span>
    </template>
    <template #action>
      <span v-if="state === 'loaded' && !editing" class="flex items-center gap-2">
        <BaseButton variant="secondary" size="sm" data-testid="own-provider-edit" @click="startEdit">{{ provider ? 'Change' : 'Set' }}</BaseButton>
        <BaseButton v-if="provider" variant="ghost" size="sm" :disabled="busy" data-testid="own-provider-remove" @click="confirmRemove = true">Remove</BaseButton>
      </span>
      <BaseButton v-if="state === 'failed'" variant="ghost" size="sm" @click="load">Try again</BaseButton>
    </template>
    <template v-if="editing || removeError" #editor>
      <form v-if="editing" class="space-y-3" data-testid="own-provider-form" @submit.prevent="save">
        <div class="grid gap-3 sm:grid-cols-[minmax(0,12rem)_minmax(0,1fr)]">
          <BaseInput
            v-model="draft.id"
            label="Provider name"
            placeholder="lmstudio"
            autocomplete="off"
            spellcheck="false"
            :error="errors.id"
            help="The part before / in the model id: lmstudio for lmstudio/qwen3."
            :disabled="busy"
            data-testid="own-provider-id"
          />
          <BaseInput
            v-model="draft.base_url"
            label="Address"
            placeholder="http://your-host:1234/v1"
            autocomplete="off"
            spellcheck="false"
            :error="errors.base_url"
            help="Where the agent's container reaches the endpoint. Not checked on save."
            :disabled="busy"
            data-testid="own-provider-url"
          />
        </div>
        <p class="text-[12.5px] text-gray-600 dark:text-gray-400">
          If the endpoint needs a key, add <code class="font-mono">{{ keyName }}</code> on the Credentials pane. The key is sent only to this address. The agent uses the address after its next stop and start.
        </p>
        <InlineError :message="errors.other" @dismiss="errors.other = ''" />
        <div class="flex gap-2">
          <BaseButton type="submit" size="sm" :disabled="!draft.id.trim() || !draft.base_url.trim()" :loading="busy" loading-label="Saving…" data-testid="own-provider-save">Save</BaseButton>
          <BaseButton variant="ghost" size="sm" :disabled="busy" @click="cancelEdit">Cancel</BaseButton>
        </div>
      </form>
      <InlineError v-else :message="removeError" @dismiss="removeError = ''" />
    </template>
  </SettingRow>

  <ConfirmDialog
    v-model:visible="confirmRemove"
    variant="warning"
    title="Remove this agent's own provider"
    :message="`After its next stop and start, the agent's turns on ${provider ? provider.id : 'this provider'}/… are refused until a provider is set again.`"
    confirm-text="Remove provider"
    cancel-text="Keep provider"
    @confirm="remove"
  />
</template>

<script setup>
import { ref, reactive, computed, watch, onMounted } from 'vue'
import { useAgentsStore } from '../../stores/agents'
import { useAgentRestartStore } from '../../stores/agentRestart'
import { apiErrorMessage } from '../../utils/apiError'
import SettingRow from './SettingRow.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseInput from '../base/BaseInput.vue'
import InlineError from '../InlineError.vue'
import ConfirmDialog from '../ConfirmDialog.vue'

const props = defineProps({
  agentName: { type: String, required: true },
  notify: { type: Function, default: null },
})

const agentsStore = useAgentsStore()
const restartStore = useAgentRestartStore()
const state = ref('loading')
const provider = ref(null)
const editing = ref(false)
const busy = ref(false)
const confirmRemove = ref(false)
const removeError = ref('')
const draft = reactive({ id: '', base_url: '' })
const errors = reactive({ id: '', base_url: '', other: '' })

const keyName = computed(() => {
  const id = (draft.id || '').trim()
  return `OPENCODE_PROVIDER_${id ? id.toUpperCase() : '<NAME>'}_API_KEY`
})

async function load() {
  // A refresh keeps what is on screen; only a first read shows the placeholder.
  if (!provider.value && state.value !== 'loaded') state.value = 'loading'
  try {
    const r = await agentsStore.getOpenCodeProvider(props.agentName)
    provider.value = r?.provider || null
    state.value = 'loaded'
  } catch {
    if (state.value !== 'loaded') state.value = 'failed'
  }
}

function clearErrors() {
  errors.id = ''
  errors.base_url = ''
  errors.other = ''
}

function startEdit() {
  draft.id = provider.value?.id || ''
  draft.base_url = provider.value?.base_url || ''
  clearErrors()
  editing.value = true
}

function cancelEdit() {
  if (busy.value) return
  editing.value = false
  clearErrors()
}

async function save() {
  busy.value = true
  clearErrors()
  try {
    const r = await agentsStore.setOpenCodeProvider(props.agentName, {
      id: draft.id.trim(),
      base_url: draft.base_url.trim(),
    })
    provider.value = r?.provider || null
    editing.value = false
    restartStore.report(props.agentName, 'own-provider', 'Model provider', !!r?.restart_required)
    props.notify?.(
      r?.restart_required
        ? 'Provider saved. Stop and start the agent for it to take effect.'
        : 'Provider saved. The agent uses it from its next start.',
      'success',
    )
  } catch (e) {
    const detail = e?.response?.data?.detail
    const message = apiErrorMessage(e, "The provider wasn't saved. Try again.")
    if (detail && (detail.field === 'id' || detail.field === 'base_url')) errors[detail.field] = message
    else errors.other = message
  } finally {
    busy.value = false
  }
}

async function remove() {
  busy.value = true
  removeError.value = ''
  try {
    const r = await agentsStore.clearOpenCodeProvider(props.agentName)
    provider.value = null
    restartStore.report(props.agentName, 'own-provider', 'Model provider', !!r?.restart_required)
    props.notify?.('Provider removed.', 'success')
  } catch (e) {
    removeError.value = apiErrorMessage(e, "The provider wasn't removed. Try again.")
  } finally {
    busy.value = false
  }
}

onMounted(load)
watch(() => props.agentName, () => {
  provider.value = null
  state.value = 'loading'
  editing.value = false
  load()
})
</script>
