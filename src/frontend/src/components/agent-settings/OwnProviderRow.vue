<template>
  <!--
    Settings › General › Model and funding › Your own model provider
    (trinity-enterprise#1385). OpenCode agents only, owner or admin only.

    The one place to say "this agent uses my own provider": an agent's `.env`
    cannot set a provider's address, because the agent can write that file.
    Or a provider built into OpenCode, and the account, project, region or
    instance to use there (trinity-enterprise#1914): the backend lists those
    providers and their fields (`builtin_providers`).
    A save reaches the agent's container when the agent is next started from
    stopped, so it reports a pending restart like the GitHub token.
  -->
  <SettingRow
    label="Your own model provider"
    hint="An OpenAI-compatible endpoint of yours, such as LM Studio or Ollama, or your account with a provider such as Azure or Amazon Bedrock. The agent's .env can't set this, because the agent can write that file."
    testid="general-own-provider"
  >
    <template #value>
      <span v-if="state === 'loading'" class="block h-3 w-40 rounded bg-gray-200 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-busy="true"><span class="sr-only">Loading the agent's own provider…</span></span>
      <span v-else-if="state === 'failed'" class="text-[12.5px] text-gray-600 dark:text-gray-400">Couldn't read this agent's own provider.</span>
      <span v-else-if="!provider" class="text-sm text-gray-600 dark:text-gray-400" data-testid="own-provider-none">None</span>
      <span
        v-else
        class="min-w-0 max-w-full break-words font-mono text-[12.5px] text-gray-900 dark:text-gray-100"
        data-testid="own-provider-value"
      >{{ summary }}</span>
    </template>
    <template #action>
      <span v-if="state === 'loaded' && !editing" class="flex items-center gap-2">
        <BaseButton variant="secondary" size="sm" data-testid="own-provider-edit" @click="startEdit">{{ provider ? 'Change' : 'Set' }}</BaseButton>
        <BaseButton v-if="provider" variant="ghost" size="sm" :disabled="busy" data-testid="own-provider-remove" @click="confirmRemove = true">Remove</BaseButton>
      </span>
      <BaseButton v-if="state === 'failed'" variant="ghost" size="sm" @click="load">Try again</BaseButton>
    </template>
    <template v-if="editing || removeError" #editor>
      <form v-if="editing" ref="formEl" class="space-y-3" data-testid="own-provider-form" @submit.prevent="save">
        <BaseSelect
          v-if="builtin.length"
          v-model="draft.kind"
          class="sm:max-w-xs"
          label="Kind of provider"
          :error="account ? errors.id : ''"
          :disabled="busy"
          data-testid="own-provider-kind"
        >
          <option value="">OpenAI-compatible endpoint</option>
          <option v-for="p in builtin" :key="p.id" :value="p.id">{{ p.label }}</option>
        </BaseSelect>
        <div v-if="account" class="grid gap-3 sm:grid-cols-2">
          <BaseInput
            v-for="f in account.fields"
            :key="`${account.id}-${f.name}`"
            v-model="draft.settings[f.name]"
            :label="f.required ? f.label : `${f.label} (optional)`"
            :placeholder="f.placeholder"
            autocomplete="off"
            spellcheck="false"
            :error="errors.settings[f.name]"
            :disabled="busy"
            :data-testid="`own-provider-field-${f.name}`"
          />
        </div>
        <div v-else class="grid gap-3 sm:grid-cols-[minmax(0,12rem)_minmax(0,1fr)]">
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
        <p v-if="account" class="break-words text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="own-provider-account-note">
          For an agent whose model starts with <code class="font-mono">{{ account.id }}/</code>. The provider's credentials stay on the Credentials pane: <template v-for="(part, i) in credentialParts" :key="i"><code v-if="part.isName" class="font-mono">{{ part.text }}</code><template v-else>{{ part.text }}</template></template>. The agent uses these values after its next stop and start.
        </p>
        <p v-else class="break-words text-[12.5px] text-gray-600 dark:text-gray-400">
          If the endpoint needs a key, add <code class="font-mono">{{ keyName }}</code> on the Credentials pane. The key is sent only to this address. The agent uses the address after its next stop and start.
        </p>
        <InlineError :message="errors.other" @dismiss="errors.other = ''" />
        <div class="flex gap-2">
          <BaseButton type="submit" size="sm" :disabled="!complete" :loading="busy" loading-label="Saving…" data-testid="own-provider-save">Save</BaseButton>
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
    :message="removeMessage"
    confirm-text="Remove provider"
    cancel-text="Keep provider"
    @confirm="remove"
  />
</template>

<script setup>
import { ref, reactive, computed, watch, onMounted, nextTick } from 'vue'
import { useAgentsStore } from '../../stores/agents'
import { useAgentRestartStore } from '../../stores/agentRestart'
import { apiErrorMessage } from '../../utils/apiError'
import SettingRow from './SettingRow.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseInput from '../base/BaseInput.vue'
import BaseSelect from '../base/BaseSelect.vue'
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
const formEl = ref(null)
const busy = ref(false)
const confirmRemove = ref(false)
const removeError = ref('')
// `kind` is '' for an endpoint of the owner's own, else a built-in provider's id.
const draft = reactive({ kind: '', id: '', base_url: '', settings: {} })
const errors = reactive({ id: '', base_url: '', settings: {}, other: '' })
const builtin = ref([])

const account = computed(() => builtin.value.find((p) => p.id === draft.kind) || null)
// The variable names in the provider's `credentials` sentence, apart from the
// words between them, so the names read as code like the endpoint form's.
const credentialParts = computed(() => (account.value?.credentials || '')
  .split(/([A-Z0-9]+(?:_[A-Z0-9]+)+)/)
  .map((text, i) => ({ text, isName: i % 2 === 1 }))
  .filter((part) => part.text))
const summary = computed(() => {
  const p = provider.value
  if (!p) return ''
  return `${p.id} → ${p.settings ? Object.values(p.settings).join(', ') : p.base_url}`
})
const complete = computed(() => (account.value
  ? account.value.fields.every((f) => !f.required || (draft.settings[f.name] || '').trim())
  : !!draft.id.trim() && !!draft.base_url.trim()))
const removeMessage = computed(() => {
  const turns = `After its next stop and start, the agent's turns on ${provider.value ? provider.value.id : 'this provider'}/…`
  return provider.value?.settings
    ? `${turns} no longer use these values. They use the container's own value, or else the provider's default, and fail if there is neither. If only the agent's .env has a value, they are refused.`
    : `${turns} are refused until a provider is set again.`
})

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
    builtin.value = r?.builtin_providers || []
    state.value = 'loaded'
  } catch {
    if (state.value !== 'loaded') state.value = 'failed'
  }
}

