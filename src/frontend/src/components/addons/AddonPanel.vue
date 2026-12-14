<template>
  <!-- ADDON-001 — one add-on panel: the add-on supplied blocks in the canvas
       vocabulary, and the canvas block renderer draws them. Loading, failed,
       stale and empty are distinct states in one footprint (principle 15). -->
  <BaseCard flush :data-testid="`addon-panel-${panel.id}`">
    <div class="flex items-center justify-between gap-3 border-b border-gray-200 px-4 py-3 dark:border-gray-750">
      <h2 class="min-w-0 truncate text-sm font-semibold text-gray-900 dark:text-gray-100">{{ panel.title }}</h2>
      <div class="flex shrink-0 items-center gap-2">
        <span
          v-if="state.stale"
          class="text-xs text-status-warning-700 dark:text-status-warning-400"
          data-testid="addon-panel-stale"
          :title="state.error"
        >Couldn't refresh · showing last answer</span>
        <time
          v-else-if="updated"
          class="text-xs tabular-nums text-gray-500 dark:text-gray-400"
          :datetime="updated.iso"
          :title="updated.absolute"
        >{{ updated.relative }}</time>
        <BaseButton
          variant="ghost"
          size="sm"
          :loading="state.loading && state.hasLoaded"
          loading-label="Refreshing"
          :aria-label="`Refresh ${panel.title}`"
          @click="load"
        >Refresh</BaseButton>
      </div>
    </div>

    <div class="min-w-0 px-4 py-4">
      <div v-if="!state.hasLoaded && !state.error" aria-busy="true" data-testid="addon-panel-loading">
        <span class="sr-only">Loading {{ panel.title }}…</span>
        <div class="grid grid-cols-2 gap-3 sm:grid-cols-4" aria-hidden="true">
          <div v-for="n in 4" :key="n" class="h-16 rounded-md bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
        </div>
        <div class="mt-4 space-y-2" aria-hidden="true">
          <div class="h-3 w-3/4 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
          <div class="h-3 w-1/2 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
        </div>
      </div>

      <LoadFailed
        v-else-if="state.error && !state.data"
        dense
        :title="`Couldn't load ${panel.title}`"
        message="Trinity could not get this panel from the add-on. The add-on may be stopped or misconfigured."
        :detail="state.error"
        :retrying="state.loading"
        @retry="load"
      />

      <template v-else>
        <p v-if="state.data?.summary" class="mb-3 text-sm text-gray-600 dark:text-gray-300">{{ state.data.summary }}</p>
        <p v-if="!blocks.length" class="text-sm text-gray-600 dark:text-gray-300" data-testid="addon-panel-empty">
          The add-on reported nothing for this panel yet.
        </p>
        <CanvasBlock v-for="(block, i) in blocks" :key="block.id || i" :block="block" />
      </template>
    </div>
  </BaseCard>
</template>

<script setup>
import { computed, onMounted, onUnmounted } from 'vue'
import BaseCard from '../base/BaseCard.vue'
import BaseButton from '../base/BaseButton.vue'
import LoadFailed from '../LoadFailed.vue'
import CanvasBlock from '../canvas/CanvasBlock.vue'
import { useAddonsStore } from '../../stores/addons'
import { renderablePanelBlocks } from '../../utils/addons'
import { parseUTC, formatRelativeTime } from '../../utils/timestamps'

const props = defineProps({
  addonId: { type: String, required: true },
  panel: { type: Object, required: true },
  // ADDON-002 §c: set for a per-agent panel on the agent's page.
  agentName: { type: String, default: null },
})

const store = useAddonsStore()
const state = computed(() => store.panelState(props.addonId, props.panel.id, props.agentName))
const blocks = computed(() => renderablePanelBlocks(state.value.data))

const updated = computed(() => {
  const iso = state.value.data?.updated_at
  const d = iso ? parseUTC(iso) : null
  if (!d || Number.isNaN(d.getTime())) return null
  return { iso, relative: formatRelativeTime(iso), absolute: d.toString() }
})

function load() {
  return store.fetchPanel(props.addonId, props.panel.id, props.agentName)
}

let timer = null
onMounted(() => {
  load()
  const every = Number(props.panel.refresh_seconds) || 0
  // Background refresh is invisible (principle 13): the store swaps data in
  // place and only the loading flag of an already-loaded panel moves.
  if (every > 0) timer = setInterval(load, Math.max(every, 5) * 1000)
})
onUnmounted(() => {
  if (timer) clearInterval(timer)
})
</script>
