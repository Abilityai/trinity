/**
 * Connect my computer (ent#1912) — the words the dialog says, as pure functions.
 *
 * The dialog in Settings → MCP Keys issues a one-time code and shows one line to
 * paste into a coding agent. Every refusal the server can give maps here to a
 * plain sentence; no technical field name reaches the screen (operator ruling
 * 2026-12-11). Unit-tested in `tests/unit/connectComputer.spec.js`.
 */

export const BUTTON_LABEL = 'Connect my computer'
export const TITLE = 'Connect my computer'
export const INTRO = 'Paste this line into the coding agent on your computer. It connects that computer to this instance as you, with a new key that shows in this list.'
export const WORKSPACE_ONLY = 'Connecting your own computer is not available for your account yet.'
export const PRIVATE_NOTE = 'This instance is private: your computer needs Tailscale on and signed in to your network.'
export const SHORTCUT_SUMMARY = 'Have the Trinity plugin? Use this instead'
export const EXPIRED = 'This code has expired. Get a new code to try again.'
export const NEW_CODE = 'Get a new code'
export const COPY = 'Copy'
export const COPIED = 'Copied'

const SENTENCES = {
  workspace_only: WORKSPACE_ONLY,
  human_only: 'Only a signed-in person can connect a computer.',
  external_mcp_access_unverified: 'Could not check whether outside access is on. Try again in a moment.',
  connect_rate_limited: 'Too many codes in a short time. Wait a few minutes and try again.',
  connect_unavailable: 'Connecting is unavailable right now. Try again in a moment.',
}
const FALLBACK = 'That did not go through. Try again.'

/**
 * The sentence for a refusal. `off` names who turned outside access off and the
 * next step, which depends on whether the reader can turn it on.
 */
export function refusalSentence(code, { isAdmin = false } = {}) {
  if (code === 'external_mcp_access_off') return accessOffSentence(null, { isAdmin })
  return SENTENCES[code] || FALLBACK
}

const FEATURE_WORDS = { private_access: 'private access' }
const featureWords = (name) => FEATURE_WORDS[name] || String(name || '').replace(/_/g, ' ')

/** Outside access is off: say so, say who, say the next step. */
export function accessOffSentence(state, { isAdmin = false } = {}) {
  const by = state && (state.set_by || state.followed_by)
  const head = "Your computer can't reach this instance's tools yet: outside access is off"
  const who = by ? ` (turned off by ${featureWords(by)}).` : '.'
  const next = isAdmin
    ? ' Turn on External MCP access at the top of this page, then press Connect my computer again.'
    : ' Ask an admin to turn on outside access in Settings → MCP Keys.'
  return head + who + next
}

/** The refusal code out of an error answer, or '' when there is none. */
export function refusalCode(error) {
  const detail = error?.response?.data?.detail
  return detail && typeof detail === 'object' ? String(detail.code || '') : ''
}

/** Seconds left as `m:ss`, never negative. */
export function formatRemaining(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

/** The plain-text countdown line. */
export function countdownText(seconds) {
  return `Works once, for ${formatRemaining(seconds)} more.`
}

/** A Workspace-only person: a role outside the operator ladder, or `user`. */
export function isWorkspaceOnlyRole(role) {
  return !['operator', 'creator', 'admin'].includes(role)
}
