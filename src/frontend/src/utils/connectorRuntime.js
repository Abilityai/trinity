/**
 * What works on an agent's connector, from its runtime.
 *
 * Both facts are decided in the agent image before a turn starts
 * (`agent_server/services/turn_scope.py`), so the backend reports neither per
 * agent and the panels read the agent's `runtime`. An absent or unreadable
 * value is Claude Code, so nothing is held back on a payload that does not say.
 *
 * Connector keys: whoever uses a key is a visitor, the owner who made it
 * included, and an OpenCode agent refuses every visitor's conversation before
 * it starts (reason `visitor_cannot_run_on_runtime`), whatever the visitor
 * switch says. So on OpenCode a key never runs a turn, and the panels that make
 * one say so instead of offering it. The owner and admins still reach the agent
 * from an outside app as themselves.
 *
 * A share alone: see `shareRefusedOn` below.
 */

/** The runtime on which a connector key is refused. */
export const KEY_REFUSING_RUNTIME = 'opencode'

/**
 * @param {string|null|undefined} runtime the agent's runtime id
 * @returns {boolean} true when a connector key cannot run on this agent
 */
export function connectorKeyRefused(runtime) {
  return typeof runtime === 'string' && runtime.trim().toLowerCase() === KEY_REFUSING_RUNTIME
}

/** The reason a held key control carries on hover. */
export const KEY_REFUSED_REASON =
  'Connector keys do not work on this agent: it runs on OpenCode.'

/**
 * The two sentences a connector panel shows on an OpenCode agent.
 *
 * @param {{ canSignIn?: boolean }} opts canSignIn: this instance lets a person
 *   sign in from an outside app (a sign-in address, or the email sign-in in the
 *   chat). Without it, the way in as yourself is your own MCP API key.
 * @returns {string}
 */
export function connectorKeyRefusedNote({ canSignIn = false } = {}) {
  const refused =
    'Connector keys do not work on this agent: it runs on OpenCode, which refuses every ' +
    'conversation that comes through a key, yours included.'
  const instead = canSignIn
    ? 'You or an admin can still use it from an outside app by signing in there with your own account.'
    : 'You or an admin can still use it from an outside app with your own MCP API key, made under Settings › MCP Keys.'
  return `${refused} ${instead}`
}

/** The callout the note sits in: the warning recipe the exposed panel's
 *  external-access notice already uses, so both read as one kind of notice. */
export const REFUSED_CALLOUT =
  'p-3 rounded-lg border border-status-warning-200 dark:border-status-warning-800 ' +
  'bg-status-warning-50 dark:bg-status-warning-900/30 text-xs text-status-warning-800 dark:text-status-warning-300'

/**
 * A share alone. On Gemini CLI, Codex and OpenCode a person the agent is only
 * shared with is refused before the turn starts, also when they sign in from an
 * app: those runtimes cannot hold such a turn to what that person may use. The
 * owner and admins are rated as the owner and are not refused; a person seated
 * on the agent, where seats exist, works in full too, but only with a share as
 * well, so "a share alone is not enough" holds either way.
 */
const SHARE_REFUSING_RUNTIMES = Object.freeze({
  'gemini-cli': 'Gemini CLI',
  gemini: 'Gemini CLI',
  codex: 'Codex',
  opencode: 'OpenCode',
})

/**
 * @param {string|null|undefined} runtime the agent's runtime id
 * @returns {string} the runtime's name when a share alone is refused there, else ''
 */
export function shareRefusedOn(runtime) {
  if (typeof runtime !== 'string') return ''
  return SHARE_REFUSING_RUNTIMES[runtime.trim().toLowerCase()] || ''
}
