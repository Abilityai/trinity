import { defineStore } from 'pinia'
import { ref, watch } from 'vue'
import { setI18nLocale } from '@/i18n'
import {
  DEFAULT_LOCALE,
  LOCALE_STORAGE_KEY,
  normalizeLocale,
  resolveInitialLocale,
} from '@/utils/localeSwitch'

function readStoredLocale() {
  if (typeof localStorage === 'undefined') return null
  try {
    return localStorage.getItem(LOCALE_STORAGE_KEY)
  } catch {
    return null
  }
}

function writeStoredLocale(code) {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(LOCALE_STORAGE_KEY, code)
  } catch {
    /* private browsing or storage quota — keep in-memory selection */
  }
}

function removeStoredLocale() {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.removeItem(LOCALE_STORAGE_KEY)
  } catch {
    /* ignore */
  }
}

export const useLocaleStore = defineStore('locale', () => {
  const locale = ref(resolveInitialLocale(readStoredLocale()))
  let storageBound = false

  function applyLocale(code) {
    const applied = setI18nLocale(code)
    if (typeof document !== 'undefined' && document.documentElement) {
      document.documentElement.lang = applied
    }
    return applied
  }

  function setLocale(nextLocale) {
    const normalized = normalizeLocale(nextLocale) || DEFAULT_LOCALE
    locale.value = normalized
    writeStoredLocale(normalized)
    applyLocale(normalized)
    return normalized
  }

  function resetLocale() {
    locale.value = DEFAULT_LOCALE
    removeStoredLocale()
    applyLocale(DEFAULT_LOCALE)
  }

  function onStorage(event) {
    if (event.key !== LOCALE_STORAGE_KEY) return
    const next = resolveInitialLocale(event.newValue)
    if (next !== locale.value) {
      locale.value = next
      applyLocale(next)
    }
  }

  function initLocale() {
    locale.value = resolveInitialLocale(readStoredLocale())
    applyLocale(locale.value)
    if (!storageBound && typeof window !== 'undefined') {
      window.addEventListener('storage', onStorage)
      storageBound = true
    }
  }

  watch(locale, (val) => applyLocale(val))

  return {
    locale,
    setLocale,
    resetLocale,
    initLocale,
  }
})
