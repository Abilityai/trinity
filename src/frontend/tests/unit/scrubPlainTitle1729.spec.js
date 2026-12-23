/**
 * abilityai/trinity-enterprise#1729 — `plainTitle` reduces a report title to
 * one plain line before it is sent. The intake applies the same rules, so this
 * table is also the reference for that side.
 */
import { describe, expect, it } from 'vitest'
import { plainTitle, scrub } from '../../src/utils/scrub.js'

describe('plainTitle', () => {
  it.each([
    ['a plain title is left as it is', 'Save fails on the Files tab', 'Save fails on the Files tab'],
    ['CR, LF and tab become one space', 'Save\r\nfails\there', 'Save fails here'],
    ['Unicode line and paragraph separators too', 'Save fails here', 'Save fails here'],
    ['other control characters too', 'Save\u0000\u001bfails\u0085here', 'Save fails here'],
    ['a heading cannot start the line', '### Save fails', 'Save fails'],
    ['repeated heading marks go too', '# # Save fails', 'Save fails'],
    ['a heading after a line break is just text', 'Save fails\n## added heading', 'Save fails ## added heading'],
    ['an inline link keeps its text', 'see [the log](https://x.example/l)', 'see the log'],
    ['an image keeps its alt text', 'icon ![alt](https://x.example/a.png)', 'icon alt'],
    ['a link around an image keeps the words', '[![alt](https://x.example/i)](https://x.example/l)', 'alt'],
    ['a reference link keeps its text', 'see [the log][1]', 'see the log'],
    ['tags and autolinks lose their brackets', '<img src=x> <https://x.example>', 'img src=x https://x.example'],
    ['a quote mark cannot start the line', '> quoted', 'quoted'],
    ['only markup leaves nothing', '![](https://x.example/p.png) <>', ''],
  ])('%s', (_label, input, expected) => {
    expect(plainTitle(input)).toBe(expected)
  })

  it('returns an empty string for anything that is not a string', () => {
    expect(plainTitle(undefined)).toBe('')
    expect(plainTitle(42)).toBe('')
  })

  it('keeps the redaction marker the scrubber leaves', () => {
    expect(plainTitle(scrub('key trinity_mcp_abc123 leaked'))).toBe('key [REDACTED] leaked')
  })
})