function clearErrors() {
  errors.id = ''
  errors.base_url = ''
  errors.settings = {}
  errors.other = ''
}

// Each provider has its own values: picking another starts it empty, or at
// what is saved for it.
watch(() => draft.kind, (kind) => {
  clearErrors()
  draft.settings = kind && kind === provider.value?.id ? { ...provider.value.settings } : {}
})

function startEdit() {
  const saved = provider.value
  draft.kind = saved?.settings && builtin.value.some((p) => p.id === saved.id) ? saved.id : ''
  draft.settings = { ...saved?.settings }
  draft.id = saved?.settings ? '' : saved?.id || ''
  draft.base_url = saved?.base_url || ''
  clearErrors()
  editing.value = true
  // The rows around it do the same. Looked up in this form, because another
  // row's can be open above it.
  nextTick(() => formEl.value?.querySelector('input, select')?.focus())
}

function cancelEdit() {
  if (busy.value) return
  editing.value = false
  clearErrors()
}

function filledSettings() {
  const filled = account.value.fields.map((f) => [f.name, (draft.settings[f.name] || '').trim()])
  return Object.fromEntries(filled.filter(([, value]) => value))
}

async function save() {
  busy.value = true
  clearErrors()
  try {
    const r = await agentsStore.setOpenCodeProvider(props.agentName, account.value
      ? { id: account.value.id, settings: filledSettings() }
      : { id: draft.id.trim(), base_url: draft.base_url.trim() })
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
    else if (account.value?.fields.some((f) => f.name === detail?.field)) errors.settings = { [detail.field]: message }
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
