/**
 * Who can start a run (trinity-enterprise#1655): the workflow's owner, its
 * stop owner and admins always, and the agents a person names on the saved version
 * (`starters`, agent names). Pure functions, so the form, Setup, the run
 * lists and the tests read one translation. An agent is drawn by its label.
 */

export const STARTERS_TITLE = 'Who can start a run'
// ent#1549 review 8: the module's rule (service._may_start), not everyone who can open the workflow.
export const PEOPLE_LINE = "The workflow's owner, its stop owner and admins"
export const AGENTS_LINE = 'These agents too'
export const STARTER_CODES = ['starters_invalid', 'starter_agent_unreachable', 'starter_is_system_agent']

/**
 * The agents the picker offers: every catalog agent the server lets start a
 * run (never the platform's own agent, `may_start: false`), plus a saved
 * starter the person cannot pick any more (shown by the label the form read
 * gives it).
 * Sorted by label.
 */
export function starterChoices(catalog, saved = []) {
  const out = new Map()
  for (const a of catalog?.agents || []) if (a?.name && a.may_start !== false) out.set(a.name, { agent: a.name, label: a.label || a.name })
  for (const s of saved || []) if (s?.agent && !out.has(s.agent)) out.set(s.agent, { agent: s.agent, label: s.label || s.agent })
  return [...out.values()].sort((x, y) => x.label.localeCompare(y.label))
}

/**
 * The `starters` the form sends: the saved list itself when the picks are the
 * same agents, else the picks sorted; null (no `starters` key) when none.
 */
export function startersBlock(picked, base) {
  const names = [...new Set((picked || []).filter(Boolean))].sort()
  if (!names.length) return null
  const was = Array.isArray(base) ? [...base].sort() : null
  if (was && was.length === names.length && was.every((n, i) => n === names[i])) return base
  return names
}

/** "Started by <label>" for a run an agent started, else ''. */
export const startedByAgent = (r) => (r?.started_by_agent_label ? `Started by ${r.started_by_agent_label}` : '')
