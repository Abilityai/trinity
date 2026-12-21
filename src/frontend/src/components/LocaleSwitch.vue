<template>
  <!--
    Compact language switcher popover mirroring `PortalThemeSwitch.vue`.
    Depends on `useLocaleStore` only — safe on unauthenticated pages (Login,
    Setup), Workspace client sessions, and operator headers alike.
  -->
  <div ref="root" class="relative shrink-0">
    <button
      ref="trigger"
      type="button"
      data-testid="locale-switch"
      class="h-8 px-2 rounded-md flex items-center gap-1.5 text-[12.5px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40"
      :class="tone === 'dark'
        ? 'text-gray-300 hover:bg-gray-800/80'
        : 'text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-750'"
      :aria-label="ariaLabel"
      aria-haspopup="dialog"
      :aria-expanded="open ? 'true' : 'false'"
      :title="ariaLabel"
      @click="open = !open"
    >
      <svg class="w-4 h-4 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
        <path stroke-linecap="round" stroke-linejoin="round" d="M12 21a9 9 0 100-18 9 9 0 000 18z" />
        <path stroke-linecap="round" stroke-linejoin="round" d="M3.6 9h16.8M3.6 15h16.8M12 3a14.5 14.5 0 013.6 9 14.5 14.5 0 01-3.6 9 14.5 14.5 0 01-3.6-9A14.5 14.5 0 0112 3z" />
      </svg>
      <span class="whitespace-nowrap">{{ currentOption.shortLabel }}</span>
    </button>

    <div
      v-if="open"
      role="dialog"
      :aria-label="t('language.choose')"
      data-testid="locale-switch-menu"
      class="absolute right-0 top-full mt-1 z-50 w-48 rounded-lg p-2 bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-750 shadow-lg"
    >
      <p class="px-1 pb-1.5 text-[11px] font-medium uppercase tracking-wider text-gray-500 dark:text-gray-400">
        {{ t('language.label') }}
      </p>
      <LanguageChoice :locale="activeLocale" :aria-label="t('language.label')" @select="choose" />
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { getActivePinia } from 'pinia'
import { setI18nLocale, useI18n } from '@/i18n'
import { useLocaleStore } from '@/stores/locale'
import { localeOptionFor } from '@/utils/localeSwitch'
import LanguageChoice from '@/components/base/LanguageChoice.vue'

defineProps({
  /** `'auto'` follows the app theme; `'dark'` suits permanently dark hero screens like SetupPassword. */
  tone: { type: String, default: 'auto' },
})

const { t, locale: i18nLocale } = useI18n()
const localeStore = getActivePinia() ? useLocaleStore() : null

const open = ref(false)
const root = ref(null)
const trigger = ref(null)

const activeLocale = computed(() => (localeStore ? localeStore.locale : i18nLocale.value))
const currentOption = computed(() => localeOptionFor(activeLocale.value))
const ariaLabel = computed(() => t('language.ariaLabel', { language: currentOption.value.label }))

function choose(value) {
  if (localeStore) {
    localeStore.setLocale(value)
  } else {
    const applied = setI18nLocale(value)
    if (typeof document !== 'undefined' && document.documentElement) {
      document.documentElement.lang = applied
    }
  }
  open.value = false
  trigger.value?.focus()
}

function onDocumentClick(event) {
  if (open.value && root.value && !root.value.contains(event.target)) open.value = false
}

function onKeydown(event) {
  if (event.defaultPrevented) return
  if (event.key === 'Escape' && open.value) {
    event.preventDefault()
    open.value = false
    trigger.value?.focus()
  }
}

onMounted(() => {
  document.addEventListener('click', onDocumentClick)
  document.addEventListener('keydown', onKeydown, { capture: true })
})
onBeforeUnmount(() => {
  document.removeEventListener('click', onDocumentClick)
  document.removeEventListener('keydown', onKeydown, { capture: true })
})
</script>
