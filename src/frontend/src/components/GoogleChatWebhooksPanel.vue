<template>
  <div data-testid="gchat-webhooks-panel">
    <h3 class="text-lg font-medium text-gray-900 dark:text-gray-100 mb-1">Google Chat webhooks</h3>
    <p class="text-sm text-gray-600 dark:text-gray-400 mb-4">
      Let this agent post alerts and questions into Google Chat spaces. Posts are one-way: replies in Chat
      don't reach the agent, so anything that needs an answer links back to Trinity.
    </p>

    <!-- First load: the list's own footprint (principle 4). -->
    <div v-if="view === 'loading'" aria-busy="true" class="space-y-3">
      <div
        v-for="n in 2"
        :key="n"
        class="rounded-lg border border-gray-200 dark:border-gray-750 p-4 space-y-2 animate-pulse motion-reduce:animate-none"
      >
        <div class="h-4 w-1/4 rounded bg-gray-100 dark:bg-gray-750"></div>
        <div class="h-3 w-2/3 rounded bg-gray-100 dark:bg-gray-750"></div>
      </div>
      <span class="sr-only">Loading Google Chat webhooks…</span>
    </div>

    <LoadFailed
      v-else-if="view === 'failed'"
      dense
      title="Couldn't load the Google Chat webhooks"
      message="Check your connection and try again."
      :detail="loadErrorText"
      @retry="load"
    />

    <template v-else>
      <p v-if="hooks.length === 0" class="text-sm text-gray-600 dark:text-gray-400" data-testid="gchat-empty">
        No webhooks yet. Add one below to let this agent post into a Google Chat space.
      </p>

      <ul v-else class="space-y-3">
        <li
          v-for="hook in hooks"
          :key="hook.name"
          class="rounded-lg border border-gray-200 dark:border-gray-750 p-4"
          :data-testid="`gchat-hook-${hook.name}`"
        >
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <span class="text-sm font-medium text-gray-900 dark:text-gray-100">{{ hook.name }}</span>
                <BaseBadge v-if="!hook.enabled" size="sm">Paused</BaseBadge>
                <BaseBadge v-else-if="hook.last_error" size="sm" variant="danger" dot>Last post failed</BaseBadge>
              </div>
              <p class="mt-1 font-mono text-xs text-gray-600 dark:text-gray-300 truncate" :title="hook.masked_url">
                {{ hook.masked_url }}
              </p>
              <p class="mt-1 text-xs" data-testid="gchat-status">
                <span v-if="hook.last_error" class="text-status-danger-700 dark:text-status-danger-400">{{ hook.last_error }}</span>
                <span
                  v-else-if="hook.last_posted_at"
                  class="text-gray-500 dark:text-gray-400"
                  :title="formatLocalDateTime(hook.last_posted_at)"
                >Last post {{ formatRelativeTime(hook.last_posted_at) }}</span>
                <span v-else class="text-gray-500 dark:text-gray-400">No posts yet</span>
              </p>
            </div>
            <BaseToggle
              :model-value="hook.enabled"
              label="Posting"
              :aria-label="`Posting through ${hook.name}`"
              :disabled="busy[hook.name] === 'toggle'"
              @update:model-value="v => setEnabled(hook, v)"
            />
          </div>

          <div class="mt-3 grid gap-3 sm:grid-cols-2">
            <BaseInput
              :id="`gchat-prefix-${hook.name}`"
              v-model="drafts[hook.name].message_prefix"
              label="Message prefix"
              :error="drafts[hook.name].prefixError"
              help="Added before every post. Leave empty for none."
            />
            <BaseSelect
              :id="`gchat-notify-${hook.name}`"
              v-model="drafts[hook.name].notify_min_priority"
              label="Operator-queue alerts"
              help="Posts new items that need a person, with an Answer in Trinity link."
            >
              <option v-for="o in NOTIFY_OPTIONS" :key="o.value" :value="o.value">{{ o.label }}</option>
            </BaseSelect>
          </div>

          <!-- Replace URL: opens below its trigger, never above (principle 29). -->
          <div v-if="replacing[hook.name] !== undefined" class="mt-3">
            <BaseInput
              :id="`gchat-replace-${hook.name}`"
              v-model="replacing[hook.name]"
              type="password"
              label="New webhook URL"
              :error="replaceError[hook.name] || ''"
              help="Replaces the stored URL. It is kept encrypted and never shown again."
            />
          </div>

          <div v-if="confirmRemove === hook.name" class="mt-3 text-sm text-gray-700 dark:text-gray-300" role="alertdialog" :aria-label="`Remove ${hook.name}`">
            Remove <strong>{{ hook.name }}</strong>? This agent can no longer post to {{ hook.space }}. The webhook
            itself stays in Google Chat until a space manager deletes it.
          </div>

          <div class="mt-3 flex flex-wrap items-center gap-2">
            <template v-if="confirmRemove === hook.name">
              <BaseButton ref="cancelRemoveBtn" variant="secondary" size="sm" @click="confirmRemove = ''">Cancel</BaseButton>
              <BaseButton
                variant="danger"
                size="sm"
                :loading="busy[hook.name] === 'remove'"
                loading-label="Removing…"
                @click="remove(hook)"
              >Remove webhook</BaseButton>
            </template>
            <template v-else>
              <BaseButton
                variant="secondary"
                size="sm"
                :disabled="!isDirty(hook)"
                :loading="busy[hook.name] === 'save'"
                loading-label="Saving…"
                @click="saveSettings(hook)"
              >Save changes</BaseButton>
              <BaseButton
                variant="secondary"
                size="sm"
                :disabled="!hook.enabled"
                :loading="busy[hook.name] === 'test'"
                loading-label="Sending…"
                @click="sendTest(hook)"
              >Send test</BaseButton>
              <BaseButton
                v-if="replacing[hook.name] === undefined"
                variant="ghost"
                size="sm"
                @click="replacing[hook.name] = ''"
              >Replace URL</BaseButton>
              <template v-else>
                <BaseButton
                  variant="ghost"
                  size="sm"
                  :disabled="!replacing[hook.name]"
                  :loading="busy[hook.name] === 'replace'"
                  loading-label="Saving…"
                  @click="replaceUrl(hook)"
                >Save URL</BaseButton>
                <BaseButton variant="ghost" size="sm" @click="cancelReplace(hook)">Cancel</BaseButton>
              </template>
              <BaseButton variant="ghost" size="sm" class="ml-auto" @click="askRemove(hook)">Remove</BaseButton>
            </template>
          </div>

          <p
            v-if="notice[hook.name]"
            class="mt-2 text-xs text-status-success-700 dark:text-status-success-400"
            role="status"
            data-testid="gchat-notice"
          >{{ notice[hook.name] }}</p>
          <InlineError
            class="mt-2"
            :message="rowError[hook.name] || ''"
            @dismiss="rowError[hook.name] = ''"
          />
        </li>
      </ul>

      <!-- Add -->
      <form
        v-if="hooks.length < MAX_WEBHOOKS"
        class="mt-5 pt-4 border-t border-gray-200 dark:border-gray-750 space-y-3"
        data-testid="gchat-add-form"
        @submit.prevent="add"
      >
        <h4 class="text-sm font-medium text-gray-900 dark:text-gray-100">
          {{ hooks.length ? 'Add another webhook' : 'Add a webhook' }}
        </h4>
        <ol class="list-decimal pl-5 text-xs text-gray-600 dark:text-gray-400 space-y-0.5">
          <li>In Google Chat, open the space, click its name, then <strong>Apps & integrations</strong> and <strong>Webhooks</strong>.</li>
          <li>Add a webhook (name it, for example, Trinity) and copy its URL.</li>
          <li>Paste the URL below. Then press <strong>Send test</strong>.</li>
        </ol>
        <div class="grid gap-3 sm:grid-cols-2">
          <BaseInput
            id="gchat-new-name"
            v-model="form.name"
            label="Name"
            :error="form.nameError"
            help="Lowercase letters, digits and hyphens. Agents post to this name."
          />
          <BaseInput
            id="gchat-new-prefix"
            v-model="form.message_prefix"
            label="Message prefix (optional)"
            :error="form.prefixError"
            help="For example: [Please ignore - Trinity testing]"
          />
        </div>
        <BaseInput
          id="gchat-new-url"
          v-model="form.webhook_url"
          type="password"
          label="Webhook URL"
          :error="form.urlError"
          help="Starts with https://chat.googleapis.com/v1/spaces/. Stored encrypted; never shown again."
        />
        <div class="flex items-center gap-3">
          <BaseButton type="submit" :loading="adding" loading-label="Adding…">Add webhook</BaseButton>
        </div>
        <InlineError :message="addError" @dismiss="addError = ''" />
      </form>

      <p class="mt-4 text-xs text-gray-500 dark:text-gray-400">
        Google Chat accepts about one message per second per space; Trinity paces posts and backs off when
        Chat asks it to. A space manager can remove the webhook at any time, and posts then fail here.
      </p>
    </template>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useGoogleChatWebhooksStore } from '../stores/googleChatWebhooks'
