<template>
  <!-- What Trinity noticed about this instance (trinity-enterprise#1428). Plain text only. -->
  <section v-if="watch.offered" class="space-y-2" data-testid="assistant-findings" aria-label="Findings">
    <p v-if="!watch.available" class="text-[12.5px] text-gray-500 dark:text-gray-400" data-testid="findings-unavailable">
      Findings are unavailable right now.
    </p>
    <div
      v-for="f in watch.findings"
      :key="f.id"
      class="rounded-lg border border-gray-200 dark:border-gray-750 bg-white dark:bg-gray-800 p-3 space-y-2"
      data-testid="assistant-finding"
    >
      <div class="flex items-start justify-between gap-2">
        <div class="min-w-0 space-y-1">
          <BaseBadge :variant="SEVERITY[f.severity].variant" size="sm" dot>{{ SEVERITY[f.severity].words }}</BaseBadge>
          <p class="font-medium text-gray-900 dark:text-gray-100 break-words">{{ f.title }}</p>
          <p v-if="f.body" class="text-[12.5px] text-gray-600 dark:text-gray-300 break-words whitespace-pre-line">{{ f.body }}</p>
        </div>
        <BaseButton
          variant="secondary"
          size="sm"
          :disabled="watch.busy === f.id"
          data-testid="finding-dismiss"
          @click="watch.dismiss(f.id)"
        >Dismiss</BaseButton>
      </div>

      <!-- A proposed change: the same confirm card the assistant's own cards use -->
      <div
        v-if="cards[f.id]"
        data-testid="finding-card"
        class="rounded-lg border p-3 space-y-2 border-action-primary-200 dark:border-action-primary-500/40 bg-action-primary-50 dark:bg-action-primary-500/16"
      >
        <p class="font-medium text-gray-900 dark:text-gray-100">{{ labels[f.id] }}</p>
        <div v-if="!watch.results[f.id]" class="flex flex-wrap gap-2 pt-1">
          <BaseButton
            size="sm"
            :loading="watch.busy === f.id"
            loading-label="Confirming…"
            :disabled="Boolean(watch.busy)"
            data-testid="finding-confirm"
            @click="watch.confirm(f, fleet)"
          >Confirm</BaseButton>
        </div>
        <p v-else class="text-[12.5px] font-medium" :class="OUTCOME[watch.results[f.id]].tone">{{ OUTCOME[watch.results[f.id]].words }}</p>
      </div>
    </div>
    <InlineError v-if="watch.error" :message="watch.error" />
  </section>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import InlineError from '../InlineError.vue'
import { useAssistantWatchStore } from '../../stores/assistantWatch'
import { cardLabel } from '../../utils/assistantCards'

const props = defineProps({
  fleet: { type: Array, default: () => [] },
})

const SEVERITY = Object.freeze({
  info: { variant: 'info', words: 'For your information' },
  warning: { variant: 'warning', words: 'Worth a look' },
  urgent: { variant: 'urgent', words: 'Urgent' },
})
const OUTCOME = Object.freeze({
  done: { words: 'Done.', tone: 'text-status-success-700 dark:text-status-success-400' },
  refused: { words: "That didn't work.", tone: 'text-status-danger-700 dark:text-status-danger-400' },
  unsure: { words: 'Not sure it worked.', tone: 'text-status-warning-700 dark:text-status-warning-400' },
})

const watch = useAssistantWatchStore()

// A proposal naming anything outside the fleet this panel sees shows no card.
const cards = computed(() => Object.fromEntries(watch.findings.map((f) => [f.id, watch.cardFor(f, props.fleet)])))
const labels = computed(() => Object.fromEntries(
  Object.entries(cards.value).filter(([, c]) => c).map(([id, c]) => [id, cardLabel(c, props.fleet)]),
))

onMounted(() => { watch.load() })
</script>
