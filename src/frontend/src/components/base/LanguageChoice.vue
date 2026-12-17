<template>
  <!--
    Shared language picker mirroring `ThemeChoice.vue`: a radiogroup with
    roving tabindex and arrow-key selection, consumed by NavBar's account menu,
    LocaleSwitch's popover, and Settings so every surface stays consistent.
  -->
  <div :class="menuSection ? 'px-4 py-2 border-b border-gray-100 dark:border-gray-700' : ''">
    <p
      v-if="heading"
      class="text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider mb-2"
    >
      {{ heading }}
    </p>
    <div role="radiogroup" :aria-label="resolvedAriaLabel" class="flex gap-1" @keydown="onKeydown">
      <button
        v-for="(option, index) in LOCALE_OPTIONS"
        :key="option.id"
        :ref="(el) => (buttons[index] = el)"
        type="button"
        role="radio"
        :aria-checked="option.id === locale ? 'true' : 'false'"
        :tabindex="option.id === locale ? 0 : -1"
        :data-locale-option="option.id"
        class="flex-1 min-w-0 px-2 py-1.5 text-[12.5px] rounded-md flex items-center justify-center gap-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40"
        :class="option.id === locale
          ? 'bg-action-primary-100 text-action-primary-700 dark:bg-action-primary-500/16 dark:text-action-primary-300 font-medium'
          : 'text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-750'"
        @click="$emit('select', option.id)"
      >
        <span>{{ option.label }}</span>
      </button>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { useI18n } from '@/i18n'
import { LOCALE_OPTIONS } from '@/utils/localeSwitch'

const props = defineProps({
  locale: { type: String, required: true },
  ariaLabel: { type: String, default: '' },
  heading: { type: String, default: '' },
  menuSection: { type: Boolean, default: false },
})
const emit = defineEmits(['select'])

const { t } = useI18n()
const buttons = ref([])

const resolvedAriaLabel = computed(() => props.ariaLabel || t('language.label'))

function onKeydown(event) {
  const keys = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }
  const step = keys[event.key]
  if (!step) return
  event.preventDefault()
  const current = Math.max(0, LOCALE_OPTIONS.findIndex((o) => o.id === props.locale))
  const next = (current + step + LOCALE_OPTIONS.length) % LOCALE_OPTIONS.length
  emit('select', LOCALE_OPTIONS[next].id)
  buttons.value[next]?.focus()
}
</script>