import { apiErrorMessage } from '../utils/apiError'
import { formatLocalDateTime, formatRelativeTime } from '../utils/timestamps'
import BaseBadge from './base/BaseBadge.vue'
import BaseButton from './base/BaseButton.vue'
import BaseInput from './base/BaseInput.vue'
import BaseSelect from './base/BaseSelect.vue'
import BaseToggle from './base/BaseToggle.vue'
import InlineError from './InlineError.vue'
import LoadFailed from './LoadFailed.vue'

const props = defineProps({
  agentName: { type: String, required: true },
})

const MAX_WEBHOOKS = 10
const PREFIX_MAX = 100
const NAME_RE = /^[a-z0-9][a-z0-9-]{0,39}$/
const URL_START = 'https://chat.googleapis.com/v1/spaces/'
const NOTIFY_OPTIONS = [
  { value: '', label: 'Off' },
  { value: 'critical', label: 'Critical only' },
  { value: 'high', label: 'High and critical' },
  { value: 'medium', label: 'Medium and above' },
  { value: 'low', label: 'Every item' },
]

const store = useGoogleChatWebhooksStore()
const hooks = computed(() => store.byAgent[props.agentName] || [])
const view = computed(() => {
  if (store.hasLoaded[props.agentName]) return 'loaded'
  return store.loadError[props.agentName] ? 'failed' : 'loading'
})
const loadErrorText = computed(() => apiErrorMessage(store.loadError[props.agentName], ''))

