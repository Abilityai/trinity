<template>
  <!-- `embedded` (trinity-enterprise#890): inside Settings › Guardrails the
       row supplies the title and the restart note goes to the page banner. -->
  <div :class="embedded ? '' : 'p-6'">
    <div :class="embedded ? '' : 'mb-6'">
      <template v-if="!embedded">
        <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-2">Guardrails</h3>
        <p class="text-sm text-gray-500 dark:text-gray-400 mb-4">
          Per-agent execution caps. Leave a field blank to inherit the platform default.
          Changes require an agent restart to take effect.
        </p>
      </template>

      <!-- Loading State -->
      <div v-if="loading" class="text-center py-4">
        <div class="animate-spin rounded-full h-8 w-8 border-b-2 border-action-primary-500 mx-auto"></div>
        <p class="mt-2 text-sm text-gray-500 dark:text-gray-400">Loading guardrails...</p>
      </div>

      <form v-else @submit.prevent="save" class="space-y-5 max-w-md">
        <div>
          <label for="gr-max-turns-chat" class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
            Max turns (chat)
          </label>
          <input
            id="gr-max-turns-chat"
            v-model.number="maxTurnsChat"
            type="number"
            :min="MIN_TURNS"
            :max="MAX_TURNS"
            :placeholder="`${DEFAULT_TURNS} (default)`"
            :disabled="saving"
            class="w-full px-3 py-2 text-sm rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 focus:ring-action-primary-500 focus:border-action-primary-500 disabled:opacity-50"
          />
          <p class="mt-1 text-xs text-gray-500 dark:text-gray-400">
            Maximum Claude turns per interactive chat message ({{ MIN_TURNS }}–{{ MAX_TURNS }}).
          </p>
        </div>

        <div>
          <label for="gr-max-turns-task" class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
            Max turns (task)
          </label>
          <input
            id="gr-max-turns-task"
            v-model.number="maxTurnsTask"
            type="number"
            :min="MIN_TURNS"
            :max="MAX_TURNS"
            :placeholder="`${DEFAULT_TURNS} (default)`"
            :disabled="saving"
            class="w-full px-3 py-2 text-sm rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 focus:ring-action-primary-500 focus:border-action-primary-500 disabled:opacity-50"
          />
          <p class="mt-1 text-xs text-gray-500 dark:text-gray-400">
            Maximum Claude turns per scheduled/cron task ({{ MIN_TURNS }}–{{ MAX_TURNS }}). Raise this for long-running jobs.
          </p>
        </div>

        <p v-if="errorMessage" class="text-sm text-status-danger-600 dark:text-status-danger-400">
          {{ errorMessage }}
        </p>

        <div class="flex items-center space-x-3">
          <button
            type="submit"
            :disabled="saving"
            class="px-4 py-2 text-sm font-medium rounded-lg bg-action-primary-600 hover:bg-action-primary-700 text-white disabled:opacity-50"
          >
            {{ saving ? 'Saving...' : 'Save' }}
          </button>
        </div>

        <!-- ent#926: channel and public-link visitors (Slack, Telegram, WhatsApp,
             a public link, voice). Saved on change and read live per turn, so
             no restart. People the agent is shared with never get the shell. -->
        <div class="space-y-1" data-testid="guardrails-visitor-shell">
          <BaseToggle
            :model-value="visitorShell"
            label="Channel and public visitors may run commands"
            aria-label="Channel and public visitors may run commands"
            :disabled="savingVisitor || saving"
            @update:model-value="setVisitorShell"
          />
          <p :class="HELP_CLASS">
            On: conversations from channels, public links and connector keys can use the shell,
            and a Gemini or Codex agent answers them. The shell reaches everything the agent can, so leave this
            off unless you trust those visitors with the agent. Off (the default for new
            agents): they get answers without running commands. A visitor's conversation cannot
            set up schedules, loops, reminders, events or event subscriptions, but with the shell
            a visitor can leave work behind that sets them up after the conversation ends. People
            you share the agent with never run commands{{ seatsAvailable ? ', except people seated on it (below)' : '' }}.
            Applies to the next message. <span v-if="visitorRefusedOnRuntime" data-testid="guardrails-visitor-opencode-note">{{ OPENCODE_VISITOR_NOTE }}</span>
          </p>
        </div>

        <!-- trinity-enterprise#1318, #1622: a person seated on the agent
             (a viewer excepted) has it work in full for them. Saved on change
             and read live per turn, so no restart. Shown only where people can
             be seated on agents. -->
        <div v-if="seatsAvailable" class="space-y-1" data-testid="guardrails-seat-reach">
          <BaseToggle
            :model-value="seatReach"
            label="Seated people get the agent in full"
            aria-label="Seated people get the agent in full"
            :disabled="savingSeatReach || saving"
            @update:model-value="setSeatReach"
          />
          <p :class="HELP_CLASS">
            On: people seated on this agent as primary, approver or collaborator can have it run
            commands, its own playbooks and the tools you added, also on a Gemini, Codex or OpenCode
            agent and when another agent calls it during their turn. A viewer seat gives none of this.
            During their turn the agent still cannot use Trinity to change its settings,
            credentials, instructions or sharing, or to set up loops and reminders. It can set up a
            schedule for them on this agent; the schedule is theirs and ends with the seat. The
            shell reaches everything the agent can: its own files, which it can also edit (its
            instructions and .env included), and the agent's own key, so on means you trust these
            people with what the agent can reach. Off: they get what anyone else you
            share the agent with gets: answers, with no commands but those you allow for everyone.
            A Gemini, Codex or OpenCode agent refuses their messages. Applies to the next message.
          </p>
          <!-- trinity-enterprise#1621: the one way the reach goes past the
               agent itself; its own paragraph, no warning colour. -->
          <p :class="HELP_CLASS">
            A Trinity user key in an agent's environment gives every seated person with reach that
            key's role on the whole instance; keep only the agent's own key there.
          </p>
        </div>
      </form>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { useAgentsStore } from '../stores/agents'
