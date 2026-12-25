<template>
  <!-- trinity-enterprise#1753: what an owner hands to somebody the agent is
       shared with. Nothing is rendered in a build without a sign-in module. -->
  <BaseCard v-if="signIn" data-testid="share-address">
    <h4 class="text-sm font-medium text-gray-900 dark:text-white">Share this address</h4>
    <p :class="HELP_CLASS">{{ why || body }}</p>

    <ul v-if="!why" class="mt-3 space-y-3">
      <li v-for="(address, i) in signIn.addresses" :key="address" data-testid="share-address-row">
        <p v-if="signIn.addresses.length > 1" class="mb-1 text-xs font-medium text-gray-600 dark:text-gray-300">
          {{ LABELS[i] }}
        </p>
        <div class="flex items-center gap-2">
          <code
            class="min-w-0 flex-1 overflow-x-auto whitespace-nowrap rounded-md border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-2.5 py-1.5 text-xs text-gray-900 dark:text-gray-100"
            data-testid="share-address-value"
          >{{ address }}</code>
          <BaseButton
            variant="secondary"
            size="sm"
            class="w-20 shrink-0 justify-center"
            :aria-label="`Copy ${address}`"
            @click="copy(address)"
          >{{ copied === address ? 'Copied!' : 'Copy' }}</BaseButton>
        </div>
      </li>
    </ul>
    <InlineError :message="copyError" class="mt-2" />
  </BaseCard>
</template>

<script setup>
import { computed, onUnmounted, ref } from 'vue'
import BaseButton from '../base/BaseButton.vue'
import BaseCard from '../base/BaseCard.vue'
import InlineError from '../InlineError.vue'
import { HELP_CLASS } from '../base/fieldClasses'
import { copyToClipboard } from '../../utils/clipboard'
import { shareRefusedOn } from '../../utils/connectorRuntime'

const BODY = 'People this agent is shared with can add this address in Claude and sign in with their own account. No key is needed.'
// The main address comes first; the second is the one an administrator added
// for claude.ai (Settings, MCP Keys).
const LABELS = ['Claude Code, VS Code, Cursor', 'claude.ai']

const props = defineProps({
  // `ConnectorStatus.sign_in`: { addresses, readable }, or null without the module.
  signIn: { type: Object, default: null },
  // `ConnectorStatus.external_access`: { enabled }.
  externalAccess: { type: Object, default: () => ({ enabled: false }) },
  // The agent's runtime: on Gemini CLI, Codex and OpenCode a person the agent
  // is only shared with is refused, so the body names who it works for.
  runtime: { type: String, default: '' },
})

const body = computed(() => {
  const label = shareRefusedOn(props.runtime)
  if (!label) return BODY
  return 'You and admins can add this address in Claude and sign in with your own account. No key is needed. ' +
    `This agent runs on ${label}, where a share alone is not enough: people it is only shared with are refused.`
})

/** Why there is no address to share, or '' when there is one. */
const why = computed(() => {
  if (!props.externalAccess?.enabled) {
    return 'Sign-in is off because external MCP access is off. An administrator can turn it on in Settings.'
  }
  if (!props.signIn?.readable) return 'Trinity is not answering right now. Try again in a minute.'
  if (!props.signIn.addresses.length) {
    return 'Sign-in needs an https address. An administrator can set it in Settings, MCP Keys, MCP Server URL.'
  }
  return ''
})

const copied = ref('')
const copyError = ref('')
let timer = null

async function copy(address) {
  clearTimeout(timer)
  const ok = await copyToClipboard(address)
  copied.value = ok ? address : ''
  copyError.value = ok ? '' : 'Copy failed. Select the address and copy it by hand.'
  if (ok) timer = setTimeout(() => { copied.value = '' }, 1600)
}
onUnmounted(() => clearTimeout(timer))
</script>
