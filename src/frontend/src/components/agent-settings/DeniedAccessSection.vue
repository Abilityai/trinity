<template>
  <!--
    Settings › Guardrails › Kept for the owner (trinity-enterprise#1636).

    The owner names files, folders and tools that no other person's turn may
    use. Same shape as "Commands for everyone" beside it: the list is saved
    whole, with the counter of the list that was changed.

    A stored list always binds. Where the setting is not offered (`offered`
    false) there is nothing to edit, so the section shows only while a list is
    stored, with how many entries it has and Remove; it never moves the pane of
    an agent that has none.

    A runtime that cannot hold one turn to a list refuses every such turn
    instead, so the first entry there asks before it is saved.
  -->
  <SettingsSection
    v-if="offered || active"
    title="Kept for the owner"
    description="Files, folders and tools only you and admins can use through this agent."
  >
    <div class="px-4 py-3" data-testid="denied-access">
      <p v-if="runtimeNote" class="mb-3 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="denied-access-runtime-note">{{ runtimeNote }}</p>

      <p v-else-if="imageTooOld" class="mb-3 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="denied-access-image-note">
        This agent's image does not know this list yet, so its conversations are not held to it. Update the image and restart the agent.
      </p>

      <div v-if="!offered" class="flex flex-wrap items-center justify-between gap-3">
        <p class="text-sm text-gray-900 dark:text-gray-100" data-testid="denied-access-active">{{ activeText }}</p>
        <BaseButton variant="secondary" size="sm" :disabled="saving" data-testid="denied-access-clear" @click="askClear">Remove the list</BaseButton>
      </div>

      <template v-else>
        <div class="min-h-[64px]">
          <div v-if="state === 'loading'" data-testid="denied-access-loading" aria-busy="true">
            <SkeletonLoader variant="rows" :count="2" height="40px" gap="8px" />
            <span class="sr-only">Loading what is kept for the owner…</span>
          </div>

          <div v-else-if="state === 'failed'" data-testid="denied-access-failed">
            <LoadFailed dense title="Couldn't load this list" :detail="loadError" @retry="load" />
          </div>

          <div v-else-if="data.readable === false" class="flex flex-wrap items-center justify-between gap-3" data-testid="denied-access-unreadable">
            <p class="min-w-0 text-sm text-gray-900 dark:text-gray-100 sm:flex-1">
              The stored list cannot be read, so everyone but you and admins is refused. Remove it and add your entries again.
            </p>
            <BaseButton variant="secondary" size="sm" :disabled="saving" data-testid="denied-access-clear" @click="askClear">Remove the list</BaseButton>
          </div>

          <p v-else-if="state === 'empty'" class="text-sm text-gray-900 dark:text-gray-100" data-testid="denied-access-empty">
            Nothing is kept. People with a seat can reach every file and tool this agent has.
          </p>

          <ul
            v-else
            class="max-h-96 overflow-y-auto divide-y divide-gray-200 dark:divide-gray-750 rounded-md border border-gray-200 dark:border-gray-750"
            aria-label="Files and tools kept for the owner"
          >
            <li
              v-for="entry in entries"
              :key="`${entry.kind}:${entry.name}`"
              class="flex flex-col gap-2 px-3 py-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4"
              data-testid="denied-access-entry"
            >
              <p class="min-w-0 break-all font-mono text-[12.5px] text-gray-900 dark:text-gray-100 sm:flex-1">{{ entry.name }}</p>
              <div class="flex flex-none flex-wrap items-center gap-2">
                <BaseBadge v-for="badge in badgesOf(entry)" :key="badge.text" :variant="badge.variant" size="sm">{{ badge.text }}</BaseBadge>
                <BaseButton
                  variant="ghost"
                  size="sm"
                  :disabled="saving"
                  :aria-label="`Remove ${entry.name}`"
                  data-testid="denied-access-remove"
                  @click="askRemove(entry)"
                >Remove</BaseButton>
              </div>
            </li>
          </ul>
        </div>

        <div class="mt-3 flex flex-wrap items-center gap-3">
          <BaseButton
            variant="secondary"
            size="sm"
            :disabled="!data || data.readable === false || saving"
            data-testid="denied-access-add"
            @click="openDialog"
          >Keep a file or tool</BaseButton>
        </div>
      </template>

      <div v-if="listError" class="mt-3" data-testid="denied-access-error">
        <InlineError :message="listError" @dismiss="listError = ''" />
      </div>

      <p class="mt-3 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="denied-access-limit">{{ LIMIT }}</p>
    </div>
  </SettingsSection>

  <BaseModal v-model="dialogOpen" :labelledby="dialogTitleId" :close-on-backdrop="false" @close="closeDialog">
    <form class="space-y-4" @submit.prevent="add">
      <h3 :id="dialogTitleId" class="text-lg font-semibold text-gray-900 dark:text-gray-100">Keep a file or tool for yourself</h3>
      <BaseSelect v-model="form.kind" label="What" data-testid="denied-access-kind">
        <option value="path">File or folder</option>
        <option value="tool">Tool</option>
      </BaseSelect>
      <BaseInput v-model="form.name" :label="FIELD[form.kind].label" :help="FIELD[form.kind].help" data-testid="denied-access-name" />
      <p v-if="stopsPeople" class="text-[12.5px] text-gray-700 dark:text-gray-300" data-testid="denied-access-stops">{{ stopsText }}</p>
      <div v-if="saveError" data-testid="denied-access-save-error">
        <InlineError :message="saveError" @dismiss="saveError = ''" />
      </div>
      <div class="flex justify-end gap-2">
        <BaseButton variant="secondary" :disabled="saving" data-testid="denied-access-cancel" @click="closeDialog">Cancel</BaseButton>
        <BaseButton type="submit" :disabled="!form.name.trim()" :loading="saving" loading-label="Saving…" data-testid="denied-access-save">
          {{ stopsPeople ? 'Keep it and stop those messages' : 'Keep it' }}
        </BaseButton>
      </div>
    </form>
  </BaseModal>

  <ConfirmDialog
    :visible="confirming !== null"
    :title="confirming?.entry ? 'Remove this entry' : 'Remove the list'"
    :message="confirming?.entry
      ? `Remove ${confirming.entry.name}? Everyone who can use this agent in full can reach it again.`
      : 'Remove the whole list? Everyone who can use this agent in full can reach those files and tools again.'"
    confirm-text="Remove"
    @confirm="confirmed"
    @cancel="confirming = null"
  />
</template>

<script setup>
import { computed, onMounted, reactive, ref, useId, watch } from 'vue'
import { useAgentsStore } from '../../stores/agents'
import { useAgentRestartStore } from '../../stores/agentRestart'
import { viewState } from '../../utils/loadingState'
import SettingsSection from './SettingsSection.vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseInput from '../base/BaseInput.vue'
import BaseModal from '../base/BaseModal.vue'
import BaseSelect from '../base/BaseSelect.vue'
import ConfirmDialog from '../ConfirmDialog.vue'
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import SkeletonLoader from '../SkeletonLoader.vue'

const props = defineProps({
  agentName: { type: String, required: true },
  // Can the list be edited here? Without it a stored list can only be removed.
  offered: { type: Boolean, default: false },
  notify: { type: Function, default: null },
})

const LIMIT = 'This blocks commands that name a listed path or tool; a determined shell user can get around it. '
  + "Give the agent read-only vendor keys, and no Trinity user key other than the agent's own."
const FIELD = {
  path: { label: 'File or folder', help: 'A path inside the agent, for example data/payroll or notes.txt. A folder covers everything in it.' },
  tool: { label: 'Tool', help: 'A tool name such as WebFetch, or an MCP server such as mcp__crm for all of its tools.' },
}
const RUNTIME_NAMES = { 'gemini-cli': 'Gemini CLI', gemini: 'Gemini CLI', codex: 'Codex', opencode: 'OpenCode' }

const agentsStore = useAgentsStore()
const restartStore = useAgentRestartStore()

// ---- the list ---------------------------------------------------------------
const data = ref(null)        // the owner's view of the list (`offered`)
const summary = ref(null)     // { active, entries }: all there is where it is not offered
const loadError = ref('')
const listError = ref('')
const saving = ref(false)

const active = computed(() => summary.value?.active === true)
const activeText = computed(() => {
  const n = summary.value?.entries || 0
  return n ? `A list is active (${n} ${n === 1 ? 'entry' : 'entries'}).` : 'A list is active, but it cannot be read.'
})
const entries = computed(() => [
  ...(data.value?.paths || []).map((p) => ({ kind: 'path', name: p.path, found: p.found })),
  ...(data.value?.tools || []).map((t) => ({ kind: 'tool', name: t })),
])
const state = computed(() => viewState({
  hasLoaded: !!data.value, error: loadError.value, count: entries.value.length,
}).state)

const runtimeName = computed(() =>
  RUNTIME_NAMES[String(data.value?.runtime || '').toLowerCase()] || "this agent's runtime")
const holdsTurns = computed(() => data.value?.holds_turns !== false)
const runtimeNote = computed(() => {
  if (!props.offered || holdsTurns.value || !entries.value.length) return ''
  return `On ${runtimeName.value}, only you and admins can use this agent while this list has entries.`
})
const imageTooOld = computed(() => data.value?.supported === false && entries.value.length > 0)
// The first entry on such a runtime stops other people's messages: say so first.
const stopsPeople = computed(() => !!data.value && !holdsTurns.value && !entries.value.length)
const stopsText = computed(() => {
  const names = data.value?.stopped_schedules || []
  const shown = names.slice(0, 5).join(', ')
  const more = names.length > 5 ? ` and ${names.length - 5} more` : ''
  return `On ${runtimeName.value}, only you and admins can use this agent while this list has entries.`
    + (names.length ? ` These schedules stop too: ${shown}${more}.` : '')
})

function badgesOf(entry) {
  const badges = []
  if (entry.found === false) badges.push({ text: 'Not in the agent now', variant: 'neutral' })
  if (!holdsTurns.value) return badges
  if (!data.value.running) badges.push({ text: 'Applies when the agent starts', variant: 'neutral' })
  else if (data.value.applied) badges.push({ text: 'Active', variant: 'success' })
  else badges.push({ text: 'Not applied in chats yet', variant: 'warning' })
  return badges
}

function accept(view) {
  data.value = view
  loadError.value = ''
  restartStore.report(props.agentName, 'denied-access', 'Files and tools kept for the owner', !!view.restart_required)
}

function messageOf(err, fallback) {
  const detail = err?.response?.data?.detail
  if (detail && typeof detail === 'object') return detail.message || fallback
  return detail || err?.message || fallback
}

// An answer that arrives after the page moved to another agent, or after a
// newer read, is dropped.
let ticket = 0

async function load() {
  const mine = ++ticket
  try {
    if (!props.offered) {
      const view = await agentsStore.getToolAccess(props.agentName)
      if (mine === ticket) summary.value = view?.denied_access || null
      return
    }
    const view = await agentsStore.getDeniedAccess(props.agentName)
    if (mine === ticket) accept(view)
  } catch (err) {
    // Not offered: Tool access above reads the same route and says that it failed.
    if (mine !== ticket || !props.offered) return
    if (data.value) listError.value = "Couldn't refresh this list. This is the last one that loaded."
    else loadError.value = messageOf(err, 'Request failed')
  }
}

/** One change to the list. Returns the new view, or null after showing why not. */
async function change(request, onError) {
  saving.value = true
  const mine = ++ticket
  try {
    const view = await request()
    if (mine !== ticket) return null
    if (props.offered) accept(view)
    else summary.value = { active: false, entries: 0 }
    return view
  } catch (err) {
    if (mine !== ticket) return null
    onError(messageOf(err, "Couldn't save this list."))
    // The list was changed somewhere else: show what is stored now.
    if (err?.response?.data?.detail?.code === 'denied_access_changed') load()
    return null
  } finally {
    // Whatever was read meanwhile: a read takes the ticket, not the buttons.
    saving.value = false
  }
}

const namesOf = (list, kind) => list.filter((e) => e.kind === kind).map((e) => e.name)
function save(next, onError) {
  const seq = data.value?.seq
  return change(() => agentsStore.setDeniedAccess(
    props.agentName, { paths: namesOf(next, 'path'), tools: namesOf(next, 'tool') }, seq), onError)
}
const say = (words) => props.notify?.(words, 'success')

// ---- add ---------------------------------------------------------------------
const dialogOpen = ref(false)
const dialogTitleId = useId()
const form = reactive({ kind: 'path', name: '' })
const saveError = ref('')

function openDialog() {
  Object.assign(form, { kind: 'path', name: '' })
  saveError.value = ''
  dialogOpen.value = true
}
function closeDialog() {
  dialogOpen.value = false
}

async function add() {
  if (!form.name.trim() || saving.value) return
  saveError.value = ''
  const view = await save([...entries.value, { kind: form.kind, name: form.name.trim() }],
    (message) => { saveError.value = message })
  if (!view) return
  closeDialog()
  if (view.supported === false) say('Saved. It applies in conversations once the image is updated and the agent restarts.')
  else if (view.restart_required) say('Saved. Other people cannot use this agent until it restarts.')
  else say(view.running ? 'Kept for you and admins. It applies to the next message.' : 'Saved. It applies when the agent starts.')
}

// ---- remove ------------------------------------------------------------------
const confirming = ref(null)   // { entry } for one entry, {} for the whole list

function askRemove(entry) {
  listError.value = ''
  confirming.value = { entry }
}
function askClear() {
  listError.value = ''
  confirming.value = {}
}

async function confirmed() {
  const { entry } = confirming.value || {}
  confirming.value = null
  const onError = (message) => { listError.value = message }
  const view = entry
    ? await save(entries.value.filter((e) => !(e.kind === entry.kind && e.name === entry.name)), onError)
    : await change(() => agentsStore.clearDeniedAccess(props.agentName), onError)
  if (!view) return
  say(view.restart_required
    ? 'Removed. It applies when the agent restarts.'
    : 'Removed. This applies to the next message.')
}

function reload() {
  ticket += 1
  saving.value = false
  data.value = null
  summary.value = null
  loadError.value = ''
  listError.value = ''
  confirming.value = null
  dialogOpen.value = false
  load()
}
onMounted(reload)
watch(() => [props.agentName, props.offered], reload)
// A restart finished: the agent now holds what is stored, so read it again.
watch(() => restartStore.epochFor(props.agentName), () => { if (data.value) load() })
</script>
