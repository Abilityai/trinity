/**
 * Shared display helpers for the Workflows screens (trinity-enterprise#1551).
 * Words come from the server (`*_text`, `label`, `name`); these only pick a
 * badge tone for a state. Times are never formatted here: every time on these
 * pages is the server's `<field>_text` ("Today 15:28", in UTC).
 */
export const KIND_VARIANT = { script: 'neutral', ai: 'purple', person: 'urgent', unknown: 'neutral' }
export const STATUS_VARIANT = { active: 'success', paused: 'warning', not_active: 'neutral' }
export const RUN_VARIANT = {
  running: 'info',
  queued: 'neutral',
  completed: 'success',
  stopped: 'danger',
  cancelled: 'neutral',
  rejected: 'neutral',
  refused: 'neutral',
  // A running run whose only live steps wait for an approval (display state, ent#1639).
  waiting_on_person: 'urgent',
}

/** The badge variant of a run: its display state when the read gives one, else its state. */
export function runVariant(r) {
  return RUN_VARIANT[r?.display_state || r?.state] || 'neutral'
}

/** The strip's short form of a kind label: "Script" → "S", "AI" → "AI", "Person" → "P". */
export function kindShort(label) {
  const s = String(label || '')
  if (!s) return '?'
  return s === s.toUpperCase() ? s : s[0]
}

/** A person's short name: the part of an email before `@`; any other name as it is. */
export function shortName(s) {
  const t = String(s || '').trim()
  const at = t.indexOf('@')
  return at > 0 ? t.slice(0, at) : t
}

/** The dot colour of a run state (a list's last run, a recent-runs row). */
export const RUN_DOT = {
  running: 'bg-status-info-500',
  queued: 'bg-gray-400 dark:bg-gray-500',
  completed: 'bg-status-success-500',
  stopped: 'bg-status-danger-500',
  cancelled: 'bg-gray-400 dark:bg-gray-500',
  rejected: 'bg-gray-400 dark:bg-gray-500',
  refused: 'bg-gray-400 dark:bg-gray-500',
  waiting_on_person: 'bg-status-urgent-500',
}
export const runDot = (r) => RUN_DOT[r?.display_state || r?.state] || 'bg-gray-400 dark:bg-gray-500'

/** The dot colour of a workflow's state. */
export const STATUS_DOT = {
  active: 'bg-status-success-500',
  paused: 'bg-status-warning-500',
  not_active: 'bg-gray-400 dark:bg-gray-500',
  archived: 'ring-1 ring-inset ring-gray-400 dark:ring-gray-500', // trinity-enterprise#1655: a hollow dot — kept, not running
}

/**
 * The seat of a person step in short words (ent#1639): "The primary of piper decides; …"
 * → "Primary of piper". Empty when there is nothing to shorten.
 */
export function seatShort(text) {
  const t = String(text || '').trim().replace(/^the\s+/i, '').split(/\s+decides\b|[;.]/)[0].trim()
  return t ? t[0].toUpperCase() + t.slice(1) : ''
}

/** The one-word state of a run for a one-line row; the server's sentence stays the title. */
const RUN_STATE_SHORT = {
  waiting_on_person: 'Waiting', running: 'Running', queued: 'Queued', stopped: 'Stopped',
  completed: 'Completed', cancelled: 'Cancelled', rejected: 'Rejected', refused: 'Refused',
}
export const runStateShort = (r) => RUN_STATE_SHORT[r?.display_state || r?.state] || r?.state_text || ''