import { useEnterpriseStore } from '../stores/enterprise'
import BaseToggle from './base/BaseToggle.vue'
import { HELP_CLASS } from './base/fieldClasses'

const props = defineProps({
  agentName: {
    type: String,
    required: true
  },
  // Toast callback from the parent view (matches Read-Only / Resource limit pattern)
  notify: {
    type: Function,
    default: null
  },
  embedded: {
    type: Boolean,
    default: false
  },
  // abilityai/trinity-enterprise#1818: the agent's runtime, for the visitor
  // switch's OpenCode sentence. Empty when the caller does not know it.
  runtime: {
    type: String,
    default: ''
  }
})

// trinity-enterprise#890: a save needs a restart to apply, so the pane hears
// about it and reports it to the one restart banner.
const emit = defineEmits(['saved'])

const MIN_TURNS = 1
const MAX_TURNS = 500
const DEFAULT_TURNS = 200

const agentsStore = useAgentsStore()
const enterprise = useEnterpriseStore()

const loading = ref(false)
const saving = ref(false)
const errorMessage = ref('')
const maxTurnsChat = ref(null)
const maxTurnsTask = ref(null)
// Preserve out-of-scope overrides (execution_timeout_sec, *_deny lists) set via API
const otherKeys = ref({})
// What is stored now, so the visitor toggle saves exactly that plus its own key
// and never an unsaved edit in the fields above.
const stored = ref({})
// ent#926: off unless stored true (abilityai/trinity-enterprise#1624: new agents start off,
// and the backend reads a missing value as off too).
const visitorShell = ref(false)
const savingVisitor = ref(false)
// abilityai/trinity-enterprise#1818: OpenCode refuses every visitor's turn
// before it starts, whatever the switch says (`turn_scope.require_owner_tier`,
// reason `visitor_cannot_run_on_runtime`): its guard bridge does not run the
// turn guard that holds file tools to a visitor's paths. The switch still
// saves; its description says it has no effect there.
const OPENCODE_VISITOR_NOTE = "This agent runs on OpenCode, which cannot hold a visitor's " +
  "conversation to what a visitor may use, so it refuses every channel and public-link " +
  "visitor's message whatever this switch says. Switch the agent to Claude Code to take " +
  'these conversations.'
const visitorRefusedOnRuntime = computed(() => String(props.runtime || '').toLowerCase() === 'opencode')
// trinity-enterprise#1318: people are seated on agents by an optional module.
// Absent means on; the stored key is `primary_reach`.
const seatsAvailable = computed(() => enterprise.isEntitled('assignments'))
const seatReach = ref(true)
const savingSeatReach = ref(false)

function showToast(message, type = 'success') {
  if (props.notify) props.notify(message, type)
}

