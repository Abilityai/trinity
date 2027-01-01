<script setup>
/**
 * A step's kind as a small icon tile (trinity-enterprise#1549 redesign): a
 * script, an AI step, a person deciding, or the "waiting to start" queue. The
 * kind's name is the tile's `title` and its screen-reader text; no word is
 * drawn. Colours are the badge families of the design system.
 */
import { computed } from 'vue'
import { CommandLineIcon, SparklesIcon, UserIcon, Bars3BottomLeftIcon } from '@heroicons/vue/20/solid'

const props = defineProps({
  kind: { type: String, default: 'unknown' }, // script | ai | person | queue | unknown
  label: { type: String, default: '' },
  size: { type: String, default: 'md' }, // sm | md
})

const KINDS = {
  script: { icon: CommandLineIcon, text: 'Script', tone: 'bg-gray-100 text-gray-600 dark:bg-gray-750 dark:text-gray-300' },
  ai: { icon: SparklesIcon, text: 'AI', tone: 'bg-accent-purple-100 text-accent-purple-700 dark:bg-accent-purple-500/16 dark:text-accent-purple-300' },
  person: { icon: UserIcon, text: 'Person decides', tone: 'bg-status-urgent-100 text-status-urgent-700 dark:bg-status-urgent-500/16 dark:text-status-urgent-300' },
  queue: { icon: Bars3BottomLeftIcon, text: 'Waiting to start', tone: 'bg-gray-100 text-gray-600 dark:bg-gray-750 dark:text-gray-300' },
  unknown: { icon: CommandLineIcon, text: 'Not known yet', tone: 'bg-gray-100 text-gray-500 dark:bg-gray-750 dark:text-gray-400' },
}
const k = computed(() => KINDS[props.kind] || KINDS.unknown)
const text = computed(() => props.label || k.value.text)
const box = computed(() => (props.size === 'sm' ? 'h-5 w-5 rounded' : 'h-7 w-7 rounded-md'))
const glyph = computed(() => (props.size === 'sm' ? 'h-3 w-3' : 'h-4 w-4'))
</script>

<template>
  <span
    class="inline-flex flex-none items-center justify-center"
    :class="[box, k.tone]"
    :title="text"
    :data-kind="kind"
    data-testid="workflow-kind-icon"
  >
    <component :is="k.icon" :class="glyph" aria-hidden="true" />
    <span class="sr-only">{{ text }}</span>
  </span>
</template>
