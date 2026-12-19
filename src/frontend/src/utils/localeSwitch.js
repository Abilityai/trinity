/**
 * Pure locale selection and normalization rules.
 *
 * Mirrors `utils/themeSwitch.js` so the decision logic is testable in Node
 * without a DOM, while `stores/locale.js` owns persistence, reactivity, and
 * `<html lang>` synchronization.
 */

export const DEFAULT_LOCALE = 'en'
export const LOCALE_STORAGE_KEY = 'trinity-locale'

/**
 * Supported UI locales in display order. Labels use each language's autonym
 * so a user can always recognize their own language regardless of the active
 * locale.
 */
export const LOCALE_OPTIONS = Object.freeze([
  Object.freeze({ id: 'en', label: 'English', shortLabel: 'EN' }),
  Object.freeze({ id: 'de', label: 'Deutsch', shortLabel: 'DE' }),
])

export const SUPPORTED_LOCALES = Object.freeze(LOCALE_OPTIONS.map((o) => o.id))

/**
 * Map a locale tag such as `'de'`, `'de-DE'`, `'de_AT'`, or `'en-US'` to a
 * supported locale id, or `null` if unsupported / empty.
 */
export function normalizeLocale(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim().toLowerCase()
  if (!trimmed) return null
  if (SUPPORTED_LOCALES.includes(trimmed)) return trimmed
  const primary = trimmed.split(/[-_]/)[0]
  return SUPPORTED_LOCALES.includes(primary) ? primary : null
}

/**
 * Detect the best matching supported locale from browser language preferences
 * (e.g. `navigator.languages`), falling back to `DEFAULT_LOCALE` (`'en'`).
 */
export function detectBrowserLocale(languages) {
  const list = Array.isArray(languages)
    ? languages
    : typeof languages === 'string'
      ? [languages]
      : []
  for (const candidate of list) {
    const normalized = normalizeLocale(candidate)
    if (normalized) return normalized
  }
  return DEFAULT_LOCALE
}

/**
 * Resolve the active locale from a stored preference.
 * English (`en`) is always the default and fallback so existing installations
 * and tests keep their exact current behavior until a user switches locale.
 */
export function resolveInitialLocale(stored) {
  return normalizeLocale(stored) || DEFAULT_LOCALE
}

/** Metadata entry for a locale id, falling back to the default locale. */
export function localeOptionFor(code) {
  const normalized = normalizeLocale(code) || DEFAULT_LOCALE
  return LOCALE_OPTIONS.find((o) => o.id === normalized) || LOCALE_OPTIONS[0]
}
