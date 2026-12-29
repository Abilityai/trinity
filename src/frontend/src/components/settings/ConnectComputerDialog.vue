<template>
  <!-- ent#1912 — Connect my computer. Everything the feature says is said in
       here, after the press (operator UI ruling 2026-12-25): the pane outside
       gains only the button. The shell is BaseModal (Esc, focus trap, focus
       return, scroll lock); the countdown is plain text. -->
  <BaseModal
    :model-value="modelValue"
    labelledby="connect-computer-title"
    @update:model-value="close"
  >
    <div data-testid="connect-computer-dialog" class="space-y-4">
      <h3 id="connect-computer-title" class="text-lg font-medium text-gray-900 dark:text-gray-100">{{ TITLE }}</h3>

      <p v-if="phase === 'workspace-only'" class="text-sm text-gray-600 dark:text-gray-300" data-testid="connect-computer-message">
        {{ WORKSPACE_ONLY }}
      </p>

      <template v-else-if="phase === 'loading'">
        <div class="space-y-2" aria-busy="true">
          <span class="sr-only">Getting a code</span>
          <div class="h-4 w-3/4 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" />
          <div class="h-16 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" />
        </div>
      </template>

      <p v-else-if="phase === 'refused'" class="text-sm text-gray-600 dark:text-gray-300" data-testid="connect-computer-message">
        {{ message }}
      </p>

      <template v-else-if="phase === 'ready'">
        <p class="text-sm text-gray-600 dark:text-gray-300">{{ INTRO }}</p>
        <p v-if="privateNote" class="text-sm text-gray-600 dark:text-gray-300" data-testid="connect-computer-private">
          {{ PRIVATE_NOTE }}
          <a :href="TAILSCALE_DOWNLOAD" target="_blank" rel="noopener noreferrer" class="text-action-primary-600 dark:text-action-primary-400 underline">Get Tailscale</a>
        </p>
        <pre
          data-testid="connect-computer-line"
          class="whitespace-pre-wrap break-words rounded-md border border-gray-200 dark:border-gray-750 bg-gray-50 dark:bg-gray-900 p-3 text-xs font-mono text-gray-900 dark:text-gray-100"
          :class="expired ? 'opacity-45' : ''"
        >{{ issued.line }}</pre>
        <div class="flex items-center gap-3">
          <BaseButton variant="secondary" size="sm" :disabled="expired" @click="copyLine">{{ copied ? COPIED : COPY }}</BaseButton>
          <span class="text-xs text-gray-600 dark:text-gray-300 tabular-nums" data-testid="connect-computer-countdown">
            {{ expired ? EXPIRED : countdownText(remaining) }}
          </span>
        </div>
        <details data-testid="connect-computer-shortcut" class="text-sm text-gray-600 dark:text-gray-300">
          <summary class="cursor-pointer">{{ SHORTCUT_SUMMARY }}</summary>
          <pre class="mt-2 whitespace-pre-wrap break-words rounded-md border border-gray-200 dark:border-gray-750 bg-gray-50 dark:bg-gray-900 p-3 text-xs font-mono text-gray-900 dark:text-gray-100">{{ issued.shortcut }}</pre>
        </details>
      </template>

      <div class="flex justify-end gap-2 pt-2">
        <BaseButton
          v-if="phase === 'ready' || phase === 'refused'"
          variant="secondary"
          size="sm"
          data-testid="connect-computer-new-code"
          @click="start"
        >{{ NEW_CODE }}</BaseButton>
        <BaseButton variant="secondary" size="sm" @click="close">Close</BaseButton>
      </div>
    </div>
  </BaseModal>
</template>

<script setup>
import { ref, watch, onBeforeUnmount } from 'vue'
import api from '../../api'
import BaseModal from '../base/BaseModal.vue'
import BaseButton from '../base/BaseButton.vue'
import { copyToClipboard } from '../../utils/clipboard'
import {
  TITLE, INTRO, WORKSPACE_ONLY, PRIVATE_NOTE, SHORTCUT_SUMMARY, EXPIRED, NEW_CODE, COPY, COPIED,
  refusalSentence, refusalCode, accessOffSentence, countdownText, isWorkspaceOnlyRole,
} from '../../utils/connectComputer'
import { useRole } from '../../composables/useRole'

const TAILSCALE_DOWNLOAD = 'https://tailscale.com/download'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
})
const emit = defineEmits(['update:modelValue', 'closed'])

const { role, isAdmin } = useRole()

const phase = ref('idle')        // idle | workspace-only | loading | refused | ready
const message = ref('')
const issued = ref(null)
const remaining = ref(0)
const expired = ref(false)
const copied = ref(false)
const privateNote = ref(false)
let timer = null
let deadline = 0

function stopTimer() {
  if (timer) clearInterval(timer)
  timer = null
}

function tick() {
  remaining.value = Math.max(0, Math.ceil((deadline - Date.now()) / 1000))
  if (remaining.value === 0) {
    expired.value = true
    stopTimer()
  }
}

// Private access is a note, never a block, and is read only where the instance
// is one that has it: the stores load lazily so the core pane never pulls them.
async function readPrivateNote() {
  try {
    const [{ useAssistantStore }, { usePrivateAccessStore }, { isClosed }] = await Promise.all([
      import('../../stores/assistant'),
      import('../../stores/privateAccess'),
      import('../../utils/privateAccess'),
    ])
    if (!useAssistantStore().status?.leads_setup) return false
    const store = usePrivateAccessStore()
    if (!store.loaded) await store.load()
    return isClosed(store.record)
  } catch {
    return false
  }
}

async function start() {
  stopTimer()
  issued.value = null
  expired.value = false
  copied.value = false
  message.value = ''
  if (isWorkspaceOnlyRole(role.value)) {
    phase.value = 'workspace-only'
    return
  }
  phase.value = 'loading'
  try {
    const { data: access } = await api.get('/api/settings/mcp-external-access')
    if (!access?.enabled) {
      message.value = accessOffSentence(access, { isAdmin: isAdmin.value })
      phase.value = 'refused'
      return
    }
    const [{ data }, note] = await Promise.all([
      api.post('/api/mcp/connect-codes', {}),
      readPrivateNote(),
    ])
    issued.value = data
    privateNote.value = note
    deadline = Date.now() + Number(data.expires_in_seconds || 0) * 1000
    tick()
    if (!expired.value) timer = setInterval(tick, 1000)
    phase.value = 'ready'
  } catch (error) {
    message.value = refusalSentence(refusalCode(error), { isAdmin: isAdmin.value })
    phase.value = 'refused'
  }
}

async function copyLine() {
  if (!issued.value) return
  copied.value = await copyToClipboard(issued.value.line)
}

function close() {
  stopTimer()
  phase.value = 'idle'
  issued.value = null
  emit('update:modelValue', false)
  emit('closed')
}

watch(() => props.modelValue, (open) => {
  if (open) start()
}, { immediate: true })

onBeforeUnmount(stopTimer)
</script>
