/**
 * Shared display helpers for the Workflows screens (trinity-enterprise#1551).
 * Words come from the server (`*_text`, `label`, `name`); these only pick a
 * badge tone for a state and format a time.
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

/** A short local time: "09:02" today, "Mon 09:02" this week, else "30 Nov". */
export function when(at, now = new Date()) {
  if (!at) return ''
  const d = new Date(at)
  if (Number.isNaN(d.getTime())) return ''
  const hm = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  if (d.toDateString() === now.toDateString()) return hm
  if (now - d < 6 * 86400000) return `${d.toLocaleDateString([], { weekday: 'short' })} ${hm}`
  return d.toLocaleDateString([], { day: 'numeric', month: 'short' })
}
