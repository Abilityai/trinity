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
}

/** The strip's short form of a kind label: "Script" → "S", "AI" → "AI", "Person" → "P". */
export function kindShort(label) {
  const s = String(label || '')
  if (!s) return '?'
  return s === s.toUpperCase() ? s : s[0]
}
