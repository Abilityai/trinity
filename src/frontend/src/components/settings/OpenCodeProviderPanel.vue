<template>
  <!--
    Settings → Integrations: the model provider behind OpenCode agents
    (abilityai/trinity-enterprise#1383). An admin sets the OpenRouter key, the
    default model and the Ollama address, and sees whether a new OpenCode agent
    could run today. The key is write-only here: it is never shown back.
    Semantic tokens + gray neutrals only.
  -->
  <div class="bg-white dark:bg-gray-800 shadow dark:shadow-gray-900 rounded-lg" data-testid="opencode-provider-panel">
    <div class="px-6 py-4 border-b border-gray-200 dark:border-gray-700">
      <div class="flex items-center gap-2">
        <h2 class="text-lg font-medium text-gray-900 dark:text-white">OpenCode provider</h2>
        <BaseBadge
          v-if="view.state === 'ready'"
          :variant="provider.ready ? 'success' : 'warning'"
          data-testid="opencode-provider-status"
        >
          <span aria-hidden="true">{{ provider.ready ? '✓' : '!' }}</span>
          {{ provider.ready ? 'Ready' : 'Not ready' }}
        </BaseBadge>
      </div>
      <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
        The model provider that agents on the OpenCode runtime use when their own credentials name
        none. One runtime reaches OpenRouter, Anthropic, or a local Ollama by the first part of
        the model id.
      </p>
    </div>

    <div class="p-6 space-y-6">
      <div v-if="view.state === 'loading'" aria-busy="true">
        <span class="sr-only">Loading the OpenCode provider settings…</span>
        <SkeletonLoader :count="4" height="2rem" gap="1rem" />
      </div>

      <LoadFailed
        v-else-if="view.state === 'failed'"
        dense
        title="Couldn't load the OpenCode provider settings"
        :message="store.providerError"
        :retrying="store.providerLoading"
        @retry="store.fetchProvider()"
      />

      <template v-else>
        <InlineError
          v-if="view.stale"
          :message="`Couldn't refresh the OpenCode provider settings — showing the last values that loaded. ${store.providerError}`"
          retryable
          @retry="store.fetchProvider()"
          @dismiss="store.providerError = ''"
        />

        <!-- Is it working: one footprint for ready and not ready. -->
        <div
          class="rounded-md border px-4 py-3 text-sm"
          :class="provider.ready
            ? 'border-gray-200 dark:border-gray-750 text-gray-700 dark:text-gray-300'
            : 'border-status-warning-200 dark:border-status-warning-500/30 bg-status-warning-50 dark:bg-status-warning-500/10 text-status-warning-700 dark:text-status-warning-300'"
          role="status"
          data-testid="opencode-provider-readiness"
        >
          <template v-if="provider.ready && !provider.effective_model">
            A new OpenCode agent runs on the models included with this instance, so nothing is
            needed here. These settings are for an agent created with its own model.
          </template>
          <template v-else-if="provider.ready">
            A new OpenCode agent would run
            <code class="font-mono">{{ provider.effective_model }}</code>, and this instance has
            what that model's provider needs.
          </template>
          <template v-else>
            <p>{{ provider.reason }}</p>
            <p class="mt-1">{{ provider.fix }}</p>
            <p class="mt-1">Until then, creating an OpenCode agent without its own template is refused.</p>
          </template>
        </div>

        <!-- OpenRouter key -->
        <section class="space-y-2" data-testid="opencode-openrouter">
          <div class="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
            <h3 class="text-sm font-[550] text-gray-900 dark:text-gray-100">OpenRouter key</h3>
            <a
              href="https://openrouter.ai/keys"
              target="_blank"
              rel="noopener noreferrer"
              class="rounded text-[12.5px] text-action-primary-600 dark:text-action-primary-500 underline-offset-2 hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
            >
              openrouter.ai/keys ↗
            </a>
          </div>
          <p class="text-[12.5px] text-gray-600 dark:text-gray-300">
            Used for models whose id starts with <code class="font-mono">openrouter/</code>.
          </p>
          <p
            class="min-h-[18px] text-[12.5px]"
            :class="keyVerdict.tone === 'success'
              ? 'text-status-success-700 dark:text-status-success-300'
              : keyVerdict.tone === 'warning'
                ? 'text-status-warning-700 dark:text-status-warning-300'
                : 'text-gray-500 dark:text-gray-400'"
            role="status"
            data-testid="opencode-openrouter-status"
          >
            {{ keyVerdict.text }}
          </p>
          <form class="space-y-2" @submit.prevent="checkAndSaveKey">
            <BaseInput
              v-model="key"
              type="password"
              label="OpenRouter API key"
              :placeholder="provider.openrouter.configured ? 'Paste a new key to replace it' : 'sk-or-v1-…'"
              :error="keyError"
              :disabled="busy !== ''"
              autocomplete="off"
              spellcheck="false"
              data-testid="opencode-openrouter-input"
            />
            <div class="flex flex-wrap items-center gap-2">
              <BaseButton
                type="submit"
                variant="secondary"
                size="sm"
                :loading="busy === 'key'"
                :loading-label="busyLabel"
                :disabled="!key.trim() || (busy !== '' && busy !== 'key')"
                data-testid="opencode-openrouter-save"
              >
                Check &amp; save
              </BaseButton>
              <BaseButton
                v-if="provider.openrouter.configured"
                variant="ghost"
                size="sm"
                :loading="busy === 'check'"
                loading-label="Checking…"
                :disabled="busy !== '' && busy !== 'check'"
                data-testid="opencode-openrouter-check"
                @click="checkSavedKey"
              >
                Check the saved key
              </BaseButton>
              <BaseButton
                v-if="provider.openrouter.source === 'settings'"
                variant="ghost"
                size="sm"
                :loading="busy === 'remove'"
                loading-label="Removing…"
                :disabled="busy !== '' && busy !== 'remove'"
                data-testid="opencode-openrouter-remove"
                @click="confirmRemove = true"
              >
                Remove
              </BaseButton>
            </div>
          </form>
          <InlineError :message="keyVerbError" @dismiss="keyVerbError = ''" />
        </section>

        <!-- Default model -->
        <section class="space-y-2" data-testid="opencode-default-model">
          <form class="space-y-2" @submit.prevent="saveModel">
            <BaseInput
              v-model="model"
              label="Default model"
              placeholder="openrouter/anthropic/claude-sonnet-5"
              help="The model an OpenCode agent runs when nothing names one, written as provider/model. Leave empty to use OpenCode's built-in default."
              :error="modelError"
              :disabled="busy !== ''"
              autocomplete="off"
              spellcheck="false"
              data-testid="opencode-default-model-input"
            />
            <BaseButton
              type="submit"
              variant="secondary"
              size="sm"
              :loading="busy === 'model'"
              loading-label="Saving…"
              :disabled="!modelChanged || (busy !== '' && busy !== 'model')"
              data-testid="opencode-default-model-save"
            >
              Save model
            </BaseButton>
          </form>
        </section>

        <!-- Ollama address -->
        <section class="space-y-2" data-testid="opencode-base-url">
          <form class="space-y-2" @submit.prevent="saveBaseUrl">
            <BaseInput
              v-model="baseUrl"
              label="Ollama address"
              placeholder="http://ollama.your-domain.com:11434"
              help="Used for ollama/… models when an agent sets no address of its own. Leave empty to let each agent try its own host."
              :error="baseUrlError"
              :disabled="busy !== ''"
              autocomplete="off"
              spellcheck="false"
              data-testid="opencode-base-url-input"
            />
            <BaseButton
              type="submit"
              variant="secondary"
              size="sm"
              :loading="busy === 'url'"
              loading-label="Saving…"
              :disabled="!baseUrlChanged || (busy !== '' && busy !== 'url')"
              data-testid="opencode-base-url-save"
            >
              Save address
            </BaseButton>
          </form>
        </section>
      </template>
    </div>
    <ConfirmDialog
      v-model:visible="confirmRemove"
      title="Remove the OpenRouter key?"
      message="New OpenCode agents cannot be created on this instance until a key is saved again. Agents that already run are not changed."
      confirm-text="Remove"
      @confirm="removeKey"
    />
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRuntimesStore } from '../../stores/runtimes'
import { apiErrorMessage } from '../../utils/apiError'
import { viewState } from '../../utils/loadingState'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseInput from '../base/BaseInput.vue'
import ConfirmDialog from '../ConfirmDialog.vue'
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import SkeletonLoader from '../SkeletonLoader.vue'

