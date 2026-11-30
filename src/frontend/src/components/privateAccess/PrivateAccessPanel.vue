<template>
  <!--
    Settings → General: private access (trinity-enterprise#1420). Always offered
    here on a self-serve instance whose gateway has it, and the place to reopen.
    Anywhere else the panel renders nothing.
  -->
  <section
    v-if="visible"
    id="private-access"
    class="bg-white dark:bg-gray-800 shadow dark:shadow-gray-900 rounded-lg mb-6"
    data-testid="private-access-panel"
  >
    <div class="px-4 py-5 sm:p-6 space-y-3">
      <div>
        <h2 class="text-[18px] font-semibold text-gray-900 dark:text-gray-100">Private access</h2>
        <p class="text-[12.5px] text-gray-600 dark:text-gray-300">{{ isClosed(store.record) ? 'This instance answers only over Tailscale.' : OFFER_NOTE }}</p>
      </div>
      <PrivateAccessFlow reopenable />
    </div>
  </section>
</template>

<script setup>
import { computed, watch } from 'vue'
import PrivateAccessFlow from './PrivateAccessFlow.vue'
import { useAssistantStore } from '../../stores/assistant'
import { usePrivateAccessStore } from '../../stores/privateAccess'
import { OFFER_NOTE, isClosed, shown } from '../../utils/privateAccess'

const store = usePrivateAccessStore()
const assistant = useAssistantStore()
const selfServe = computed(() => Boolean(assistant.status?.leads_setup))
const visible = computed(() => selfServe.value && shown(store.record))

watch(selfServe, (yes) => { if (yes && !store.loaded) store.load() }, { immediate: true })
</script>
