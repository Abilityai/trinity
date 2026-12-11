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

  it('does not count a Hangul filler as a letter', () => {
    // U+3164 and its halfwidth twin U+FFA0 are letters to Unicode but draw
    // nothing: a label made of them alone would give a blank tile.
    expect(initials('\u3164')).toBe('?')
    expect(initials('\uFFA0')).toBe('?')
    expect(initials('\u3164\uFFA0 \u3164')).toBe('?')
    // between words a filler is a space
    expect(initials('\u3164Zeta\u3164Desk')).toBe('ZD')
    expect(initials('\uFFA0Zeta')).toBe('ZE')
    // real Hangul is untouched
    expect(initials('한국 데스크')).toBe('한데')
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
    // Read whole where the browser knows the conjunct; otherwise the dead "क्"
    // is kept apart from the next initial. Never fused into "क्घ".
    expect(['क्\u200Dषघ', 'क्\u200Cघ']).toContain(initials('क्\u200Dष घर'))
    // Persian uses ZERO WIDTH NON-JOINER inside a word.
    expect(initials('می\u200Cخواهم کتاب')).toBe('مک')
  })

  it('keeps a vowel-less consonant apart from the next initial', () => {
    // Kannada, Gurmukhi, Tamil, Sinhala: the first character ends in the sign
    // that kills its vowel; joined directly it would draw a syllable that is
    // not in the label.
    expect(initials('ಪ್ರಿಯಾ ತಂಡ')).toBe('ಪ್\u200Cತಂ')
    expect(initials('ਪ੍ਰੀਤ ਟੀਮ')).toBe('ਪ੍\u200Cਟੀ')
    expect(initials('ஸ்ரீ தேவி')).toBe('ஸ்\u200Cதே')
    expect(initials('ප්\u200Dරියා කණ්ඩායම')).toBe('ප්\u200Cක')
    // an initial that ends in a letter or a spacing sign is joined as before
    expect(initials('किताब घर')).toBe('किघ')
    expect(initials('Привіт Світ')).toBe('ПС')
  })

  it('skips a Thai or Lao vowel that is written before its consonant', () => {
    // Stored vowel-first ("โ" then "ร"), read consonant-first.
    expect(initials('โรงเรียน ไทย')).toBe('รท')
    expect(initials('เกม ดี')).toBe('กดี')
    expect(initials('ใจดี')).toBe('จดี')
    expect(initials('ໂຮງຮຽນ ລາວ')).toBe('ຮລ')
    // a consonant-first word is untouched
    expect(initials('กรุงเทพ ธนบุรี')).toBe('กธ')
    // Thai and Lao are written without spaces: in a one-word label the second
    // initial is the next consonant, never a vowel on its own.
    expect(initials('สเปน')).toBe('สป')
    expect(initials('ผู้เชี่ยวชาญ')).toBe('ผู้\u200Cชี่')
    expect(initials('ສເປນ')).toBe('ສປ')
    expect(initials('ກເຣັກ')).toBe('ກຣັ')
    // every such vowel in the word goes, not only the first
    expect(initials('โอเค')).toBe('อค')
    expect(initials('เกเร')).toBe('กร')
  })

  it('takes the first written letter, not a per-language abbreviation', () => {
    // The Arabic article is part of the word, as "The" is in "The Hague Desk".
    expect(initials('مكتب الدعم')).toBe('ما')
    expect(initials('The Hague Desk')).toBe('TH')
  })

  it('leaves emoji decoration out of an initial', () => {
    expect(initials('Desk 2\uFE0F\u20E3')).toBe('D2')
    expect(initials('1\uFE0F\u20E3 Desk')).toBe('1D')
    expect(initials('Zeta\uFE0F Desk')).toBe('ZD')
    expect(initials('Zeta\uFE0E Desk')).toBe('ZD')
    // a keycap mark with no presentation selector before it
    expect(initials('Desk 2\u20E3')).toBe('D2')
    // between letters or digits such a mark still ends the word, as it always did
    expect(initials('1\uFE0F\u20E3Support Desk')).toBe('1S')
    expect(initials('Team1\uFE0F\u20E3Alpha Bravo')).toBe('TA')
    expect(initials('Zeta\uFE0FDesk Ops')).toBe('ZD')
    expect(initials('Zeta\uFE0EDesk Ops')).toBe('ZD')
  })

  it('drops every joiner at the end of an initial', () => {
    expect(initials('a\u200D\u200D b')).toBe('AB')
    expect(initials('a\u200C\u200D b\u200D')).toBe('AB')
  })

  it('counts characters, not code units, when it upper-cases', () => {
    // "ǰ" upper-cases to J + a combining caron: still one character.
    expect(initials('ǰ x')).toBe('J\u030C\u200CX')
  })

  it('takes a whole character where that is more than a letter and its marks', () => {
    // Thai "กำ" ends in a spacing vowel sign; half-width "ｶﾞ" ends in a sound mark.
    expect(initials('กำพล ขยัน')).toBe('กำข')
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

  it('keeps a Georgian letter as typed rather than as a Mtavruli capital', () => {
    // toUpperCase() maps Mkhedruli (U+10D0-U+10FF) to Mtavruli (U+1C90-U+1CBF),
    // a form Georgian keeps for all-caps titles, not for a word's first letter.
    expect(initials('ქართული მაგიდა')).toBe('ქმ')
    expect(initials('საქართველო')).toBe('სა')
    // a Latin letter next to it is still upper-cased
    expect(initials('ქართული desk')).toBe('ქD')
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
    ['q\u0323\u0301uality Desk', 'Q\u0323\u0301\u200CD'],
    ['प्रिया देसाई', null],
    ['ප්\u200Dරියා කණ්ඩායම', 'ප්\u200Cක'],
    ['می\u200Cخواهم', 'می'],
    ['โรงเรียน ไทย', 'รท'],
    ['สเปน', 'สป'],
    ['a\u200D\u200D b', 'AB'],
    ['\u{20000}\u{20001}', '\u{20000}\u{20001}'],
    ['\u{20000} \u{20001}', '\u{20000}\u{20001}'],
    ['ßeta ßand', 'ßß'],
    ['Zeta Desk', 'ZD'],
    ['\u0301\u0302Zeta Desk', 'ZD'],
    ['می\u200Cخواهم کتاب', 'مک'],
    ['Ελληνικό Γραφείο', 'ΕΓ'],
    ['日本語デスク', '日本'],
    ['ქართული მაგიდა', 'ქმ'],
    ['\u3164', '?'],
    ['\u3164Zeta\uFFA0Desk', 'ZD'],
    ['', '?'],
  ]

  it('gives the same answers in a browser that has Intl but no Segmenter', async () => {
    vi.stubGlobal('Intl', { ...Intl, Segmenter: undefined })
    const fn = await load()
    for (const [label, want] of cases) if (want !== null) expect(fn(label), label).toBe(want)
  })

  it('gives the same answers with no Intl at all', async () => {
    vi.stubGlobal('Intl', undefined)
    const fn = await load()
    for (const [label, want] of cases) if (want !== null) expect(fn(label), label).toBe(want)
  })

  it('falls back to a letter and its marks where only the Segmenter knows better', async () => {
    vi.stubGlobal('Intl', { ...Intl, Segmenter: undefined })
    const fn = await load()
    // a conjunct the Segmenter may read whole is a dead consonant here, kept apart
    expect(fn('प्रिया देसाई')).toBe('प्\u200Cदे')
    expect(fn('क्\u200Dष घर')).toBe('क्\u200Cघ')
    // a joiner is never a character of its own: the second initial is the next letter
    expect(fn('क्\u200Dष')).toBe('क्\u200Cष')
    // Javanese and Balinese kill the vowel with a spacing sign; still kept apart
    expect(fn('ꦱ꧀ꦫꦶ ꦢꦺ')).toBe('ꦱ꧀\u200Cꦢꦺ')
    expect(fn('ᬰ᭄ᬭᬶ ᬤᬾ')).toBe('ᬰ᭄\u200Cᬤᬾ')
  })

  it('keeps a bare consonant apart for every spacing vowel-killing sign', async () => {
    vi.stubGlobal('Intl', { ...Intl, Segmenter: undefined })
    const fn = await load()
    // [consonant, sign]: Tagalog, Hanunoo, Balinese, Sundanese, Batak (two),
    // Rejang, Javanese, Sharada, Khojki, Grantha, Tulu-Tigalari, Takri,
    // Dives Akuru, Kawi
    const signs = [
      ['\u1703', '\u1715'], ['\u1723', '\u1734'], ['\u1B13', '\u1B44'], ['\u1B8A', '\u1BAA'],
      ['\u1BC0', '\u1BF2'], ['\u1BC0', '\u1BF3'], ['\uA930', '\uA953'], ['\uA98F', '\uA9C0'],
      ['\u{11191}', '\u{111C0}'], ['\u{11208}', '\u{11235}'], ['\u{11315}', '\u{1134D}'],
      ['\u{11390}', '\u{113CF}'], ['\u{1168A}', '\u{116B6}'], ['\u{1190C}', '\u{1193D}'], ['\u{11F12}', '\u{11F41}'],
    ]
    for (const [c, sign] of signs) {
      expect(fn(`${c}${sign}${c} ${c}`), sign.codePointAt(0).toString(16)).toBe(`${c}${sign}\u200C${c}`)
    }
    expect(fn('กำพล ขยัน')).toBe('กข')
    expect(fn('ｶﾞｸ ﾃﾞｽｸ')).toBe('ｶﾃ')
  })

  it('and with the Segmenter, for the same labels', async () => {
    const fn = await load()
    for (const [label, want] of cases) if (want !== null) expect(fn(label), label).toBe(want)
  })
})
