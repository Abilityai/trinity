<template>
  <div>
    <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-2">MCP Connector</h3>
    <p class="text-sm text-gray-500 dark:text-gray-400 mb-4">
      Let someone add this agent to their AI client (Claude Code, Cursor, Claude Desktop) in one line.
      The agent's skills become tools they can run; the agent keeps all credentials server-side.
      No agent credential reaches the client.
    </p>
    <!-- Loading -->
    <div v-if="loading" class="flex items-center gap-2 text-sm text-gray-500 dark:text-gray-400">
      <svg class="animate-spin h-4 w-4" fill="none" viewBox="0 0 24 24">
        <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
        <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
      </svg>
      Loading…
    </div>

    <div v-else-if="accessDenied" class="text-sm text-gray-500 dark:text-gray-400">
      Only the agent owner can manage the connector.
    </div>

    <div v-else class="space-y-5">
      <!-- One switch for the connector, however people come in: signed in or
           with a key (trinity-enterprise#1753). -->
      <div>
        <BaseToggle label="Connector on" :model-value="status.enabled" :disabled="busy" @update:model-value="setEnabled" />
        <p :class="HELP_CLASS">Off: nobody can use this agent through its connector{{ canSignIn ? ', signed in or with a connector key' : '' }}.</p>
      </div>

      <ShareAddress :sign-in="status.sign_in" :external-access="status.external_access" :runtime="runtime" />

      <!-- Exposed-playbooks picker: a standalone component (trinity-enterprise#55)
           shared by the client-sharing channels. Shown while the connector is
           off too, so skills can be limited before it is switched on. -->
      <ExposedToolsPanel :agent-name="agentName" />

      <!-- The key -->
      <div class="p-4 bg-gray-50 dark:bg-gray-900/50 rounded-lg border border-gray-200 dark:border-gray-700">
        <!-- An OpenCode agent refuses every conversation that comes through a
             key, so it is said before one is made, and none is made. -->
        <p
          v-if="keyRefused"
          :id="refusedNoteId"
          data-testid="connector-key-runtime-note"
          :class="[REFUSED_CALLOUT, 'mb-3']"
        >{{ refusedNote }}</p>
        <div v-if="status.has_key" class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <p class="text-sm font-medium text-gray-900 dark:text-white">
              Key <code class="text-xs">{{ status.key_prefix }}…</code>
            </p>
            <p class="text-xs text-gray-500 dark:text-gray-400">The full key is shown only once, at generation.</p>
          </div>
          <div class="flex items-center gap-2">
            <button type="button" @click="regenerateKey" :disabled="busy || keyRefused"
              :title="keyRefused ? KEY_REFUSED_REASON : undefined"
              :aria-describedby="keyRefused ? refusedNoteId : undefined"
              class="px-3 py-1.5 text-sm font-medium rounded-md text-white bg-action-primary-600 hover:bg-action-primary-700 disabled:opacity-50">
              Regenerate
            </button>
            <button type="button" @click="revokeKey" :disabled="busy"
              class="px-3 py-1.5 text-sm font-medium rounded-md text-white bg-status-danger-600 hover:bg-status-danger-700 disabled:opacity-50">
              Revoke
            </button>
          </div>
        </div>
        <template v-else>
          <p v-if="!keyRefused" class="text-sm text-gray-700 dark:text-gray-200 mb-3">
            No connector key yet. Generate one to get copy-paste setup instructions for each client.
          </p>
          <button
            type="button"
            @click="regenerateKey"
            :disabled="busy || keyRefused"
            :title="keyRefused ? KEY_REFUSED_REASON : undefined"
            :aria-describedby="keyRefused ? refusedNoteId : undefined"
            class="inline-flex items-center px-4 py-2 text-sm font-medium rounded-md text-white bg-action-primary-600 hover:bg-action-primary-700 disabled:opacity-50"
          >{{ busy ? 'Generating…' : 'Generate connector key' }}</button>
        </template>
        <template v-if="!keyRefused">
          <p v-if="canSignIn" :class="[HELP_CLASS, 'mt-3']">For scripts and tools that cannot sign in.</p>
          <p :class="[HELP_CLASS, { 'mt-3': !canSignIn }]" data-testid="connector-key-visitor-note">
            Whoever uses this key is a visitor: answers, and commands only while
            <strong>Channel and public visitors may run commands</strong> is on in Guardrails.
            It never acts as you. To use your own access, connect as yourself.
          </p>
        </template>
      </div>

      <!-- One-time secret + per-client snippets (after generate/regenerate) -->
      <div v-if="freshSnippets.length" class="p-4 rounded-lg border border-state-autonomous-200 dark:border-state-autonomous-800/40 bg-state-autonomous-50 dark:bg-state-autonomous-900/20">
        <div class="flex items-center justify-between mb-2">
          <p class="text-sm font-medium text-state-autonomous-900 dark:text-state-autonomous-200">
            Copy your setup — the key is shown only once.
          </p>
          <button type="button" @click="freshSnippets = []" class="text-xs text-gray-500 dark:text-gray-400 hover:underline">Dismiss</button>
        </div>
        <div class="space-y-3">
          <div v-for="s in freshSnippets" :key="s.client">
            <div class="flex items-center justify-between mb-1">
              <span class="text-xs font-medium text-gray-700 dark:text-gray-200">{{ s.label }}</span>
              <button
                type="button"
                @click="copy(s.content, s.client)"
                class="inline-flex items-center gap-1 px-2 py-0.5 text-xs font-medium rounded transition-all duration-300"
                :class="copied === s.client
                  ? 'bg-status-success-600 text-white ring-2 ring-status-success-400 shadow-sm shadow-status-success-500/40 copied-btn-flash'
                  : 'text-action-primary-600 hover:underline'"
              >
                <svg v-if="copied === s.client" class="h-3.5 w-3.5 copied-pop" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="3"><path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"/></svg>
                {{ copied === s.client ? 'Copied!' : 'Copy' }}
              </button>
            </div>
            <pre class="text-xs bg-white dark:bg-gray-900 border border-gray-200 dark:border-gray-700 rounded p-2 overflow-x-auto"><code>{{ s.content }}</code></pre>
            <p v-if="s.note" class="text-xs text-gray-500 dark:text-gray-400 mt-1">{{ s.note }}</p>
          </div>
        </div>
      </div>

      <!-- Keyless share via email login (#848). Shown only when the platform
           flag is on — otherwise an anonymous MCP session is rejected and this
           config would not work. Independent of the key: it's an alternative
           way to share, so a collaborator on this agent's sharing list can
           connect and sign in with their email — no key changes hands. -->
      <div v-if="status.inline_auth_available && status.keyless_snippets && status.keyless_snippets.length"
           class="p-4 rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-900/50">
        <div class="flex items-center justify-between mb-1">
          <p class="text-sm font-medium text-gray-900 dark:text-white">Share without a key — sign in by email</p>
          <button v-if="keylessWorks" type="button" @click="showKeyless = !showKeyless"
            class="text-xs text-action-primary-600 hover:underline">
            {{ showKeyless ? 'Hide' : 'Show setup' }}
          </button>
        </div>
        <p v-if="status.sign_in" :class="HELP_CLASS">Email sign-in inside the chat is being replaced by "Share this address".</p>
        <p v-if="keylessWorks" class="text-xs text-gray-500 dark:text-gray-400">
          Give someone on this agent's sharing list the config below. They connect with no key,
          then call <code class="text-xs">request_login</code> with their email and
          <code class="text-xs">verify_login</code> with the code. Works only while they're signed in.
        </p>
        <div v-if="keylessWorks && showKeyless" class="space-y-3 mt-3">
          <div v-for="s in status.keyless_snippets" :key="'keyless-' + s.client">
            <div class="flex items-center justify-between mb-1">
              <span class="text-xs font-medium text-gray-700 dark:text-gray-200">{{ s.label }}</span>
              <button
                type="button"
                @click="copy(s.content, 'keyless-' + s.client)"
                class="inline-flex items-center gap-1 px-2 py-0.5 text-xs font-medium rounded transition-all duration-300"
                :class="copied === 'keyless-' + s.client
                  ? 'bg-status-success-600 text-white ring-2 ring-status-success-400 shadow-sm shadow-status-success-500/40 copied-btn-flash'
                  : 'text-action-primary-600 hover:underline'"
              >
                <svg v-if="copied === 'keyless-' + s.client" class="h-3.5 w-3.5 copied-pop" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="3"><path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"/></svg>
                {{ copied === 'keyless-' + s.client ? 'Copied!' : 'Copy' }}
              </button>
            </div>
            <pre class="text-xs bg-white dark:bg-gray-900 border border-gray-200 dark:border-gray-700 rounded p-2 overflow-x-auto"><code>{{ s.content }}</code></pre>
            <p v-if="s.note" class="text-xs text-gray-500 dark:text-gray-400 mt-1">{{ s.note }}</p>
          </div>
        </div>
      </div>

      <p v-if="message" class="text-xs" :class="messageError ? 'text-status-danger-600' : 'text-status-success-600'">{{ message }}</p>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, onMounted, onUnmounted, useId, watch } from 'vue'
import api from '../api'
import { copyToClipboard } from '../utils/clipboard'
import ExposedToolsPanel from './ExposedToolsPanel.vue'
import BaseToggle from './base/BaseToggle.vue'
import ShareAddress from './connector/ShareAddress.vue'
import { HELP_CLASS } from './base/fieldClasses'
import { connectorKeyRefused, connectorKeyRefusedNote, KEY_REFUSED_REASON, REFUSED_CALLOUT, shareRefusedOn } from '../utils/connectorRuntime'

const props = defineProps({
  agentName: { type: String, required: true },
  // The agent's runtime. On OpenCode a connector key never runs a turn, so the
  // panel says so and makes no key. Empty when the caller does not know it.
  runtime: { type: String, default: '' },
})

const loading = ref(true)
const busy = ref(false)
const accessDenied = ref(false)
const status = ref({ has_key: false, enabled: false, key_prefix: null, mcp_url: null, inline_auth_available: false, keyless_snippets: [], sign_in: null })
const freshSnippets = ref([])
const showKeyless = ref(false)
const message = ref('')
const messageError = ref(false)

// Without a sign-in module and without the email sign-in in the chat, a key is
// the only way in, so signing in is not spoken of.
const canSignIn = computed(() => !!status.value.sign_in || !!status.value.inline_auth_available)

// An address that offers sign-in answers a call without a key with the browser
// sign-in, so the no-key config for that address would never open the chat one.
const keylessWorks = computed(() => !status.value.sign_in?.opens_browser)

const keyRefused = computed(() => connectorKeyRefused(props.runtime))
const refusedNote = computed(() => connectorKeyRefusedNote({ canSignIn: canSignIn.value }))
const refusedNoteId = `connector-key-runtime-note-${useId()}`

const notify = (text, isError = false) => {
  message.value = text
  messageError.value = isError
}

const loadStatus = async () => {
  loading.value = true
  accessDenied.value = false
  try {
    const { data } = await api.get(`/api/agents/${props.agentName}/connector`)
    status.value = data
  } catch (e) {
    if (e.response?.status === 403) accessDenied.value = true
    else notify(e.response?.data?.detail || 'Failed to load connector', true)
  } finally {
    loading.value = false
  }
}

const regenerateKey = async () => {
  busy.value = true
  try {
    const { data } = await api.post(`/api/agents/${props.agentName}/connector/key`)
    freshSnippets.value = data.snippets || []
    notify('Connector key generated — copy your setup below.')
    await loadStatus()
  } catch (e) {
    notify(e.response?.data?.detail || 'Failed to generate key', true)
  } finally {
    busy.value = false
  }
}

const revokeKey = async () => {
  busy.value = true
  try {
    await api.delete(`/api/agents/${props.agentName}/connector/key`)
    freshSnippets.value = []
    notify('Connector key revoked.')
    await loadStatus()
    if (!messageError.value) notify(revokedMessage())
  } catch (e) {
    notify(e.response?.data?.detail || 'Failed to revoke key', true)
  } finally {
    busy.value = false
  }
}

// Revoking a key does not end the connector: say so, and who can still come in.
const revokedMessage = () => {
  const { enabled, sign_in, external_access } = status.value
  if (!enabled) return 'Connector key revoked.'
  if (!(external_access?.enabled && sign_in?.addresses?.length)) return 'Connector key revoked. The connector is still on.'
  // On Gemini CLI, Codex and OpenCode a share alone is refused.
  return shareRefusedOn(props.runtime)
    ? 'Connector key revoked. The connector is still on: you and admins can sign in.'
    : 'Connector key revoked. The connector is still on: people this agent is shared with can sign in.'
}

const setEnabled = async (enabled) => {
  busy.value = true
  try {
    const { data } = await api.put(`/api/agents/${props.agentName}/connector`, { enabled })
    status.value = data
    notify('')
  } catch (e) {
    notify(e.response?.data?.detail || 'Failed to update connector', true)
  } finally {
    busy.value = false
  }
}

// Transient per-snippet "Copied!" affordance — holds the copied snippet's
// client id for ~1.6s so the button flashes green. One shared timer.
const copied = ref('')
let copiedTimer = null
const flashCopied = (id) => {
  copied.value = id
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => { copied.value = '' }, 1600)
}

const copy = async (text, id = '') => {
  const ok = await copyToClipboard(text)
  if (ok && id) flashCopied(id)
  notify(ok ? 'Copied to clipboard.' : 'Copy failed — select and copy manually.', !ok)
}

watch(() => props.agentName, () => loadStatus())
onMounted(() => loadStatus())
onUnmounted(() => { if (copiedTimer) clearTimeout(copiedTimer) })
</script>

<style scoped>
.copied-pop {
  animation: copied-pop 0.35s cubic-bezier(0.34, 1.56, 0.64, 1);
}
@keyframes copied-pop {
  0% { transform: scale(0.4); opacity: 0; }
  60% { transform: scale(1.15); opacity: 1; }
  100% { transform: scale(1); opacity: 1; }
}
.copied-btn-flash {
  animation: copied-btn-flash 0.55s cubic-bezier(0.34, 1.56, 0.64, 1);
}
@keyframes copied-btn-flash {
  0% { transform: scale(1); box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.55); }
  40% { transform: scale(1.06); box-shadow: 0 0 0 6px rgba(34, 197, 94, 0.28); }
  100% { transform: scale(1); box-shadow: 0 0 0 10px rgba(34, 197, 94, 0); }
}
@media (prefers-reduced-motion: reduce) {
  .copied-pop, .copied-btn-flash { animation: none; }
}
</style>
