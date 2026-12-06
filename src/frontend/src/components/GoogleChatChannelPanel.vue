<template>
  <div data-testid="google-chat-panel">
    <h3 class="text-lg font-semibold text-gray-900 dark:text-gray-100 mb-1">Google Chat app</h3>
    <p class="text-sm text-gray-600 dark:text-gray-300 mb-4">
      People reply in this agent's thread, @mention the Chat app, or message it directly, and the agent answers in the
      same thread. Trinity pulls events from a Cloud Pub/Sub subscription, so no inbound internet access is needed.
      Setup steps: <code class="font-mono text-[12.5px]">docs/user-docs/integrations/google-chat-app.md</code>.
    </p>

    <!-- Loading: no data yet -->
    <div v-if="view.state === 'loading'" aria-busy="true" class="space-y-2">
      <span class="sr-only">Loading the Google Chat binding</span>
      <div class="h-16 rounded-lg bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-hidden="true"></div>
      <div class="h-24 rounded-lg bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-hidden="true"></div>
    </div>

    <!-- Failed read -->
    <p
      v-else-if="view.state === 'failed' && store.accessDenied"
      class="text-sm text-gray-600 dark:text-gray-300"
      data-testid="google-chat-denied"
    >
      Only the agent owner can manage the Google Chat binding.
    </p>
    <LoadFailed
      v-else-if="view.state === 'failed'"
      dense
      title="Couldn't load the Google Chat binding"
      message="Nothing was changed. Try again."
      :detail="store.loadError"
      :retrying="store.loading"
      @retry="reload"
    />

    <!-- Connected -->
    <div v-else-if="binding.configured" class="space-y-4" data-testid="google-chat-connected">
      <BaseCard>
        <div class="flex items-start justify-between gap-3">
          <div class="min-w-0 space-y-1">
            <div class="flex items-center gap-2 flex-wrap">
              <BaseBadge :variant="statusBadge.variant" dot data-testid="google-chat-status">{{ statusBadge.label }}</BaseBadge>
              <span
                v-if="binding.last_event_at"
                class="text-[12.5px] text-gray-500 dark:text-gray-400"
                :title="absoluteTime(binding.last_event_at)"
              >last event {{ relativeTime(binding.last_event_at) }}</span>
              <span v-else class="text-[12.5px] text-gray-500 dark:text-gray-400">no events yet</span>
            </div>
            <p class="text-[12.5px] text-gray-600 dark:text-gray-300 truncate" :title="binding.service_account_email">
              Service account <span class="font-mono">{{ binding.service_account_email }}</span>
            </p>
            <p class="text-[12.5px] text-gray-600 dark:text-gray-300 truncate" :title="binding.subscription">
              Subscription <span class="font-mono">{{ binding.subscription }}</span>
            </p>
          </div>
          <div class="flex items-center gap-2 shrink-0">
            <BaseButton variant="secondary" size="sm" :loading="store.checking" loading-label="Checking…" @click="check()">
              Check connection
            </BaseButton>
            <BaseButton variant="danger" size="sm" :disabled="store.removing" @click="confirmRemove = true">
              Disconnect
            </BaseButton>
          </div>
        </div>
        <p
          v-if="binding.last_error"
          class="mt-3 text-[12.5px] text-status-warning-700 dark:text-status-warning-400"
          data-testid="google-chat-last-error"
        >
          Last problem: {{ binding.last_error }}
        </p>
      </BaseCard>

      <form class="space-y-3" @submit.prevent="save">
        <BaseTextarea
          v-model="settings.allowedSpaces"
          mono
          :rows="3"
          label="Allowed spaces"
          help="One per line: spaces/AAAA…, the bare id, or the space's chat.google.com link. Events from any other space are refused and logged."
        />
        <BaseTextarea
          v-model="settings.allowedEmails"
          mono
          :rows="2"
          label="Allowed senders (optional)"
          help="One email per line. Leave empty to accept anyone in an allowed space."
        />
        <div class="space-y-2">
          <BaseToggle v-model="settings.allow_direct_messages" label="Answer direct messages" />
          <BaseToggle v-model="settings.allow_proactive" label="Let the agent post on its own (send_group_message)" />
          <BaseToggle v-model="settings.enabled" label="Receiving events" />
        </div>
        <div class="flex items-center gap-2">
          <BaseButton type="submit" :loading="store.saving" loading-label="Saving…" :disabled="!settingsDirty">Save settings</BaseButton>
        </div>
      </form>

      <div class="flex items-end gap-2">
        <div class="flex-1 min-w-0">
          <BaseInput
            id="google-chat-test-space"
            v-model="testSpace"
            label="Send a test message"
            help="Posts a short message to this space. The space must be on the allow-list and the app must be a member."
          />
        </div>
        <BaseButton
          variant="secondary"
          :loading="store.checking"
          loading-label="Sending…"
          :disabled="!testSpace.trim()"
          @click="check(testSpace)"
        >Send test</BaseButton>
      </div>
    </div>

    <!-- Not configured -->
    <form v-else class="space-y-3" data-testid="google-chat-connect-form" @submit.prevent="connect">
      <BaseTextarea
        v-model="form.serviceAccountKey"
        mono
        :rows="4"
        label="Service-account key (JSON)"
        help="Paste the key file's contents. It is encrypted at rest and never shown again."
        autocomplete="off"
        spellcheck="false"
      />
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <BaseInput id="google-chat-project" v-model="form.projectId" label="Project id" help="For example my-chat-project." />
        <BaseInput
          id="google-chat-subscription"
          v-model="form.subscription"
          label="Pub/Sub subscription"
          help="The pull subscription id, e.g. chat-events, or its full path."
        />
      </div>
      <BaseTextarea
        v-model="form.allowedSpaces"
        mono
        :rows="2"
        label="Allowed spaces"
        help="One per line. Add the alerts space here; other spaces are refused."
      />
      <BaseTextarea
        v-model="form.allowedEmails"
        mono
        :rows="2"
        label="Allowed senders (optional)"
        help="One email per line, e.g. user@example.com. Leave empty to accept anyone in an allowed space."
      />
      <div class="space-y-2">
        <BaseToggle v-model="form.allowDirectMessages" label="Answer direct messages" />
        <BaseToggle v-model="form.allowProactive" label="Let the agent post on its own (send_group_message)" />
      </div>
      <BaseButton type="submit" :loading="store.saving" loading-label="Checking credentials…" :disabled="!canConnect">
        Connect
      </BaseButton>
      <p class="text-[12.5px] text-gray-500 dark:text-gray-400">
        Connecting mints a token with the key and checks it can read the subscription. It takes a few seconds.
      </p>
    </form>

    <InlineError class="mt-3" :message="store.actionError" @dismiss="store.actionError = ''" />
    <p
      v-if="store.notice"
      class="mt-3 text-sm text-status-success-700 dark:text-status-success-400"
      role="status"
      data-testid="google-chat-notice"
    >{{ store.notice }}</p>

    <ConfirmDialog
      :visible="confirmRemove"
      title="Disconnect Google Chat?"
      message="Trinity stops pulling the subscription and deletes the stored key. Messages sent in Chat meanwhile stay in Pub/Sub until it expires them. You can reconnect with the key later."
      confirm-text="Disconnect"
      @confirm="remove"
      @cancel="confirmRemove = false"
    />
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useGoogleChatStore } from '../stores/googleChat'
import { viewState } from '../utils/loadingState'
import BaseBadge from './base/BaseBadge.vue'
import BaseButton from './base/BaseButton.vue'
import BaseCard from './base/BaseCard.vue'
import BaseInput from './base/BaseInput.vue'
import BaseTextarea from './base/BaseTextarea.vue'
import BaseToggle from './base/BaseToggle.vue'
import ConfirmDialog from './ConfirmDialog.vue'
import InlineError from './InlineError.vue'
import LoadFailed from './LoadFailed.vue'