const drafts = reactive({})
const replacing = reactive({})
const replaceError = reactive({})
const busy = reactive({})
const notice = reactive({})
const rowError = reactive({})
const confirmRemove = ref('')
const cancelRemoveBtn = ref(null)

function draftFrom(hook) {
  return { message_prefix: hook.message_prefix || '', notify_min_priority: hook.notify_min_priority || '', prefixError: '' }
}

function isDirty(hook) {
  const d = drafts[hook.name]
  return !!d && (d.message_prefix !== (hook.message_prefix || '') ||
    d.notify_min_priority !== (hook.notify_min_priority || ''))
}

// Keep a draft per binding; a refresh never overwrites what the person is editing (principle 5).
watch(hooks, (list) => {
  for (const hook of list) {
    if (!drafts[hook.name] || !isDirty(hook)) drafts[hook.name] = draftFrom(hook)
  }
}, { immediate: true })

function suggestedName() {
  const taken = new Set(hooks.value.map(h => h.name))
  if (!taken.has('alerts')) return 'alerts'
  for (let i = 2; i <= MAX_WEBHOOKS + 1; i++) if (!taken.has(`alerts-${i}`)) return `alerts-${i}`
  return ''
}

const form = reactive({ name: 'alerts', webhook_url: '', message_prefix: '', nameError: '', urlError: '', prefixError: '' })
const adding = ref(false)
const addError = ref('')

