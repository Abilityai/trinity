<script setup>
/**
 * A person or an agent as an avatar with a short name (trinity-enterprise#1549
 * redesign): the initial in a round tile, the part of an email before `@` as
 * the name, the full address as the `title`. `bare` draws the avatar alone
 * (stacks); the name is then its title and screen-reader text.
 */
import { computed } from 'vue'
import { shortName } from '@/views/enterprise/workflows/workflowWords'

const props = defineProps({
  name: { type: String, default: '' },
  bare: { type: Boolean, default: false },
  muted: { type: Boolean, default: false },
  size: { type: String, default: 'sm' }, // xs | sm
})

// Token families only; a name always lands on the same one.
const TONES = [
  'bg-status-info-100 text-status-info-700 dark:bg-status-info-500/16 dark:text-status-info-300',
  'bg-status-success-100 text-status-success-700 dark:bg-status-success-500/16 dark:text-status-success-300',
  'bg-accent-purple-100 text-accent-purple-700 dark:bg-accent-purple-500/16 dark:text-accent-purple-300',
  'bg-state-locked-100 text-state-locked-700 dark:bg-state-locked-500/16 dark:text-state-locked-300',
  'bg-state-autonomous-100 text-state-autonomous-700 dark:bg-state-autonomous-500/16 dark:text-state-autonomous-300',
  'bg-action-primary-100 text-action-primary-700 dark:bg-action-primary-500/16 dark:text-action-primary-300',
]
const short = computed(() => shortName(props.name))
const initial = computed(() => (short.value[0] || '?').toUpperCase())
const tone = computed(() => {
  let h = 0
  for (const c of String(props.name || '')) h = (h * 31 + c.charCodeAt(0)) >>> 0
  return TONES[h % TONES.length]
})
const disc = computed(() => (props.size === 'xs' ? 'h-4 w-4 text-[9px]' : 'h-5 w-5 text-[10px]'))
</script>

<template>
  <span class="inline-flex min-w-0 items-center gap-1.5" :class="muted ? 'opacity-60' : ''" :title="name || undefined" data-testid="workflow-person">
    <span
      class="inline-flex flex-none items-center justify-center rounded-full font-[650] ring-2 ring-white dark:ring-gray-800"
      :class="[disc, tone]"
      aria-hidden="true"
    >{{ initial }}</span>
    <span v-if="!bare" class="truncate">{{ short }}</span>
    <span v-else class="sr-only">{{ name }}</span>
  </span>
</template>
