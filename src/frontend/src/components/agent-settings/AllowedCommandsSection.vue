<template>
  <!--
    Settings › Guardrails › Commands for everyone (trinity-enterprise#1637).

    The owner names the commands this agent runs in every conversation, also
    for the people whose turns otherwise run none. The list is saved whole:
    adding sends the list plus one entry, removing sends it minus one, and the
    backend answers with the list as it now stands and each entry's state as
    the running agent sees it.

    One footprint, four faces (principles 4/15): a skeleton until the first
    read lands, LoadFailed for a failed first read, the empty copy only after a
    read that SUCCEEDED with no commands, the list otherwise. A failed verb
    stays next to the list (InlineError), or next to the form it came from.
  -->
  <SettingsSection
    title="Commands for everyone"
    description="Commands this agent may run in every conversation, also for shared people, Workspace clients and visitors who otherwise run none."
  >
    <p
      v-if="runtimeNote"
      class="px-4 py-3 text-[12.5px] text-gray-600 dark:text-gray-400"
      data-testid="allowed-commands-runtime-note"
    >{{ runtimeNote }}</p>
    <p
      v-else-if="data && data.supported === false"
      class="px-4 py-3 text-[12.5px] text-gray-600 dark:text-gray-400"
      data-testid="allowed-commands-image-note"
    >This agent's image does not check allowed commands yet. Update the image and restart the agent.</p>

    <div class="px-4 py-3" data-testid="allowed-commands">
      <div class="min-h-[64px]">
        <div v-if="state === 'loading'" data-testid="allowed-commands-loading" aria-busy="true">
          <SkeletonLoader variant="rows" :count="2" height="40px" gap="8px" />
          <span class="sr-only">Loading the allowed commands…</span>
        </div>

        <div v-else-if="state === 'failed'" data-testid="allowed-commands-failed">
          <LoadFailed dense title="Couldn't load the allowed commands" :detail="loadError" @retry="load" />
        </div>

        <p
          v-else-if="state === 'empty'"
          class="text-sm text-gray-900 dark:text-gray-100"
          data-testid="allowed-commands-empty"
        >No commands yet. People who cannot run commands on this agent get answers without them.</p>

        <ul
          v-else
          class="max-h-96 overflow-y-auto divide-y divide-gray-200 dark:divide-gray-750 rounded-md border border-gray-200 dark:border-gray-750"
          aria-label="Commands allowed for everyone"
        >
          <li
            v-for="(entry, index) in entries"
            :key="lineOf(entry)"
            class="flex flex-col gap-2 px-3 py-2 sm:flex-row sm:items-start sm:justify-between sm:gap-4"
            data-testid="allowed-commands-entry"
          >
            <div class="min-w-0 sm:flex-1">
              <p class="break-all font-mono text-[12.5px] text-gray-900 dark:text-gray-100">{{ lineOf(entry) }}</p>
              <p v-if="entry.folders && entry.folders.length" class="mt-0.5 text-[12.5px] text-gray-600 dark:text-gray-400">
                Only the owner changes files in {{ entry.folders.join(' and ') }}
              </p>
            </div>
            <div class="flex flex-none flex-wrap items-center gap-2">
              <BaseBadge v-if="badgeOf(entry)" :variant="badgeOf(entry).variant" size="sm">{{ badgeOf(entry).text }}</BaseBadge>
              <BaseButton
                variant="ghost"
                size="sm"
                :disabled="saving"
                :aria-label="`Remove ${lineOf(entry)}`"
                data-testid="allowed-commands-remove"
                @click="askRemove(index)"
              >Remove</BaseButton>
            </div>
          </li>
        </ul>
      </div>

      <div v-if="listError" class="mt-3" data-testid="allowed-commands-error">
        <InlineError :message="listError" @dismiss="listError = ''" />
      </div>

      <div class="mt-3 flex flex-wrap items-center gap-3">
        <BaseButton
          variant="secondary"
          size="sm"
          :disabled="!data || atLimit || saving"
          data-testid="allowed-commands-add"
          @click="openDialog"
        >Allow a command</BaseButton>
        <span v-if="atLimit" class="text-[12.5px] text-gray-600 dark:text-gray-400">
          At most {{ maxEntries }} commands can be allowed.
        </span>
      </div>
    </div>
  </SettingsSection>

  <BaseModal v-model="dialogOpen" :labelledby="dialogTitleId" :close-on-backdrop="false" @close="closeDialog">
    <form class="space-y-4" @submit.prevent="add">
      <h3 :id="dialogTitleId" class="text-lg font-semibold text-gray-900 dark:text-gray-100">Allow a command for everyone</h3>
      <p class="text-[12.5px] text-gray-700 dark:text-gray-300" data-testid="allowed-commands-warning">
        This command will run for anyone who can talk to the agent. Read the script first: an argument must
        never become code, a shell command, a URL or a file path without a check. A program also loads code
        from the folder the command starts in, so have the script change to its own folder first (for Python,
        run it with -P).
      </p>
      <BaseInput
        v-model="form.program"
        label="Program or interpreter"
        help="A path inside the agent, for example resources/search/run.sh or venv/bin/python."
        data-testid="allowed-commands-program"
      />
      <BaseInput
        v-model="form.script"
        label="Script"
        help="Only when the first field is an interpreter, for example tools/search.py."
        data-testid="allowed-commands-script"
      />
      <BaseInput
        v-model="form.options"
        label="Fixed options"
        help="Optional: words that must always follow, for example --json."
        data-testid="allowed-commands-options"
      />
      <div v-if="saveError" data-testid="allowed-commands-save-error">
        <InlineError :message="saveError" @dismiss="saveError = ''" />
      </div>
      <div class="flex justify-end gap-2">
        <BaseButton variant="secondary" :disabled="saving" data-testid="allowed-commands-cancel" @click="closeDialog">Cancel</BaseButton>
        <BaseButton
          type="submit"
          :disabled="!form.program.trim()"
          :loading="saving"
          loading-label="Allowing…"
          data-testid="allowed-commands-save"
        >Allow</BaseButton>
      </div>
    </form>
  </BaseModal>

  <ConfirmDialog
    :visible="removing !== null"
    title="Remove this command"
    message="Remove this command? People without command access can no longer run it. This applies to the next command."
    confirm-text="Remove"
    @confirm="remove"
    @cancel="removing = null"
  />
</template>

<script setup>
import { computed, onMounted, reactive, ref, useId, watch } from 'vue'
import { useAgentsStore } from '../../stores/agents'
import { useAgentRestartStore } from '../../stores/agentRestart'
import { runtimeHasHooks } from '../../utils/guardrailEvents'
import { viewState } from '../../utils/loadingState'
import SettingsSection from './SettingsSection.vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseInput from '../base/BaseInput.vue'
import BaseModal from '../base/BaseModal.vue'
import ConfirmDialog from '../ConfirmDialog.vue'
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import SkeletonLoader from '../SkeletonLoader.vue'

const props = defineProps({
  agentName: { type: String, required: true },
  // The agent's runtime as the page knows it (`agent.runtime`).
  runtime: { type: String, default: '' },
  notify: { type: Function, default: null },
})

const agentsStore = useAgentsStore()
const restartStore = useAgentRestartStore()

// ---- the list ---------------------------------------------------------------
const data = ref(null)
const loadError = ref('')
const listError = ref('')
const saving = ref(false)

const entries = computed(() => data.value?.entries || [])
const state = computed(() => viewState({
  hasLoaded: !!data.value, error: loadError.value, count: entries.value.length,
}).state)
const maxEntries = computed(() => data.value?.limits?.max_entries ?? 20)
const atLimit = computed(() => entries.value.length >= maxEntries.value)

const RUNTIME_NAMES = { 'gemini-cli': 'Gemini CLI', gemini: 'Gemini CLI', codex: 'Codex', opencode: 'OpenCode' }
// The list is applied by the turn guard (`hooks/turn-tier-guard.py`). A runtime
// with no guardrail hooks refuses a turn that cannot run commands before it
// starts (`agent_server/services/turn_scope.py`), so no list applies. OpenCode
// runs the other hooks through its bridge but not that one: it still refuses
// such a turn before it starts (`hooks/opencode-bridge.py::EXEMPT_SCRIPTS`).
const runtimeNote = computed(() => {
  const runtime = String(props.runtime || '').toLowerCase()
  if (runtimeHasHooks(props.runtime) && runtime !== 'opencode') return ''
  const name = RUNTIME_NAMES[runtime] || 'another runtime'
  return `This agent runs on ${name}. Conversations that cannot run commands are refused there, so this list has no effect.`
})

const UNUSABLE = {
  needs_script: 'it is a shell or an interpreter with no script',
  launcher: 'it starts other programs',
  config_first: 'before its script starts, it reads files from a folder that is not locked',
  in_home: "its folder is the agent's whole home",
}
const FROM_OUTSIDE = 'its folder can be changed from outside'

function lineOf(entry) {
  return [entry.program, entry.script, ...(entry.options || [])].filter(Boolean).join(' ')
}

/** The entry's state as one badge, or null when the running agent gave none. */
function badgeOf(entry) {
  if (!data.value?.running || data.value.applied === false) {
    return { text: 'Applies when the agent starts', variant: 'neutral' }
  }
  if (entry.state === 'ok') return { text: 'Active', variant: 'success' }
  if (entry.state === 'missing') return { text: 'File not found in the agent', variant: 'warning' }
  if (!entry.state) return null
  return { text: `Cannot be used: ${UNUSABLE[entry.state] || FROM_OUTSIDE}`, variant: 'danger' }
}

function accept(view) {
  data.value = view
  loadError.value = ''
  restartStore.report(props.agentName, 'allowed-commands', 'Allowed commands', !!view.restart_required)
}

function messageOf(err, fallback) {
  const detail = err?.response?.data?.detail
  if (detail && typeof detail === 'object') return detail.message || fallback
  return detail || err?.message || fallback
}

// Each read and save is for one agent at one moment: an answer that arrives
// after the page moved to another agent, or after a newer read, is dropped.
let ticket = 0

async function load() {
  const mine = ++ticket
  try {
    const view = await agentsStore.getAllowedCommands(props.agentName)
    if (mine === ticket) accept(view)
  } catch (err) {
    if (mine !== ticket) return
    // With a list on screen a failed refresh keeps it and says so.
    if (data.value) listError.value = "Couldn't refresh the allowed commands. This is the last list that loaded."
    else loadError.value = messageOf(err, 'Request failed')
  }
}

function plain(entry) {
  return { program: entry.program, script: entry.script || null, options: [...(entry.options || [])] }
}

/** Save the whole list. Returns the new view, or null after showing why not. */
async function save(next, onError) {
  saving.value = true
  const mine = ++ticket
  try {
    const view = await agentsStore.setAllowedCommands(props.agentName, next, data.value?.seq)
    if (mine !== ticket) return null
    accept(view)
    return view
  } catch (err) {
    if (mine !== ticket) return null
    onError(messageOf(err, "Couldn't save the allowed commands."))
    // The list was changed somewhere else: show what is stored now.
    if (err?.response?.data?.detail?.code === 'allowed_commands_changed') load()
    return null
  } finally {
    saving.value = false
  }
}

// ---- allow a command ---------------------------------------------------------
const dialogOpen = ref(false)
const dialogTitleId = useId()
const form = reactive({ program: '', script: '', options: '' })
const saveError = ref('')

function openDialog() {
  Object.assign(form, { program: '', script: '', options: '' })
  saveError.value = ''
  dialogOpen.value = true
}
function closeDialog() {
  dialogOpen.value = false
}

async function add() {
  if (!form.program.trim() || saving.value) return
  saveError.value = ''
  const entry = {
    program: form.program.trim(),
    script: form.script.trim() || null,
    options: form.options.trim() ? form.options.trim().split(/\s+/) : [],
  }
  const view = await save([...entries.value.map(plain), entry], (message) => { saveError.value = message })
  if (!view) return
  closeDialog()
  const live = view.running && view.applied !== false
  props.notify?.(live ? 'Command allowed. It applies to the next command.' : 'Saved. It applies when the agent starts.', 'success')
}

// ---- remove ------------------------------------------------------------------
const removing = ref(null)

function askRemove(index) {
  listError.value = ''
  removing.value = index
}

async function remove() {
  const index = removing.value
  removing.value = null
  if (index === null) return
  const view = await save(entries.value.filter((_, i) => i !== index).map(plain), (message) => { listError.value = message })
  if (!view) return
  const live = view.running && view.applied !== false
  props.notify?.(live ? 'Command removed. This applies to the next command.' : 'Command removed. This applies when the agent restarts.', 'success')
}

function reload() {
  ticket += 1
  saving.value = false
  data.value = null
  loadError.value = ''
  listError.value = ''
  load()
}
onMounted(reload)
watch(() => props.agentName, reload)
// A restart finished: the agent now holds what is stored, so read it again.
watch(() => restartStore.epochFor(props.agentName), () => { if (data.value) load() })
</script>
