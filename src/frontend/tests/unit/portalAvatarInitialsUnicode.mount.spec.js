// @vitest-environment jsdom
/**
 * #5068 — the initials on a Workspace avatar tile come from the agent's display
 * label (since #4569), and a label can be in any script. The tile must show the
 * label's own letters, not "?" and not the label with its accented letters
 * dropped.
 */
import { describe, it, expect } from 'vitest'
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
  })

  it('treats an accent typed as a separate combining mark as part of its letter', () => {
    // "É" as E + U+0301: the mark is not a word break and is not dropped.
    expect(initials('Émile Zola')).toBe('ÉZ')
    // A letter that only exists with its sign (Devanagari "कि") stays whole.
    expect(initials('किताब घर')).toBe('किघ')
  })

  it('takes whole characters, never half of a surrogate pair', () => {
    // U+20000 and U+20001 (CJK Extension B) are two UTF-16 units each.
    expect(initials('\u{20000}\u{20001}')).toBe('\u{20000}\u{20001}')
    expect(initials('\u{20000} \u{20001}')).toBe('\u{20000}\u{20001}')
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