const props = defineProps({
  agentName: { type: String, required: true },
})

const store = useGoogleChatStore()
const binding = computed(() => store.binding)
const view = computed(() => viewState({ hasLoaded: store.loaded, error: store.loadError, count: 1 }))

const confirmRemove = ref(false)
const testSpace = ref('')
const form = reactive({
  serviceAccountKey: '',
  projectId: '',
  subscription: '',
  allowedSpaces: '',
  allowedEmails: '',
  allowDirectMessages: true,
  allowProactive: false,
})
const settings = reactive({
  allowedSpaces: '',
  allowedEmails: '',
  allow_direct_messages: true,
  allow_proactive: false,
  enabled: true,
})

function syncSettings(b) {
  settings.allowedSpaces = (b.allowed_spaces || []).join('\n')
  settings.allowedEmails = (b.allowed_emails || []).join('\n')
  settings.allow_direct_messages = !!b.allow_direct_messages
  settings.allow_proactive = !!b.allow_proactive
  settings.enabled = b.enabled !== false
  if (!testSpace.value) testSpace.value = (b.allowed_spaces || [])[0] || ''
}

const settingsDirty = computed(() => {
  const b = binding.value
  return settings.allowedSpaces !== (b.allowed_spaces || []).join('\n')
    || settings.allowedEmails !== (b.allowed_emails || []).join('\n')
    || settings.allow_direct_messages !== !!b.allow_direct_messages
    || settings.allow_proactive !== !!b.allow_proactive
    || settings.enabled !== (b.enabled !== false)
})

const canConnect = computed(() =>
  !!form.serviceAccountKey.trim() && !!form.projectId.trim() && !!form.subscription.trim()
)

const statusBadge = computed(() => {
  const b = binding.value
  if (b.enabled === false) return { variant: 'neutral', label: 'Paused' }
  if (b.last_error) return { variant: 'warning', label: 'Needs attention' }
  if (!b.transport_running) return { variant: 'info', label: 'Starting' }
  return { variant: 'success', label: 'Receiving' }
})

function relativeTime(iso) {
  const t = new Date(iso).getTime()
  if (Number.isNaN(t)) return ''
  const s = Math.max(0, Math.round((Date.now() - t) / 1000))
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.round(s / 60)} min ago`
  if (s < 86400) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} d ago`
}

function absoluteTime(iso) {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '' : d.toString()
}

function reload() {
  return store.load(props.agentName)
}

async function connect() {
  const ok = await store.connect(form)
  // The key leaves the page either way: a retry means pasting it again.
  form.serviceAccountKey = ''
  if (ok) syncSettings(store.binding)
}

async function save() {
  if (await store.saveSettings({ ...settings })) syncSettings(store.binding)
}

function check(space) {
  return store.check(space)
}

async function remove() {
  confirmRemove.value = false
  await store.disconnect()
}

watch(() => store.binding, (b) => { if (b?.configured) syncSettings(b) })
watch(() => props.agentName, () => reload())
onMounted(() => reload())
</script>
