<template>
  <div class="fixed inset-0 z-50 flex items-center justify-center p-4" role="dialog" aria-modal="true" :aria-label="isRoom ? 'Start a room' : 'Start a chat'">
    <div class="absolute inset-0 bg-black/40" @click="$emit('cancel')"></div>

    <div class="relative w-full max-w-md rounded-2xl bg-white dark:bg-gray-900 shadow-xl ring-1 ring-gray-200 dark:ring-gray-800 flex flex-col max-h-[80vh]">
      <div class="shrink-0 px-4 pt-4 pb-3 border-b border-gray-200 dark:border-gray-800">
        <!-- trinity-enterprise#701: a chat is one-to-one, a room has many
             participants — every door says which it opens. -->
        <h2 class="text-sm font-semibold">{{ isRoom ? 'Start a room' : 'Start a chat' }}</h2>
        <p class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
          {{ isRoom ? 'Pick the agents for this room.' : 'Pick an agent to chat with.' }}
        </p>
      </div>

      <div class="flex-1 min-h-0 overflow-y-auto p-2">
        <p v-if="!agents.length" class="px-2 py-6 text-center text-sm text-gray-500 dark:text-gray-400">
          No agents are shared with you yet.
        </p>
        <button
          v-for="a in agents"
          :key="a.name"
          type="button"
          class="w-full flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-left hover:bg-gray-50 dark:hover:bg-gray-800 transition"
          :class="{ 'bg-gray-50 dark:bg-gray-800': selected.includes(a.name) }"
          :role="multiSelect ? 'checkbox' : null"
          :aria-checked="multiSelect ? selected.includes(a.name) : null"
          :aria-pressed="multiSelect ? null : selected.includes(a.name)"
          @click="toggle(a.name)"
        >
          <span
            class="shrink-0 w-4 h-4 rounded border flex items-center justify-center"
            :class="selected.includes(a.name)
              ? 'bg-action-primary-600 border-action-primary-600'
              : 'border-gray-300 dark:border-gray-600'"
          >
            <svg v-if="selected.includes(a.name)" class="w-3 h-3 text-white" fill="none" viewBox="0 0 24 24" stroke="currentColor">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="3" d="M5 13l4 4L19 7" />
            </svg>
          </span>
          <PortalAvatar :name="agentDisplayName(a)" :avatar-url="a.avatar_url" :size="26" />
          <span class="min-w-0">
            <span class="block text-sm truncate">{{ a.name }}</span>
            <span v-if="a.description" class="block text-xs text-gray-500 dark:text-gray-400 truncate">{{ a.description }}</span>
          </span>
        </button>
      </div>

      <p v-if="error" class="shrink-0 px-4 pt-3 text-xs text-status-danger-600 dark:text-status-danger-400">{{ error }}</p>

      <div class="shrink-0 px-4 py-3 border-t border-gray-200 dark:border-gray-800 flex items-center gap-2">
        <!-- The wording stays in the user's vocabulary — they are choosing who
             is in the conversation. Chat mode is single-select (#4353), so its
             count is always one; #2128 hides the room affordance where rooms
             do not exist rather than explaining its absence, since an
             explanation here would put the operator's billing tier in front of
             their customer to no purpose. -->
        <span class="text-xs text-gray-500 dark:text-gray-400 flex-1">
          {{ selected.length === 0 ? 'Nobody selected'
            : isRoom ? `${selected.length} agent${selected.length === 1 ? '' : 's'} in this room`
            : '1 agent' }}
        </span>
        <button
          type="button"
          class="px-3 py-1.5 rounded-lg text-sm text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-800 transition"
          @click="$emit('cancel')"
        >Cancel</button>
        <button
          type="button"
          class="px-3 py-1.5 rounded-lg text-sm font-medium bg-action-primary-600 hover:bg-action-primary-700 text-white disabled:opacity-40 transition"
          :disabled="!selected.length || busy"
          @click="confirm"
        >{{ busy ? 'Starting…' : (isRoom ? 'Start room' : 'Start chat') }}</button>
      </div>
    </div>
  </div>
</template>

<script setup>
/**
 * Agent picker for starting a chat (ent#361).
 *
 * Chat creation used to be implicit — clicking a roster row started one — which
 * meant you could never PLAN to put two agents on a problem, and the header had
 * nobody to show until someone spoke. Selecting is now an explicit act.
 *
 * The one-vs-many distinction IS the mode (ent#701, #4353): chat mode picks one
 * agent and stays a portal thread (which resumes and streams); room mode picks
 * any number and becomes a room (the only substrate that models several agents
 * and @mention-waking). Chat mode used to multi-select and start a room on the
 * second tick — a second door to the thing New room owns — so a chat is
 * single-select whatever `multi` says. This component only reports who was
 * chosen; the caller creates the thread or the room.
 */
import { computed, ref, watch } from 'vue'
import PortalAvatar from './PortalAvatar.vue'
import { applyAgentSelection, collapseSelection } from './portalUtils'
import { agentDisplayName } from '@/utils/agentName'

const props = defineProps({
  agents: { type: Array, default: () => [] },
  busy: { type: Boolean, default: false },
  // Shown in place rather than closing the dialog: dismissing on failure would
  // leave the user guessing whether a chat was created.
  error: { type: String, default: null },
  // #2128 — does this install have rooms at all? A build without that
  // substrate serves no room endpoint, so offering a multi-select there is an
  // affordance that can only ever dead-end.
  //
  // Default FALSE, not true: a caller that forgets to bind gets the surface
  // that works everywhere rather than reintroducing this bug. The component
  // reports who was chosen and nothing else — it says nothing about WHY the
  // affordance is missing, because the viewer here is the operator's customer.
  multi: { type: Boolean, default: false },
  // trinity-enterprise#701: 'chat' (⌘J with nothing on stage — one agent,
  // single-select since #4353) or 'room' (New room — always a room, even with
  // one agent, so people can be seated in it). Room mode needs `multi`.
  mode: { type: String, default: 'chat' },
})
const isRoom = computed(() => props.mode === 'room' && props.multi)
// Multi-select is room mode's alone: a chat is one-to-one by ruling (ent#701),
// so the capability bit enables the room door, never a many-agent "chat".
const multiSelect = computed(() => isRoom.value)
const emit = defineEmits(['confirm', 'cancel'])

const selected = ref([])

function toggle(name) {
  selected.value = applyAgentSelection(selected.value, name, { multi: multiSelect.value })
}

// The capability can flip while the dialog is open — a late roster resolving,
// or the store's self-heal firing on a definitive refusal. Collapse rather than
// leaving a two-agent selection that Start can no longer confirm.
watch(multiSelect, (isMulti) => {
  selected.value = collapseSelection(selected.value, { multi: isMulti })
})

function confirm() {
  if (!selected.value.length) return
  emit('confirm', [...selected.value])
}
</script>