async function load() {
  if (!props.agentName) return
  loading.value = true
  errorMessage.value = ''
  try {
    const result = await agentsStore.getGuardrails(props.agentName)
    const g = result?.guardrails || {}
    maxTurnsChat.value = g.max_turns_chat ?? null
    maxTurnsTask.value = g.max_turns_task ?? null
    const { max_turns_chat, max_turns_task, ...rest } = g
    // trinity-enterprise#341: once a tool-access profile is stored, the profile
    // and its tool list belong to Settings › Tool access, and the backend keeps
    // them when this form leaves them out — so a copy taken when this form
    // opened can never write back an older list.
    const copy = { ...g }
    if (rest.tool_access?.profile) {
      for (const key of ['tool_access', 'disallowed_tools']) {
        delete rest[key]
        delete copy[key]  // the visitor toggle's copy too (ent#926)
      }
    }
    // trinity-enterprise#1318: only the seat switch itself sends
    // `primary_reach`. Every other save leaves it out and the backend keeps
    // what is stored, so a copy taken when this form opened can never write an
    // older value back.
    delete rest.primary_reach
    delete copy.primary_reach
    otherKeys.value = rest
    stored.value = copy
    visitorShell.value = g.visitor_shell === true
    seatReach.value = g.primary_reach !== false
  } catch (err) {
    console.error('Failed to load guardrails:', err)
    errorMessage.value = err.response?.data?.detail || 'Failed to load guardrails'
  } finally {
    loading.value = false
  }
}

function validateField(value, label) {
  if (value === null || value === '' || value === undefined) return null
  if (!Number.isInteger(value) || value < MIN_TURNS || value > MAX_TURNS) {
    throw new Error(`${label} must be a whole number between ${MIN_TURNS} and ${MAX_TURNS}`)
  }
  return value
}

async function save() {
  if (saving.value) return
  errorMessage.value = ''

  let chat, task
  try {
    chat = validateField(maxTurnsChat.value, 'Max turns (chat)')
    task = validateField(maxTurnsTask.value, 'Max turns (task)')
  } catch (err) {
    errorMessage.value = err.message
    return
  }

  // Merge managed keys over preserved out-of-scope overrides. A blank field
  // clears that key (inherit platform default).
  const payload = { ...otherKeys.value }
  if (chat !== null) payload.max_turns_chat = chat
  else delete payload.max_turns_chat
  if (task !== null) payload.max_turns_task = task
  else delete payload.max_turns_task

  saving.value = true
  try {
    await agentsStore.setGuardrails(props.agentName, payload)
    showToast('Guardrails saved — restart agent to apply', 'success')
    await load()
    emit('saved', payload)
  } catch (err) {
    const detail = err.response?.data?.detail || 'Failed to save guardrails'
    errorMessage.value = detail
    showToast(detail, 'error')
  } finally {
    saving.value = false
  }
}

async function setVisitorShell(value) {
  if (savingVisitor.value) return
  const previous = visitorShell.value
  visitorShell.value = value
  savingVisitor.value = true
  errorMessage.value = ''
  try {
    const payload = { ...stored.value, visitor_shell: value }
    await agentsStore.setGuardrails(props.agentName, payload)
    stored.value = payload
    otherKeys.value = { ...otherKeys.value, visitor_shell: value }
    showToast(value
      ? 'Channel and public visitors may run commands again'
      : 'Channel and public visitors can no longer run commands', 'success')
  } catch (err) {
    visitorShell.value = previous
    const detail = err.response?.data?.detail || 'Failed to save the visitor setting'
    errorMessage.value = detail
    showToast(detail, 'error')
  } finally {
    savingVisitor.value = false
  }
}

async function setSeatReach(value) {
  if (savingSeatReach.value) return
  const previous = seatReach.value
  seatReach.value = value
  savingSeatReach.value = true
  errorMessage.value = ''
  try {
    await agentsStore.setGuardrails(props.agentName, { ...stored.value, primary_reach: value })
    showToast(value
      ? 'Seated people get the agent in full again'
      : 'Seated people can no longer have the agent run commands', 'success')
  } catch (err) {
    seatReach.value = previous
    const detail = err.response?.data?.detail || 'Failed to save the seated people setting'
    errorMessage.value = detail
    showToast(detail, 'error')
  } finally {
    savingSeatReach.value = false
  }
}

onMounted(() => {
  enterprise.loadFeatureFlags()
  load()
})
watch(() => props.agentName, load)
</script>