function prefixProblem(value) {
  if (/[\r\n]/.test(value)) return 'Keep the prefix on one line.'
  if (value.trim().length > PREFIX_MAX) return `Keep the prefix to ${PREFIX_MAX} characters or fewer.`
  return ''
}

function urlProblem(value) {
  const v = (value || '').trim()
  if (!v) return 'Paste the webhook URL from the space\'s Webhooks page.'
  if (!v.startsWith(URL_START)) return `That isn't a Google Chat webhook URL. It should start with ${URL_START}`
  return ''
}

async function load() {
  await store.fetch(props.agentName)
}

async function add() {
  form.nameError = NAME_RE.test(form.name) ? '' : 'Use 1-40 lowercase letters, digits or hyphens, for example: alerts'
  if (!form.nameError && hooks.value.some(h => h.name === form.name)) {
    form.nameError = 'A webhook with this name exists. Pick another name, or use Replace URL on it.'
  }
  form.urlError = urlProblem(form.webhook_url)
  form.prefixError = prefixProblem(form.message_prefix)
  if (form.nameError || form.urlError || form.prefixError) return
  adding.value = true
  addError.value = ''
  try {
    const name = form.name
    await store.save(props.agentName, name, {
      webhook_url: form.webhook_url.trim(),
      message_prefix: form.message_prefix.trim(),
    })
    form.webhook_url = ''
    form.message_prefix = ''
    form.name = suggestedName()
    notice[name] = 'Webhook added. Press Send test to check it.'
  } catch (e) {
    addError.value = apiErrorMessage(e, "Couldn't add the webhook. Check the URL and try again.")
  } finally {
    adding.value = false
  }
}

async function run(hook, kind, fn) {
  busy[hook.name] = kind
  rowError[hook.name] = ''
  notice[hook.name] = ''
  try {
    await fn()
  } catch (e) {
    rowError[hook.name] = apiErrorMessage(e, 'That did not work. Try again.')
  } finally {
    busy[hook.name] = ''
  }
}

function saveSettings(hook) {
  const d = drafts[hook.name]
  d.prefixError = prefixProblem(d.message_prefix)
  if (d.prefixError) return
  return run(hook, 'save', async () => {
    await store.save(props.agentName, hook.name, {
      message_prefix: d.message_prefix.trim(),
      notify_min_priority: d.notify_min_priority,
    })
    drafts[hook.name] = draftFrom(hooks.value.find(h => h.name === hook.name) || hook)
    notice[hook.name] = 'Saved.'
  })
}

function setEnabled(hook, enabled) {
  return run(hook, 'toggle', () => store.save(props.agentName, hook.name, { enabled }))
}

function sendTest(hook) {
  return run(hook, 'test', async () => {
    await store.test(props.agentName, hook.name)
    notice[hook.name] = 'Test message posted. It tells the space it is a test and to ignore it.'
  })
}

function cancelReplace(hook) {
  delete replacing[hook.name]
  replaceError[hook.name] = ''
}

function replaceUrl(hook) {
  replaceError[hook.name] = urlProblem(replacing[hook.name])
  if (replaceError[hook.name]) return
  return run(hook, 'replace', async () => {
    await store.save(props.agentName, hook.name, { webhook_url: replacing[hook.name].trim() })
    cancelReplace(hook)
    notice[hook.name] = 'URL replaced. Press Send test to check it.'
  })
}

async function askRemove(hook) {
  confirmRemove.value = hook.name
  await nextTick()
  // Safe action first (principle 19).
  const btn = Array.isArray(cancelRemoveBtn.value) ? cancelRemoveBtn.value[0] : cancelRemoveBtn.value
  btn?.$el?.focus?.()
}

function remove(hook) {
  return run(hook, 'remove', async () => {
    await store.remove(props.agentName, hook.name)
    confirmRemove.value = ''
    delete drafts[hook.name]
    if (!form.name) form.name = suggestedName()
  })
}

onMounted(load)
</script>
