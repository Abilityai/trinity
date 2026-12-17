<template>
  <!--
    The quiet mark of a closed door (trinity-enterprise#1420): shown only while
    the gateway's record says `closed`. Read only on a self-serve instance (the
    assistant's status says it leads setup); anywhere else nothing is asked
    and nothing is shown.
  -->
  <router-link
    v-if="isClosed(store.record)"
    to="/settings?tab=general#private-access"
    class="flex items-center rounded-full focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
    title="This instance answers only over Tailscale. Reopen it in Settings."
    :aria-label="`${MARK}. Reopen it in Settings.`"
    data-testid="private-access-nav-mark"
  >
    <!-- Quiet: the neutral badge, not the rose locked family. Below `sm` the
         dot alone, so it never runs under the right-hand cluster; the words
         stay for a screen reader. -->
    <BaseBadge variant="neutral" size="sm" dot><span class="sr-only sm:not-sr-only" data-testid="private-access-nav-mark-words">{{ MARK }}</span></BaseBadge>
  </router-link>
</template>

<script setup>
import { watch } from 'vue'
import BaseBadge from '../base/BaseBadge.vue'
import { useAssistantStore } from '../../stores/assistant'
import { usePrivateAccessStore } from '../../stores/privateAccess'
import { MARK, isClosed } from '../../utils/privateAccess'

const store = usePrivateAccessStore()
const assistant = useAssistantStore()

watch(() => Boolean(assistant.status?.leads_setup), (selfServe) => {
  if (selfServe && !store.loaded) store.load()
}, { immediate: true })
</script>
