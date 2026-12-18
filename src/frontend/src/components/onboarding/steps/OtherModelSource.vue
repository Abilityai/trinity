<!--
  The required first-run step, for a model source other than Claude
  (trinity-enterprise#1388): an OpenRouter key, or a local / OpenAI-compatible
  endpoint. One request: the server asks the source and saves it only if it
  answered and has the model, so a refusal here means nothing was stored.
-->
<template>
  <form class="space-y-3" :data-testid="`first-run-source-${source}`" @submit.prevent="connect">
    <p class="text-[12.5px] text-gray-600 dark:text-gray-300">{{ copy.help }}</p>
    <BaseInput
      v-if="source === 'openrouter'"
      v-model="apiKey"
      type="password"
      label="OpenRouter API key"
      placeholder="sk-or-v1-…"
      :error="errors.api_key"
      :disabled="busy"
      autocomplete="off"
      spellcheck="false"
      data-testid="first-run-source-key"
    />
    <BaseInput
      v-else
      v-model="baseUrl"
      label="Server address"
      placeholder="http://192.168.1.20:11434"
      help="As other machines on your network reach it. localhost won't work from inside an agent."
      :error="errors.base_url"
      :disabled="busy"
      autocomplete="off"
      spellcheck="false"
      data-testid="first-run-source-url"
    />
    <BaseInput
      v-model="model"
      label="Model"
      :placeholder="copy.defaultModel || 'qwen3.6:27b'"
      :help="copy.modelHelp"
      :error="errors.model"
      :disabled="busy"
      autocomplete="off"
      spellcheck="false"
      data-testid="first-run-source-model"
    />
    <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
      <BaseButton
        type="submit"
        :variant="connected ? 'secondary' : 'primary'"
        size="sm"
        :loading="busy"
        :loading-label="`Checking with ${copy.provider}…`"
        :disabled="!ready"
        data-testid="first-run-source-connect"
      >
        Check &amp; connect
      </BaseButton>
      <a
        :href="copy.providerUrl"
        target="_blank"
        rel="noopener noreferrer"
        class="rounded text-[12.5px] text-action-primary-600 dark:text-action-primary-500 underline-offset-2
               hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
      >
        {{ copy.providerLabel }} ↗
      </a>
    </div>
    <InlineError :message="verbError" @dismiss="verbError = ''" />
  </form>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { useRuntimesStore } from '../../../stores/runtimes'
import { apiErrorMessage } from '../../../utils/apiError'
import BaseButton from '../../base/BaseButton.vue'
import BaseInput from '../../base/BaseInput.vue'
import InlineError from '../../InlineError.vue'
import { MODEL_SOURCE_COPY, modelSourceRefusal } from './credentialSteps'

const props = defineProps({
  source: { type: String, required: true }, // 'openrouter' | 'local'
  connected: { type: Boolean, default: false },
})
const emit = defineEmits(['saved'])

const runtimes = useRuntimesStore()
const copy = computed(() => MODEL_SOURCE_COPY[props.source])

const apiKey = ref('')
const baseUrl = ref('')
const model = ref(copy.value.defaultModel)
const errors = reactive({ api_key: '', base_url: '', model: '' })
const verbError = ref('')
const busy = ref(false)

const ready = computed(
  () => !!model.value.trim() && !!(props.source === 'openrouter' ? apiKey.value : baseUrl.value).trim()
)

// Editing a field clears the verdict about what was in it.
watch(apiKey, () => { errors.api_key = '' })
watch(baseUrl, () => { errors.base_url = '' })
watch(model, () => { errors.model = '' })

async function connect() {
  if (!ready.value || busy.value) return
  Object.assign(errors, { api_key: '', base_url: '', model: '' })
  verbError.value = ''
  busy.value = true
  try {
    const credential = props.source === 'openrouter'
      ? { api_key: apiKey.value.trim() }
      : { base_url: baseUrl.value.trim() }
    const saved = await runtimes.connectModelSource({
      source: props.source, model: model.value.trim(), ...credential,
    })
    apiKey.value = ''
    emit('saved', saved)
  } catch (e) {
    const refusal = modelSourceRefusal(e)
    if (refusal?.field) errors[refusal.field] = refusal.message
    else verbError.value = refusal?.message || apiErrorMessage(e, "Couldn't save the model source — try again.")
  } finally {
    busy.value = false
  }
}
</script>
