// @vitest-environment jsdom
/**
 * Mounted component & store tests for German/English i18n:
 * - useLocaleStore (persistence, auto-detection, html[lang], cross-tab sync)
 * - LanguageChoice (radiogroup, arrow keys, roving tabindex)
 * - LocaleSwitch (popover, Escape capture-phase claim, click-outside, Pinia-free fallback)
 * - LanguagePanel (Settings -> General)
 * - Reactive German re-rendering of localized UI components
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { useLocaleStore } from '../../src/stores/locale'
import { getI18nLocale, setI18nLocale } from '../../src/i18n'
import { LOCALE_STORAGE_KEY } from '../../src/utils/localeSwitch'
import LanguageChoice from '../../src/components/base/LanguageChoice.vue'
import LocaleSwitch from '../../src/components/LocaleSwitch.vue'
import LanguagePanel from '../../src/components/settings/LanguagePanel.vue'
import ThemeChoice from '../../src/components/base/ThemeChoice.vue'
import LoadFailed from '../../src/components/LoadFailed.vue'
import ConfirmDialog from '../../src/components/ConfirmDialog.vue'

function setNavigatorLanguages(languages) {
  Object.defineProperty(window.navigator, 'languages', {
    configurable: true,
    value: languages,
  })
  Object.defineProperty(window.navigator, 'language', {
    configurable: true,
    value: languages[0] || 'en-US',
  })
}

describe('useLocaleStore', () => {
  beforeEach(() => {
    localStorage.clear()
    setNavigatorLanguages(['en-US'])
    setI18nLocale('en')
    document.documentElement.lang = 'en'
    setActivePinia(createPinia())
  })

  afterEach(() => {
    setI18nLocale('en')
    document.documentElement.lang = 'en'
  })

  it('defaults to English when nothing is stored and browser is English', () => {
    const store = useLocaleStore()
    store.initLocale()
    expect(store.locale).toBe('en')
    expect(getI18nLocale()).toBe('en')
    expect(document.documentElement.lang).toBe('en')
  })

  it('restores a stored German preference on initLocale and updates html[lang]', () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, 'de')
    const store = useLocaleStore()
    store.initLocale()
    expect(store.locale).toBe('de')
    expect(getI18nLocale()).toBe('de')
    expect(document.documentElement.lang).toBe('de')
  })

  it('falls back to English when localStorage holds an invalid locale value', () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, 'xx-INVALID')
    const store = useLocaleStore()
    store.initLocale()
    expect(store.locale).toBe('en')
    expect(document.documentElement.lang).toBe('en')
  })

  it('persists locale changes to localStorage and updates document.documentElement.lang', () => {
    const store = useLocaleStore()
    store.initLocale()

    store.setLocale('de')
    expect(store.locale).toBe('de')
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe('de')
    expect(getI18nLocale()).toBe('de')
    expect(document.documentElement.lang).toBe('de')

    store.setLocale('unsupported-code')
    expect(store.locale).toBe('en')
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe('en')
    expect(document.documentElement.lang).toBe('en')
  })

  it('syncs locale across tabs on window storage events', () => {
    const store = useLocaleStore()
    store.initLocale()
    expect(store.locale).toBe('en')

    window.dispatchEvent(new StorageEvent('storage', {
      key: LOCALE_STORAGE_KEY,
      newValue: 'de',
    }))
    expect(store.locale).toBe('de')
    expect(getI18nLocale()).toBe('de')
    expect(document.documentElement.lang).toBe('de')
  })
})

describe('LanguageChoice (mounted)', () => {
  beforeEach(() => {
    setI18nLocale('en')
  })

  it('renders radio options with roving tabindex and emits select on click and arrow keys', async () => {
    const w = mount(LanguageChoice, {
      props: { locale: 'en' },
      attachTo: document.body,
    })
    const radios = w.findAll('[role="radio"]')
    expect(radios).toHaveLength(2)
    expect(radios.map((r) => r.attributes('data-locale-option'))).toEqual(['en', 'de'])
    expect(radios.map((r) => r.attributes('aria-checked'))).toEqual(['true', 'false'])
    expect(radios.map((r) => r.attributes('tabindex'))).toEqual(['0', '-1'])

    radios[0].element.focus()
    await w.get('[role="radiogroup"]').trigger('keydown', { key: 'ArrowRight' })
    expect(w.emitted('select')).toEqual([['de']])
    expect(document.activeElement?.dataset?.localeOption).toBe('de')

    await radios[1].trigger('click')
    expect(w.emitted('select')).toEqual([['de'], ['de']])
    w.unmount()
  })
})

describe('LocaleSwitch (mounted)', () => {
  let store

  beforeEach(() => {
    localStorage.clear()
    setNavigatorLanguages(['en-US'])
    setI18nLocale('en')
    document.documentElement.lang = 'en'
    setActivePinia(createPinia())
    store = useLocaleStore()
    store.initLocale()
  })

  afterEach(() => {
    setI18nLocale('en')
    document.documentElement.lang = 'en'
  })

  it('opens popover, switches to German, persists preference, and closes', async () => {
    const w = mount(LocaleSwitch, { attachTo: document.body })
    const trigger = w.get('[data-testid="locale-switch"]')
    expect(trigger.text()).toContain('EN')
    expect(trigger.attributes('aria-expanded')).toBe('false')

    await trigger.trigger('click')
    expect(w.find('[data-testid="locale-switch-menu"]').exists()).toBe(true)
    expect(trigger.attributes('aria-expanded')).toBe('true')

    const setLocale = vi.spyOn(store, 'setLocale')
    await w.get('[data-locale-option="de"]').trigger('click')
    await nextTick()

    expect(setLocale).toHaveBeenCalledWith('de')
    expect(store.locale).toBe('de')
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe('de')
    expect(document.documentElement.lang).toBe('de')
    expect(w.find('[data-testid="locale-switch-menu"]').exists()).toBe(false)
    expect(trigger.text()).toContain('DE')
    w.unmount()
  })

  it('closes on Escape (claiming the event) and on click outside', async () => {
    const w = mount(LocaleSwitch, { attachTo: document.body })
    await w.get('[data-testid="locale-switch"]').trigger('click')
    expect(w.find('[data-testid="locale-switch-menu"]').exists()).toBe(true)

    const esc = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
    document.body.dispatchEvent(esc)
    await nextTick()
    expect(esc.defaultPrevented).toBe(true)
    expect(w.find('[data-testid="locale-switch-menu"]').exists()).toBe(false)

    await w.get('[data-testid="locale-switch"]').trigger('click')
    document.body.click()
    await nextTick()
    expect(w.find('[data-testid="locale-switch-menu"]').exists()).toBe(false)
    w.unmount()
  })

  it('works cleanly even when mounted without an active Pinia store', async () => {
    setActivePinia(undefined)
    const w = mount(LocaleSwitch, { attachTo: document.body })
    await w.get('[data-testid="locale-switch"]').trigger('click')
    await w.get('[data-locale-option="de"]').trigger('click')
    await nextTick()
    expect(getI18nLocale()).toBe('de')
    expect(document.documentElement.lang).toBe('de')
    w.unmount()
  })
})

describe('Settings LanguagePanel & reactive German UI rendering', () => {
  beforeEach(() => {
    localStorage.clear()
    setNavigatorLanguages(['en-US'])
    setI18nLocale('en')
    document.documentElement.lang = 'en'
    setActivePinia(createPinia())
    useLocaleStore().initLocale()
  })

  afterEach(() => {
    setI18nLocale('en')
    document.documentElement.lang = 'en'
  })

  it('LanguagePanel switches the UI language and updates headings reactively', async () => {
    const w = mount(LanguagePanel)
    expect(w.text()).toContain('Language')

    await w.get('[data-locale-option="de"]').trigger('click')
    await nextTick()
    expect(w.text()).toContain('Sprache')
    expect(document.documentElement.lang).toBe('de')
    w.unmount()
  })

  it('re-renders shared UI components from English to German live', async () => {
    const store = useLocaleStore()
    const theme = mount(ThemeChoice, { props: { theme: 'system' } })
    const failed = mount(LoadFailed)
    const dialog = mount(ConfirmDialog, {
      props: { visible: true, title: 'Confirm', message: 'Proceed?' },
      global: { stubs: { teleport: true } },
    })

    expect(theme.text()).toContain('Light')
    expect(theme.text()).toContain('Dark')
    expect(failed.text()).toContain("Couldn't load")
    expect(failed.text()).toContain('Try again')
    expect(dialog.text()).toContain('Cancel')

    store.setLocale('de')
    await nextTick()

    expect(theme.text()).toContain('Hell')
    expect(theme.text()).toContain('Dunkel')
    expect(failed.text()).toContain('Laden fehlgeschlagen')
    expect(failed.text()).toContain('Erneut versuchen')
    expect(dialog.text()).toContain('Abbrechen')

    theme.unmount()
    failed.unmount()
    dialog.unmount()
  })
})
