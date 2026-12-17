/**
 * Pure unit tests for locale detection/resolution helpers and
 * English/German locale catalog parity.
 */
import { afterEach, describe, expect, it } from 'vitest'
import {
  DEFAULT_LOCALE,
  LOCALE_OPTIONS,
  LOCALE_STORAGE_KEY,
  SUPPORTED_LOCALES,
  detectBrowserLocale,
  localeOptionFor,
  normalizeLocale,
  resolveInitialLocale,
} from '../../src/utils/localeSwitch'
import { getI18nLocale, setI18nLocale, t } from '../../src/i18n'
import en from '../../src/i18n/locales/en.json'
import de from '../../src/i18n/locales/de.json'

function flattenEntries(obj, prefix = '') {
  const entries = []
  for (const [key, value] of Object.entries(obj)) {
    const path = prefix ? `${prefix}.${key}` : key
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      entries.push(...flattenEntries(value, path))
    } else {
      entries.push([path, value])
    }
  }
  return entries
}

function extractPlaceholders(message) {
  // Ignore literal-escaped tokens such as {'@'}.
  const matches = message.match(/\{([a-zA-Z0-9_]+)\}/g) || []
  return [...new Set(matches)].sort()
}

function pluralBranchCount(message) {
  return message.split(' | ').length
}

describe('localeSwitch helpers', () => {
  it('exposes English as default and English + German options in order', () => {
    expect(DEFAULT_LOCALE).toBe('en')
    expect(LOCALE_STORAGE_KEY).toBe('trinity-locale')
    expect(SUPPORTED_LOCALES).toEqual(['en', 'de'])
    expect(LOCALE_OPTIONS.map((o) => o.id)).toEqual(['en', 'de'])
    expect(localeOptionFor('de').shortLabel).toBe('DE')
    expect(localeOptionFor('unknown').id).toBe('en')
  })

  it('normalizes BCP-47 tags and rejects unsupported values', () => {
    expect(normalizeLocale('en')).toBe('en')
    expect(normalizeLocale('en-US')).toBe('en')
    expect(normalizeLocale('de')).toBe('de')
    expect(normalizeLocale('de-DE')).toBe('de')
    expect(normalizeLocale('de_AT')).toBe('de')
    expect(normalizeLocale('DE-CH')).toBe('de')
    expect(normalizeLocale('fr-FR')).toBeNull()
    expect(normalizeLocale('')).toBeNull()
    expect(normalizeLocale(null)).toBeNull()
    expect(normalizeLocale(undefined)).toBeNull()
  })

  it('detects the first supported browser locale from languages list and falls back to en', () => {
    expect(detectBrowserLocale(['fr-FR', 'de-DE', 'en-US'])).toBe('de')
    expect(detectBrowserLocale(['en-GB', 'de-DE'])).toBe('en')
    expect(detectBrowserLocale(['ja-JP', 'es-ES'])).toBe('en')
    expect(detectBrowserLocale('de-AT')).toBe('de')
    expect(detectBrowserLocale(null)).toBe('en')
  })

  it('resolves stored preference and always defaults/falls back to English', () => {
    expect(resolveInitialLocale('en')).toBe('en')
    expect(resolveInitialLocale('de')).toBe('de')
    expect(resolveInitialLocale('de-CH')).toBe('de')
    expect(resolveInitialLocale('invalid')).toBe('en')
    expect(resolveInitialLocale(null)).toBe('en')
    expect(resolveInitialLocale('')).toBe('en')
  })
})

describe('locale catalog parity (en.json <-> de.json)', () => {
  const enEntries = flattenEntries(en)
  const deEntries = flattenEntries(de)
  const enMap = new Map(enEntries)
  const deMap = new Map(deEntries)

  it('has identical recursive key sets in en.json and de.json', () => {
    const enKeys = [...enMap.keys()].sort()
    const deKeys = [...deMap.keys()].sort()
    expect(deKeys).toEqual(enKeys)
    expect(enKeys.length).toBeGreaterThan(100)
  })

  it('contains only non-empty strings without unescaped vue-i18n @ syntax', () => {
    const unescapedAt = /(^|[^{'])\@/
    for (const [localeName, entries] of [['en', enEntries], ['de', deEntries]]) {
      for (const [key, value] of entries) {
        expect(typeof value, `${localeName}:${key}`).toBe('string')
        expect(value.trim().length, `${localeName}:${key}`).toBeGreaterThan(0)
        // Strip valid escaped literal {'@'} before checking for raw '@'.
        const withoutEscaped = value.replace(/\{'@'\}/g, '')
        expect(unescapedAt.test(withoutEscaped), `unescaped @ in ${localeName}:${key}`).toBe(false)
      }
    }
  })

  it('keeps placeholder sets and plural form counts aligned between en and de', () => {
    for (const [key, enVal] of enEntries) {
      const deVal = deMap.get(key)
      expect(extractPlaceholders(deVal), `placeholders mismatch at ${key}`).toEqual(
        extractPlaceholders(enVal)
      )
      expect(pluralBranchCount(deVal), `plural branches mismatch at ${key}`).toEqual(
        pluralBranchCount(enVal)
      )
    }
  })
})

describe('i18n singleton runtime', () => {
  afterEach(() => {
    setI18nLocale('en')
  })

  it('defaults to English and translates reactively when switched to German', () => {
    expect(getI18nLocale()).toBe('en')
    expect(t('nav.dashboard')).toBe('Dashboard')
    expect(t('nav.settings')).toBe('Settings')

    setI18nLocale('de')
    expect(getI18nLocale()).toBe('de')
    expect(t('nav.settings')).toBe('Einstellungen')
    expect(t('common.signOut')).toBe('Abmelden')
    expect(t('portal.emailPlaceholder')).toBe('du@example.com')
  })
})