const store = useRuntimesStore()
const provider = computed(() => store.provider)
const view = computed(() =>
  viewState({ loading: store.providerLoading, hasLoaded: store.providerLoaded, error: store.providerError })
)

const key = ref('')
const keyError = ref('')
const keyVerbError = ref('')
const keyChecked = ref(null)   // {ok, text} from the last live check
const model = ref('')
const modelError = ref('')
const baseUrl = ref('')
const baseUrlError = ref('')
const busy = ref('')           // '' | 'key' | 'check' | 'remove' | 'model' | 'url'
const confirmRemove = ref(false)
const busyLabel = ref('')

const savedModel = computed(() => provider.value?.default_model || '')
const savedBaseUrl = computed(() => provider.value?.default_provider_base_url || '')
const modelChanged = computed(() => model.value.trim() !== savedModel.value)
const baseUrlChanged = computed(() => baseUrl.value.trim() !== savedBaseUrl.value)

// The saved values fill the fields once they load, and again after a save.
watch(savedModel, (value) => { model.value = value }, { immediate: true })
watch(savedBaseUrl, (value) => { baseUrl.value = value }, { immediate: true })
// A new paste clears the last verdict; emptying the field after a save does not.
watch(key, (value) => {
  keyError.value = ''
  if (value) keyChecked.value = null
})
watch(model, () => { modelError.value = '' })
watch(baseUrl, () => { baseUrlError.value = '' })

