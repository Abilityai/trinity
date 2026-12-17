import { createI18n } from 'vue-i18n'
import en from './locales/en.json'
import de from './locales/de.json'
import { DEFAULT_LOCALE, normalizeLocale } from '@/utils/localeSwitch'

export const i18n = createI18n({
  legacy: false,
  locale: DEFAULT_LOCALE,
  fallbackLocale: DEFAULT_LOCALE,
  missingWarn: false,
  fallbackWarn: false,
  messages: { en, de },
})

/**
 * Reactive composition API handle backed by the singleton vue-i18n composer.
 *
 * Returning `i18n.global` directly lets components work identically both in
 * the full app (`app.use(i18n)`) and in isolated `@vue/test-utils` mounts that
 * do not register global plugins, while preserving full vue-i18n reactivity
 * whenever `locale` changes.
 */
export function useI18n() {
  return i18n.global
}

/** Translate a key using the active locale (reactive in templates/computeds). */
export function t(key, ...args) {
  return i18n.global.t(key, ...args)
}

/** Check whether a translation key exists in the active or fallback locale. */
export function te(key, locale) {
  return i18n.global.te(key, locale)
}

/** Update the active vue-i18n locale safely, falling back to `'en'`. */
export function setI18nLocale(code) {
  const next = normalizeLocale(code) || DEFAULT_LOCALE
  i18n.global.locale.value = next
  return next
}

/** Read the currently active vue-i18n locale code. */
export function getI18nLocale() {
  return i18n.global.locale.value
}
