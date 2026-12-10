// @vitest-environment jsdom
/**
 * #5068 — the initials on a Workspace avatar tile come from the agent's display
 * label (since #4569), and a label can be in any script. The tile must show the
 * label's own letters, not "?" and not the label with its accented letters
 * dropped.
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'

import PortalAvatar from '../../src/components/portal/PortalAvatar.vue'
import { initials } from '../../src/components/portal/portalUtils'

const tile = (name) => mount(PortalAvatar, { props: { name, size: 40 } }).text()

describe('initials() reads letters and digits of every script (#5068)', () => {
  it.each([
    ['Привіт Світ', 'ПС'],
    ['привіт світ', 'ПС'],
    ['Їжак', 'ЇЖ'],
    ['日本語デスク', '日本'],
    ['Émile Zola Desk', 'ÉZ'],
    ['Ünïcode Désk', 'ÜD'],
    ['Ελληνικό Γραφείο', 'ΕΓ'],
    ['مكتب الدعم', 'ما'],
    ['Ζ', 'Ζ'],
    ['٣ مكتب', '٣م'],
  ])('%s → %s', (label, want) => {
    expect(initials(label)).toBe(want)
  })

  it('keeps what it did for Latin labels and slugs', () => {
    expect(initials('Zeta Desk')).toBe('ZD')
    expect(initials('rc2-ptl-desk')).toBe('RP')
    expect(initials('zeta')).toBe('ZE')
    expect(initials('a')).toBe('A')
    expect(initials('3d printer')).toBe('3P')
    // a label that is not a string is read as its text
    expect(initials(42)).toBe('42')
    expect(initials('  --  alpha__beta  ')).toBe('AB')
  })

  it('still answers "?" when there is no letter or digit at all', () => {
    expect(initials('')).toBe('?')
    expect(initials(null)).toBe('?')
    expect(initials(undefined)).toBe('?')
    expect(initials('— … !')).toBe('?')
    expect(initials('🚀 ✨')).toBe('?')
    // a combining mark with no letter under it is not a word
    expect(initials('\u0301 \u0301')).toBe('?')
    expect(initials('\u0301 Zeta Desk')).toBe('ZD')
    expect(initials('\u0301Zeta Desk')).toBe('ZD')
    expect(initials('Zeta \u0301Desk')).toBe('ZD')
    expect(initials('\u0301\u0302Zeta \u0301\u0302\u0303Desk')).toBe('ZD')
    expect(initials('\u200DZeta \u200C\u0301Desk')).toBe('ZD')
  })

  it('treats an accent typed as a separate combining mark as part of its letter', () => {
    // "É" as E + U+0301: the mark is not a word break and is not dropped.
    expect(initials('Émile Zola')).toBe('ÉZ')
    // A letter that only exists with its sign (Devanagari "कि") stays whole.
    expect(initials('किताब घर')).toBe('किघ')
    // the same for the second word's initial
    expect(initials('घर किताब')).toBe('घकि')
    expect(initials('Zola E\u0301mile')).toBe('ZÉ')
  })

  it('does not break a word at a joiner inside it', () => {
    // "क्" + ZERO WIDTH JOINER + "ष" is one word; the second initial is the second word's.
    const out = initials('क्\u200Dष घर')
    expect(out.startsWith('क्\u200D')).toBe(true)
    expect(out.endsWith('घ')).toBe(true)
    // Persian uses ZERO WIDTH NON-JOINER inside a word.
    expect(initials('می\u200Cخواهم کتاب')).toBe('مک')
  })

  it('takes a whole character where that is more than a letter and its marks', () => {
    // Thai "กำ" ends in a spacing vowel sign; half-width "ｶﾞ" ends in a sound mark.
    expect(initials('กำพล ใจดี')).toBe('กำใ')
    expect(initials('ｶﾞｸ ﾃﾞｽｸ')).toBe('ｶﾞﾃﾞ')
  })

  it('takes whole characters, never half of a surrogate pair', () => {
    // U+20000 and U+20001 (CJK Extension B) are two UTF-16 units each.
    expect(initials('\u{20000}\u{20001}')).toBe('\u{20000}\u{20001}')
    expect(initials('\u{20000} \u{20001}')).toBe('\u{20000}\u{20001}')
  })

  it('keeps a letter as typed when its upper case is two letters', () => {
    expect(initials('ßeta ßand')).toBe('ßß')
    expect(initials('ßeta')).toBe('ßE')
    expect(initials('ŉ ŉ')).toBe('ŉŉ')
  })

  it('never returns more than two characters', () => {
    // "ß" upper-cases to "SS"; an initial stays one character.
    for (const label of ['ßeta ßand', 'ŉ ŉ', 'ǆ ǆ', 'Привіт Світ', 'Zeta Desk']) {
      const out = initials(label)
      expect(Array.from(out.normalize('NFC')).length, label).toBeLessThanOrEqual(2)
      expect(out, label).not.toBe('?')
    }
  })
})

describe('PortalAvatar tile (#5068)', () => {
  it('shows the label\'s own initials for a Ukrainian label', () => {
    expect(tile('Привіт Світ')).toBe('ПС')
  })
  it('shows them for a Japanese label and an accented Latin label', () => {
    expect(tile('日本語デスク')).toBe('日本')
    expect(tile('Émile Zola Desk')).toBe('ÉZ')
  })
  it('is unchanged for a Latin label', () => {
    expect(tile('Zeta Desk')).toBe('ZD')
  })
})

describe('initials() without Intl.Segmenter (#5068)', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.resetModules()
  })

  const load = async () => {
    vi.resetModules()
    return (await import('../../src/components/portal/portalUtils')).initials
  }
  const cases = [
    ['Привіт Світ', 'ПС'],
    ['Émile Zola Desk', 'ÉZ'],
    ['E\u0301mile Zola', 'ÉZ'],
    ['किताब घर', 'किघ'],
    ['q\u0323\u0301uality Desk', 'Q\u0323\u0301D'],
    ['\u{20000}\u{20001}', '\u{20000}\u{20001}'],
    ['\u{20000} \u{20001}', '\u{20000}\u{20001}'],
    ['ßeta ßand', 'ßß'],
    ['Zeta Desk', 'ZD'],
    ['\u0301\u0302Zeta Desk', 'ZD'],
    ['می\u200Cخواهم کتاب', 'مک'],
    ['Ελληνικό Γραφείο', 'ΕΓ'],
    ['日本語デスク', '日本'],
    ['', '?'],
  ]

  it('gives the same answers in a browser that has Intl but no Segmenter', async () => {
    vi.stubGlobal('Intl', { ...Intl, Segmenter: undefined })
    const fn = await load()
    for (const [label, want] of cases) expect(fn(label), label).toBe(want)
  })

  it('gives the same answers with no Intl at all', async () => {
    vi.stubGlobal('Intl', undefined)
    const fn = await load()
    for (const [label, want] of cases) expect(fn(label), label).toBe(want)
  })

  it('falls back to a letter and its marks where only the Segmenter knows better', async () => {
    vi.stubGlobal('Intl', { ...Intl, Segmenter: undefined })
    const fn = await load()
    expect(fn('กำพล ใจดี')).toBe('กใ')
    expect(fn('ｶﾞｸ ﾃﾞｽｸ')).toBe('ｶﾃ')
  })

  it('and with the Segmenter, for the same labels', async () => {
    const fn = await load()
    for (const [label, want] of cases) expect(fn(label), label).toBe(want)
  })
})
