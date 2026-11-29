<template>
  <!--
    Changes the person's own agent asked the assistant for, over MCP
    (trinity-enterprise#1424). The agent can only propose: each one waits here
    until this person confirms it. Confirm runs exactly what is shown, by id;
    the page sends nothing else. Shown only when there is something waiting,
    in a bounded list, so a full inbox never pushes the conversation away.
  -->
  <section
    v-if="store.proposals.length || note"
    class="shrink-0 border-b border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900"
    data-testid="assistant-proposals"
    aria-label="Waiting for you: changes your agent proposed"
  >
    <p v-if="store.proposals.length" class="px-4 pt-2 text-[12.5px] font-semibold text-gray-900 dark:text-gray-100">
      Waiting for you · {{ store.proposals.length }} from your agent
    </p>
    <p v-if="note" class="px-4 pt-2 text-[12.5px]" :class="note.ok ? 'text-gray-600 dark:text-gray-300' : 'text-status-danger-600 dark:text-status-danger-400'" role="status" data-testid="assistant-proposal-note">{{ note.text }}</p>
    <ul class="max-h-56 overflow-y-auto px-4 py-2 space-y-2">
      <li
        v-for="p in store.proposals"
        :key="p.id"
        class="rounded-lg border border-gray-200 dark:border-gray-700 p-2.5 space-y-1.5 text-[12.5px]"
        :data-testid="`assistant-proposal-${p.id}`"
      >
        <p class="font-medium text-gray-900 dark:text-gray-100">{{ title(p) }}</p>
        <p class="text-gray-600 dark:text-gray-300">
          Proposed in a conversation your agent started with key {{ p.key_name || 'unnamed' }}.
        </p>
        <pre
          v-if="p.kind === 'tool'"
          class="font-mono text-[11.5px] whitespace-pre-wrap break-all rounded bg-gray-50 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 px-2 py-1 text-gray-900 dark:text-gray-100"
          data-testid="assistant-proposal-args"
        >{{ args(p) }}</pre>
        <div class="flex gap-2">
          <BaseButton
            size="sm"
            :disabled="busy === p.id"
            :data-testid="`assistant-proposal-confirm-${p.id}`"
            @click="answer(p, true)"
          >Confirm</BaseButton>
          <BaseButton
            variant="secondary"
            size="sm"
            :disabled="busy === p.id"
            :data-testid="`assistant-proposal-decline-${p.id}`"
            @click="answer(p, false)"
          >Decline</BaseButton>
        </div>
      </li>
    </ul>
  </section>
</template>

<script setup>
import { onMounted, ref, watch } from 'vue'
import BaseButton from '../base/BaseButton.vue'
import { useAssistantStore } from '../../stores/assistant'

const store = useAssistantStore()
const busy = ref('')
const note = ref(null)      // what the last answer did, said once: { ok, text }

function title(p) {
  if (p.kind === 'build') return `Build the design${p.design?.name ? ` "${p.design.name}"` : ''}`
  return `Run ${String(p.tool || '').replace(/_/g, ' ')}`
}

function args(p) {
  return `${p.tool}(${JSON.stringify(p.args || {}, null, 2)})`
}

async function answer(p, confirm) {
  busy.value = p.id
  note.value = await store.answerProposal(p.id, confirm)
  busy.value = ''
}

onMounted(() => { store.loadProposals() })
// A turn just ended: the agent may have asked for something meanwhile.
watch(() => store.sending, (on, was) => { if (was && !on) store.loadProposals() })
</script>
