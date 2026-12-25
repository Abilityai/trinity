<!--
  trinity-enterprise#611 — the exact action an approval asks a person to approve
  (`proposal`). The prompt tells agents to put the action and its parameters
  there "so the operator can verify what they are approving", so every card that
  offers the decision shows it, expanded, never behind "Show details" the way
  `context` is. Agent-authored: text interpolation only, never v-html. Bounded:
  the sink caps a proposal at 8 KB, and the list scrolls inside its own box.

  trinity-enterprise#1437: when approving runs these rows with owner-level
  access (`uncapped`), nothing scrolls out of view, and a key always wraps rather
  than clipping — the run is told exactly these rows.
-->
<template>
  <div v-if="rows.length" data-testid="queue-proposal">
    <p class="text-[11px] font-mono font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">
      Proposed action
    </p>
    <dl
      class="mt-1 rounded-lg bg-gray-50 dark:bg-gray-900/50 px-3 py-2 space-y-1"
      :class="uncapped ? '' : 'max-h-48 overflow-y-auto'"
      data-testid="queue-proposal-rows"
    >
      <div
        v-for="row in rows"
        :key="row.key"
        class="flex items-start gap-3 text-[12.5px]"
        data-testid="queue-proposal-row"
      >
        <dt class="flex-shrink-0 min-w-[96px] max-w-[200px] font-mono text-gray-500 dark:text-gray-400" :class="uncapped ? 'break-all' : 'truncate'" :title="row.key">{{ row.key }}</dt>
        <dd class="min-w-0 font-mono break-all whitespace-pre-wrap text-gray-900 dark:text-gray-100">{{ row.value }}</dd>
      </div>
    </dl>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { proposalRows } from '../../utils/operatorQueue'

const props = defineProps({
  proposal: { type: Object, default: null },
  uncapped: { type: Boolean, default: false },
})

const rows = computed(() => proposalRows(props.proposal))
</script>
