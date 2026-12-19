<!--
  Settings → General → Language preference.
  Persisted in localStorage (`trinity-locale`) via useLocaleStore and shared
  with the NavBar account menu, auth screens, and Workspace header switcher.
-->
<template>
  <BaseCard data-testid="settings-language-panel">
    <div class="flex flex-wrap items-center justify-between gap-4">
      <div class="min-w-0">
        <h2 class="text-sm font-[550] text-gray-900 dark:text-gray-100">
          {{ t('settings.languageTitle') }}
        </h2>
        <p class="mt-0.5 text-[12.5px] text-gray-500 dark:text-gray-400">
          {{ t('settings.languageDescription') }}
        </p>
      </div>
      <div class="w-44 shrink-0">
        <LanguageChoice
          :locale="localeStore.locale"
          :aria-label="t('language.ariaLabel')"
          @select="localeStore.setLocale"
        />
      </div>
    </div>
  </BaseCard>
</template>

<script setup>
import BaseCard from '../base/BaseCard.vue'
import LanguageChoice from '../base/LanguageChoice.vue'
import { useLocaleStore } from '@/stores/locale'
import { useI18n } from '@/i18n'

const localeStore = useLocaleStore()
const { t } = useI18n()
</script>
