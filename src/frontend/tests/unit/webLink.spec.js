/**
 * The one rule for a link whose address an agent, a file, a remote or a
 * gateway wrote. `webLink` accepts a web address; `linkHref` also accepts a
 * path in this app and a `mailto:` or `tel:` address. What either returns is
 * what the browser opens: a web address lands on the host it names, and a path
 * lands in this app.
 *
 * The cases and the generated corpus come from `tests/fixtures/link_addresses.json`,
 * which `tests/unit/test_dashboard_link_widget_address.py` runs through the
 * agent server's dashboard validator: both must accept the same set.
 */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { createHash } from 'node:crypto'
import { describe, expect, it } from 'vitest'
import { linkHref, webLink } from '../../src/utils/webLink'
import { webLink as cardsWebLink } from '../../src/utils/assistantCards'

const TABLE = JSON.parse(readFileSync(
  fileURLToPath(new URL('../../../../tests/fixtures/link_addresses.json', import.meta.url)), 'utf8'))
const BASE = 'https://app.example.test/agents/report-agent'
const APP_ORIGIN = new URL(BASE).origin

const isWeb = (lands) => typeof lands === 'string' && /^https?:/.test(lands)
const rows = (pick) => TABLE.cases.filter((c) => pick(c.lands)).map((c) => [c.value, c.lands])

/** Where the browser goes when a page at BASE has `<a href=out>`, and the
 *  address it shows: the parsed form must parse to itself again. */
function opened(out) {
  const url = new URL(out, BASE)
  expect(new URL(url.href).href).toBe(url.href)
  return url
}

function landsAsClaimed(out, lands) {
  const url = opened(out)
  if (lands === 'app') {
    expect(url.origin).toBe(APP_ORIGIN)
    // Serialised back to a path, it still names this app.
    expect(new URL(url.pathname + url.search + url.hash, BASE).origin).toBe(APP_ORIGIN)
  } else if (lands === 'contact') {
    expect(['mailto:', 'tel:']).toContain(url.protocol)
  } else {
    expect(url.origin).toBe(lands)
  }
}

describe('webLink: a web address only', () => {
  it.each(rows(isWeb))('%o lands on %s', (value, lands) => {
    const out = webLink(value)
    expect(out).not.toBe('')
    expect(new URL(out).href).toBe(out)
    landsAsClaimed(out, lands)
  })

  it.each(rows((l) => !isWeb(l)))('%o is not a web address', (value) => {
    expect(webLink(value)).toBe('')
  })

  it('is the same function the assistant cards export', () => {
    expect(cardsWebLink).toBe(webLink)
  })
})

describe('linkHref: a web address, a path in this app, or mailto:/tel:', () => {
  it.each(rows(isWeb))('%o lands on %s', (value, lands) => {
    expect(linkHref(value)).toBe(webLink(value))
    landsAsClaimed(linkHref(value), lands)
  })

  it.each(rows((l) => l === 'app'))('%o stays in the app as written', (value) => {
    expect(linkHref(value)).toBe(value)
    landsAsClaimed(value, 'app')
  })

  it.each(rows((l) => l === 'contact'))('%o is a contact link as written', (value) => {
    expect(linkHref(value)).toBe(value)
    landsAsClaimed(value, 'contact')
  })

  it.each(rows((l) => l === null))('%o is not a link', (value) => {
    expect(linkHref(value)).toBe('')
  })

  it.each([null, undefined, 42, true, { href: 'https://example.com' }, ['https://example.com']])(
    '%o (not a string) is not a link', (value) => {
      expect(linkHref(value)).toBe('')
      expect(webLink(value)).toBe('')
    })

  it('takes addresses up to 2048 characters', () => {
    expect(linkHref(`/${'a'.repeat(2047)}`)).not.toBe('')
    expect(linkHref(`/${'a'.repeat(2048)}`)).toBe('')
    expect(webLink(`https://example.com/${'a'.repeat(2100)}`)).toBe('')
  })
})

/** The generated corpus, built the same way as the Python test builds it:
 *  a prefix, then 1 to max_tokens tokens, picked by a MINSTD generator. */
function corpus({ seed, count, max_tokens: maxTokens, prefixes, tokens }) {
  let state = seed
  const next = () => { state = (state * 48271) % 2147483647; return state }
  const out = []
  for (let i = 0; i < count; i++) {
    const n = 1 + (next() % maxTokens)
    let s = prefixes[next() % prefixes.length]
    for (let j = 0; j < n; j++) s += tokens[next() % tokens.length]
    out.push(s)
  }
  return out
}

describe('the generated corpus', () => {
  const accepted = corpus(TABLE.corpus).filter((s) => linkHref(s) !== '')

  it('every accepted string opens the host it names, a path in this app, or a contact link', () => {
    expect(accepted.length).toBeGreaterThan(100)
    for (const s of accepted) {
      const url = opened(linkHref(s))
      const written = /^(https?):\/\/([^/?#]*)/i.exec(s)
      if (written) {
        // The scheme, host and port the browser opens are the ones written.
        const [, scheme, authority] = written
        const [, host, port] = /^(\[[^\]]*\]|[^:]*)(?::(\d+))?$/.exec(authority)
        expect(url.protocol, s).toBe(`${scheme.toLowerCase()}:`)
        if (host.startsWith('[')) expect(url.hostname, s).toBe(new URL(`http://${host}`).hostname)
        else expect(url.hostname, s).toBe(host.toLowerCase())
        const defaultPort = scheme.toLowerCase() === 'https' ? 443 : 80
        expect(url.port, s).toBe(port === undefined || Number(port) === defaultPort ? '' : String(Number(port)))
      } else if (s.startsWith('/')) {
        expect(linkHref(s), s).toBe(s)
        expect(url.origin, s).toBe(APP_ORIGIN)
        expect(new URL(url.pathname + url.search + url.hash, BASE).origin, s).toBe(APP_ORIGIN)
      } else {
        expect(linkHref(s), s).toBe(s)
        expect(['mailto:', 'tel:'], s).toContain(url.protocol)
      }
    }
  })

  it('accepts exactly the set the agent-side validator accepts', () => {
    const digest = createHash('sha256').update(accepted.join('\n'), 'utf8').digest('hex')
    expect({ count: accepted.length, sha256: digest })
      .toEqual({ count: TABLE.corpus.accepted_count, sha256: TABLE.corpus.accepted_sha256 })
  })
})