// One line for "is a key there, and did the last check pass". Never the key.
const keyVerdict = computed(() => {
  if (keyChecked.value) {
    return { tone: keyChecked.value.ok ? 'success' : 'warning', text: keyChecked.value.text }
  }
  const openrouter = provider.value?.openrouter
  if (!openrouter?.configured) return { tone: 'muted', text: 'Not set.' }
  return {
    tone: 'muted',
    text: openrouter.source === 'env'
      ? 'A key is set in the server environment. A key saved here replaces it.'
      : 'A key is saved. It is not shown again.',
  }
})

onMounted(() => {
  if (!store.providerLoaded) store.fetchProvider()
})

async function checkAndSaveKey() {
  const value = key.value.trim()
  if (!value) return
  if (/\s/.test(value)) {
    keyError.value = 'An OpenRouter key has no spaces in it. Copy it again from openrouter.ai/keys.'
    return
  }
  keyVerbError.value = ''
  busy.value = 'key'
  try {
    busyLabel.value = 'Checking…'
    const result = await store.testOpenRouterKey(value)
    if (!result?.valid) {
      keyError.value = result?.error || 'OpenRouter did not accept this key.'
      return
    }
    busyLabel.value = 'Saving…'
    await store.saveOpenRouterKey(value)
    key.value = ''
    keyChecked.value = { ok: true, text: 'OpenRouter accepted the key, and it is saved.' }
  } catch (e) {
    keyVerbError.value = apiErrorMessage(e, "Couldn't save the OpenRouter key. Try again.")
  } finally {
    busy.value = ''
  }
}

async function checkSavedKey() {
  keyVerbError.value = ''
  busy.value = 'check'
  try {
    const result = await store.testOpenRouterKey('')
    keyChecked.value = result?.valid
      ? { ok: true, text: 'OpenRouter accepted the saved key.' }
      : { ok: false, text: result?.error || 'OpenRouter did not accept the saved key.' }
  } catch (e) {
    keyVerbError.value = apiErrorMessage(e, "Couldn't check the saved key. Try again.")
  } finally {
    busy.value = ''
  }
}

async function removeKey() {
  keyVerbError.value = ''
  busy.value = 'remove'
  try {
    await store.removeOpenRouterKey()
    keyChecked.value = null
  } catch (e) {
    keyVerbError.value = apiErrorMessage(e, "Couldn't remove the OpenRouter key. Try again.")
  } finally {
    busy.value = ''
  }
}

async function saveModel() {
  const value = model.value.trim()
  if (value && !/^[^\s/]+\/\S+$/.test(value)) {
    modelError.value =
      "Write the model as provider/model, for example 'openrouter/anthropic/claude-sonnet-5' or 'ollama/qwen3.6:27b'."
    return
  }
  busy.value = 'model'
  try {
    await store.setOpenCodeDefaultModel(value)
  } catch (e) {
    modelError.value = apiErrorMessage(e, "Couldn't save the default model. Try again.")
  } finally {
    busy.value = ''
  }
}

async function saveBaseUrl() {
  const value = baseUrl.value.trim()
  if (value && !/^https?:\/\/[^\s/]+/.test(value)) {
    baseUrlError.value =
      "Write the full address with http:// or https://, for example 'http://ollama.your-domain.com:11434'."
    return
  }
  busy.value = 'url'
  try {
    await store.setOpenCodeBaseUrl(value)
  } catch (e) {
    baseUrlError.value = apiErrorMessage(e, "Couldn't save the Ollama address. Try again.")
  } finally {
    busy.value = ''
  }
}
</script>
