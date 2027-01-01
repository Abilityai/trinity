/**
 * The one rule for a link whose address the platform did not write itself: an
 * agent, a file such as `dashboard.yaml`, a git remote, or a gateway.
 *
 * - `webLink(raw)`: an http(s) address, returned as the browser parses it.
 * - `linkHref(raw)`: that, or a path in this app (`/…`), or a `mailto:` or
 *   `tel:` address, each returned as written.
 * - Anything else returns '' and the caller shows text, never a link.
 *
 * The rule is a strict grammar, so that an accepted address lands where it
 * reads: a web address on the host it names, a path in this app.
 * - Every address is printable ASCII without spaces or `\`, 1–2048 characters.
 * - A web address is `http://` or `https://`, then a host and an optional port
 *   (at most 65535), then nothing or `/`, `?` or `#` and the rest. A host is
 *   dot-separated labels of letters, digits, `-` and `_` (none empty, none
 *   starting `xn--`), a dotted-quad IPv4 address when the last label is a
 *   number, or a bracketed IPv6 address in hex groups. There is no room for a
 *   user name or password.
 * - A path in this app starts with one `/`, and no segment of its path is made
 *   only of `.` and `%2e`.
 * - A contact address is `mailto:` or `tel:` and at least one more character,
 *   not `/`.
 *
 * The agent server's dashboard validator is a line-for-line mirror of this
 * module (`docker/base-image/agent_server/routers/dashboard.py::_is_link_address`);
 * both are tested against `tests/fixtures/link_addresses.json`.
 */

const PLAIN = /^[\x21-\x5b\x5d-\x7e]{1,2048}$/
const WEB = /^https?:\/\/([^/?#]*)(?:[/?#].*)?$/i
const AUTHORITY = /^(\[[0-9a-f:]+\]|[^:[\]]+)(?::([0-9]{1,5}))?$/i
const LABEL = /^[a-z0-9_-]+$/i
const ACE_LABEL = /^xn--/i
const NUMERIC_LABEL = /^(?:[0-9]+|0x[0-9a-f]*)$/i
const QUAD_PART = /^(?:0|[1-9][0-9]{0,2})$/
const HEX_GROUP = /^[0-9a-f]{1,4}$/i
const DOT_SEGMENT = /^(?:\.|%2e)+$/i
const CONTACT = /^(?:mailto|tel):[^/]/i

function isIpv6(inner) {
  const halves = inner.split('::')
  if (halves.length > 2) return false
  const groups = []
  for (const half of halves) {
    if (half !== '') groups.push(...half.split(':'))
  }
  if (!groups.every((g) => HEX_GROUP.test(g))) return false
  return halves.length === 2 ? groups.length <= 7 : groups.length === 8
}

function isHost(host) {
  if (host.startsWith('[')) return isIpv6(host.slice(1, -1))
  const labels = host.split('.')
  if (!labels.every((l) => LABEL.test(l) && !ACE_LABEL.test(l))) return false
  if (!NUMERIC_LABEL.test(labels[labels.length - 1])) return true
  return labels.length === 4 && labels.every((l) => QUAD_PART.test(l) && Number(l) <= 255)
}

function isWebAddress(raw) {
  if (typeof raw !== 'string' || !PLAIN.test(raw)) return false
  const web = WEB.exec(raw)
  if (!web) return false
  const authority = AUTHORITY.exec(web[1])
  if (!authority) return false
  if (authority[2] !== undefined && Number(authority[2]) > 65535) return false
  return isHost(authority[1])
}

function isAppPath(raw) {
  if (typeof raw !== 'string' || !PLAIN.test(raw)) return false
  if (raw[0] !== '/' || raw[1] === '/') return false
  const path = raw.split(/[?#]/, 1)[0]
  return !path.split('/').some((segment) => DOT_SEGMENT.test(segment))
}

function isContact(raw) {
  return typeof raw === 'string' && PLAIN.test(raw) && CONTACT.test(raw)
}

/** An http(s) address, as the browser parses it; '' otherwise. */
export function webLink(raw) {
  if (!isWebAddress(raw)) return ''
  try {
    return new URL(raw).href
  } catch {
    return ''
  }
}

/** `webLink(raw)`, or a path in this app, or a `mailto:`/`tel:` address, as written; '' otherwise. */
export function linkHref(raw) {
  if (isWebAddress(raw)) return webLink(raw)
  if (isAppPath(raw) || isContact(raw)) return raw
  return ''
}
