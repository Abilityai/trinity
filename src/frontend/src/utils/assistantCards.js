/**
 * Confirm cards for the assistant panel.
 *
 * The assistant cannot change a setting. It PROPOSES a change; the page turns
 * the proposal into a card, and on Confirm makes the change through the same
 * route the app's own control uses, with the person's session. Then it reads
 * the result back.
 *
 * A proposal is written by a model, so nothing in it is trusted: it is
 * accepted only when its action is in this catalog, it carries exactly the
 * fields that action takes, and every agent it names is one the page itself
 * read from the instance.
 *
 * Some cards are not in the catalog because the panel handles them itself:
 * `build` (a design the person approves), `upgrade` (the subscription),
 * `choice` (a question answered with a click), `feedback` (a note to the
 * makers of Trinity, sent on the person's click) and `credential` (a masked
 * field whose value goes to this instance and never to the assistant), and
 * `local-move` (the steps that bring in agents run on the person's own machine,
 * written by the page: trinity-enterprise#1353), and `use-claude` (switch the
 * named existing agents onto this instance's Claude credential, only on the
 * person's yes: trinity-enterprise#1354).
 */

import { OFFER_LABEL as PRIVATE_LABEL, ASKED_NOTE as PRIVATE_NOTE } from './privateAccess'

const enc = encodeURIComponent
const agentPath = (name) => `/api/agents/${enc(name)}`

const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/

export const CARD_ACTIONS = Object.freeze({
  'schedule-on': {
    fields: ['agent', 'schedule_id'],
    label: (c, f) => `Turn on the schedule "${scheduleName(c, f)}" for ${agentWords(c.agent, f)}`,
    call: (c) => ['post', `${agentPath(c.agent)}/schedules/${enc(c.schedule_id)}/enable`],
    held: async (http, c) => (await schedule(http, c))?.enabled === true,
  },
  'schedule-off': {
    fields: ['agent', 'schedule_id'],
    label: (c, f) => `Turn off the schedule "${scheduleName(c, f)}" for ${agentWords(c.agent, f)}`,
    call: (c) => ['post', `${agentPath(c.agent)}/schedules/${enc(c.schedule_id)}/disable`],
    held: async (http, c) => (await schedule(http, c))?.enabled === false,
  },
  // trinity-enterprise#1391: each run of this schedule is mailed to the person.
  // No address in the card or the request: the instance uses the caller's own.
  'email-results': {
    fields: ['agent', 'schedule_id'],
    label: (c, f) => `Email each result of "${scheduleName(c, f)}" to you`,
    note: 'Will be sent to your own email address. Its latest result goes now, or a confirmation if it has not finished a run yet. To stop, choose "Stop emailing" on the schedule in the Schedules tab.',
    call: (c) => ['post', `${agentPath(c.agent)}/schedules/${enc(c.schedule_id)}/email-me`, { enabled: true }],
    held: async (http, c) => (await schedule(http, c))?.email_results_to_me === true,
  },
  'autonomy-on': {
    fields: ['agent'],
    label: (c, f) => `Switch Autonomy on for ${agentWords(c.agent, f)}`,
    call: (c) => ['put', `${agentPath(c.agent)}/autonomy`, { enabled: true }],
    held: async (http, c) => (await read(http, `${agentPath(c.agent)}/autonomy`, isAutonomy)).autonomy_enabled === true,
  },
  'autonomy-off': {
    fields: ['agent'],
    label: (c, f) => `Switch Autonomy off for ${agentWords(c.agent, f)}`,
    call: (c) => ['put', `${agentPath(c.agent)}/autonomy`, { enabled: false }],
    held: async (http, c) => (await read(http, `${agentPath(c.agent)}/autonomy`, isAutonomy)).autonomy_enabled === false,
  },
  'start-agent': {
    fields: ['agent'],
    label: (c, f) => `Start ${agentWords(c.agent, f)}`,
    call: (c) => ['post', `${agentPath(c.agent)}/start`, {}],
    held: async (http, c) => (await read(http, agentPath(c.agent), isAgent)).status === 'running',
  },
  'stop-agent': {
    fields: ['agent'],
    label: (c, f) => `Stop ${agentWords(c.agent, f)}`,
    call: (c) => ['post', `${agentPath(c.agent)}/stop`, {}],
    held: async (http, c) => {
      const { status } = await read(http, agentPath(c.agent), isAgent)
      return status !== 'running'
    },
  },
  share: {
    fields: ['agent', 'email'],
    label: (c, f) => `Share ${agentWords(c.agent, f)} with ${c.email}`,
    call: (c) => ['post', `${agentPath(c.agent)}/share`, { email: c.email }],
    held: async (http, c) => shareEmails(await read(http, `${agentPath(c.agent)}/shares`, Array.isArray)).includes(c.email.toLowerCase()),
  },
  unshare: {
    fields: ['agent', 'email'],
    label: (c, f) => `Stop sharing ${agentWords(c.agent, f)} with ${c.email}`,
    call: (c) => ['delete', `${agentPath(c.agent)}/share/${enc(c.email)}`],
    held: async (http, c) => {
      const shares = await read(http, `${agentPath(c.agent)}/shares`, Array.isArray)
      return !shareEmails(shares).includes(c.email.toLowerCase())
    },
  },
  'allow-call': {
    fields: ['from', 'to'],
    label: (c) => `Let ${c.from} call ${c.to}`,
    call: (c) => ['post', `${agentPath(c.from)}/permissions/${enc(c.to)}`],
    held: async (http, c) => permitted(await read(http, `${agentPath(c.from)}/permissions`, isPermissions)).includes(c.to),
  },
  'stop-call': {
    fields: ['from', 'to'],
    label: (c) => `Stop ${c.from} calling ${c.to}`,
    call: (c) => ['delete', `${agentPath(c.from)}/permissions/${enc(c.to)}`],
    held: async (http, c) => {
      const data = await read(http, `${agentPath(c.from)}/permissions`, isPermissions)
      return !permitted(data).includes(c.to)
    },
  },
})

const AGENT_FIELDS = ['agent', 'from', 'to']

// trinity-enterprise#1528: a read-back that cannot be read is not one that says the change did not
// take. A request that fails, or an answer that is not the shape its route answers with (nothing, or
// something else), throws `Unreadable`; a readable answer is returned as it is, so a readable list
// without the schedule still means "not held".
export class Unreadable extends Error {}
const isAutonomy = (data) => typeof data?.autonomy_enabled === 'boolean'
const isAgent = (data) => typeof data?.status === 'string'
const isPermissions = (data) => Array.isArray(data?.permitted_agents)

async function read(http, url, valid) {
  let data
  try {
    ({ data } = await http.get(url))
  } catch (error) {
    throw new Unreadable(`Couldn't read ${url}`, { cause: error })
  }
  if (!valid(data)) throw new Unreadable(`Couldn't read ${url}`)
  return data
}

async function schedule(http, c) {
  const list = await read(http, `${agentPath(c.agent)}/schedules`, Array.isArray)
  return list.find((s) => s?.id === c.schedule_id) || null
}

const shareEmails = (data) =>
  Array.isArray(data) ? data.map((s) => String(s?.shared_with_email || '').toLowerCase()).filter(Boolean) : []

const permitted = (data) =>
  Array.isArray(data?.permitted_agents) ? data.permitted_agents.map((a) => a?.name).filter(Boolean) : []

/**
 * ent#1647: an agent as the person reads it, the label the screens show
 * (`display_label`), falling back to its name. Only for words on the page: what
 * is sent or called keeps the name.
 */
export function agentWords(name, fleet) {
  if (typeof name !== 'string') return ''
  return (fleet || []).find((a) => a?.name === name)?.label || name
}

/**
 * ent#1647: the short names of the agents a card acts on, whatever its kind:
 * what the assistant is told after the card is pressed names them.
 */
export function cardAgents(card) {
  const names = [card?.agent, card?.args?.agent_name, ...(card?.action === 'tool' && /^(start|stop|delete)_agent$/.test(card.tool) ? [card.args?.name] : []),
    ...(Array.isArray(card?.agents) ? card.agents : [])]
  return [...new Set(names.filter((n) => typeof n === 'string' && n))]
}

/** The same, bounded like the other words a tool card takes from its arguments. */
const who = (name, fleet) => (typeof name === 'string' ? agentWords(name, fleet).slice(0, 80) : '')

function scheduleName(card, fleet) {
  const agent = (fleet || []).find((a) => a.name === card.agent)
  return agent?.schedules?.find((s) => s.id === card.schedule_id)?.name || card.schedule_id
}

/**
 * Whether one proposal may become a card. `fleet` is the page's own reading of
 * the instance: [{ name, schedules: [{ id, name }] }].
 */
export function validCard(raw, fleet) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const spec = Object.hasOwn(CARD_ACTIONS, raw.action) ? CARD_ACTIONS[raw.action] : null
  if (!spec) return null

  const keys = Object.keys(raw).filter((k) => k !== 'action').sort()
  if (keys.join() !== [...spec.fields].sort().join()) return null
  if (!spec.fields.every((f) => typeof raw[f] === 'string' && raw[f].trim() && raw[f].length <= 200)) return null

  const names = new Set((fleet || []).map((a) => a.name))
  for (const field of AGENT_FIELDS) {
    if (spec.fields.includes(field) && !names.has(raw[field])) return null
  }
  if (spec.fields.includes('from') && raw.from === raw.to) return null
  if (spec.fields.includes('email') && !EMAIL.test(raw.email)) return null
  if (spec.fields.includes('schedule_id')) {
    const agent = (fleet || []).find((a) => a.name === raw.agent)
    if (!agent?.schedules?.some((s) => s.id === raw.schedule_id)) return null
  }

  const card = { action: raw.action }
  for (const f of spec.fields) card[f] = raw[f]
  return card
}

export const MAX_CARDS_PER_REPLY = 3
const DESIGN_ID = /^[0-9a-f-]{36}$/

/** A design to build: an id and what the person is shown of it. */
export function validBuild(raw) {
  if (!raw || raw.action !== 'build' || typeof raw.design_id !== 'string' || !DESIGN_ID.test(raw.design_id)) return null
  const d = raw.design
  if (!d || typeof d !== 'object' || !Array.isArray(d.agents) || d.agents.length === 0) return null
  const text = (v, max) => String(v ?? '').slice(0, max)
  const list = (v, max) => (Array.isArray(v) ? v.slice(0, 12).map((x) => text(x, max)) : [])
  return {
    action: 'build',
    design_id: raw.design_id,
    design: {
      title: text(d.title, 120) || 'New agents',
      summary: text(d.summary, 1200),
      to_do_after: list(d.to_do_after, 300),
      agents: d.agents.slice(0, 20).map((a) => ({
        name: text(a?.name, 60),
        // ent#1644: the role title the person reads as the agent's name; the slug stays under it.
        title: typeof a?.title === 'string' ? a.title.trim().slice(0, 80) : '',
        job: text(a?.job, 400),
        credentials: list(a?.credentials, 80),
        schedule: a?.schedule ? { name: text(a.schedule.name, 120), cron: text(a.schedule.cron, 60) } : null,
        calls: list(a?.calls, 60),
      })),
    },
  }
}

/** A build in the making: an id to ask about, and what it is called. */
export function validJob(raw) {
  if (!raw || raw.action !== 'job' || typeof raw.job_id !== 'string' || !DESIGN_ID.test(raw.job_id)) return null
  return { action: 'job', job_id: raw.job_id, title: String(raw.title ?? '').slice(0, 120) || 'New agents' }
}

const RUN_ID = /^[A-Za-z0-9_-]{6,80}$/

/** A run on one of this instance's agents that the page follows until it ends. */
export function validRun(raw, fleet) {
  if (!raw || raw.action !== 'run' || typeof raw.execution_id !== 'string' || !RUN_ID.test(raw.execution_id)) return null
  if (!(fleet || []).some((a) => a.name === raw.agent)) return null
  const run = { action: 'run', agent: raw.agent, execution_id: raw.execution_id, title: String(raw.title ?? '').slice(0, 120) || 'A run' }
  // ent#1448: the run of a file write the gateway marked; its result is never the person's first result.
  if (fillsPath(raw.fills)) run.fills = raw.fills
  return run
}

// ent#1448: the knowledge file a card writes, as the gateway marks it (a relative path, nothing else).
const FILL_PATH = /^[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}$/
const fillsPath = (value) => typeof value === 'string' && FILL_PATH.test(value) && !value.split('/').includes('..')

/** A question the person answers with a click: its words and two to five answers. */
export function validChoice(raw) {
  if (!raw || raw.action !== 'choice' || typeof raw.question !== 'string' || !raw.question.trim()) return null
  const options = (Array.isArray(raw.options) ? raw.options : [])
    .filter((o) => typeof o === 'string' && o.trim()).map((o) => o.trim().slice(0, 80)).slice(0, 5)
  if (options.length < 2) return null
  return { action: 'choice', question: raw.question.trim().slice(0, 200), options }
}

const FEEDBACK_KINDS = Object.freeze({ bug: 'Bug report', idea: 'Idea', feedback: 'Feedback' })

/** A note to the makers of Trinity. The person sees all of it before it goes. */
export function validFeedback(raw) {
  if (!raw || raw.action !== 'feedback' || !Object.hasOwn(FEEDBACK_KINDS, raw.kind)) return null
  if (typeof raw.summary !== 'string' || !raw.summary.trim()) return null
  return {
    action: 'feedback', kind: raw.kind, summary: raw.summary.trim().slice(0, 200),
    details: String(raw.details ?? '').trim().slice(0, 4000),
  }
}

export const feedbackKind = (card) => FEEDBACK_KINDS[card.kind] || 'Feedback'

// Credentials the instance itself holds; the instance and Trinity's side hold the same list.
export const INSTANCE_CREDENTIALS = Object.freeze(['ANTHROPIC_API_KEY', 'CLAUDE_SUBSCRIPTION'])
const CREDENTIAL_NAME = /^[A-Z][A-Z0-9_]{1,63}$/

/**
 * A masked field for one credential, by name, for one of this instance's
 * agents (or for the instance). The card carries no value and never will: the
 * person types it into the field and it goes to this instance only.
 */
export function validCredential(raw, fleet) {
  if (!raw || raw.action !== 'credential' || typeof raw.name !== 'string' || !CREDENTIAL_NAME.test(raw.name)) return null
  if (Object.keys(raw).some((k) => !['action', 'name', 'why', 'agent'].includes(k))) return null
  if (raw.agent !== undefined) {
    if (!(fleet || []).some((a) => a.name === raw.agent)) return null
  } else if (!INSTANCE_CREDENTIALS.includes(raw.name)) {
    return null
  }
  // ent#1354: the card keeps the name the assistant asked under. This instance
  // takes both Claude names as one card (a subscription token from
  // `claude setup-token` or an API key, tested before it is saved), and the
  // "Provided:" line must name what the assistant asked for, or it asks again.
  const card = { action: 'credential', name: raw.name, why: String(raw.why ?? '').trim().slice(0, 300) }
  if (raw.agent !== undefined) card.agent = raw.agent
  return card
}

/** This instance's own Claude credential (either name the assistant asks under). */
export const claudeCard = (card) => card?.action === 'credential' && !card.agent && INSTANCE_CREDENTIALS.includes(card.name)

/** Where a credential is stored, in words: `the agent scout` or `this instance`. */
export const credentialWhere = (card) => (card.agent ? `the agent ${card.agent}` : 'this instance')

/** The only thing the assistant is told about a credential field: provided or not. */
export function credentialLine(card, provided, { working = null, kind = null, notUsing, moving, connected, hidden = 0 } = {}) {
  const line = `${provided ? 'Provided' : 'Not provided'}: ${card.name} for ${credentialWhere(card)}.`
  // ent#1355: the instance checked its own Claude key after the save; a rejection is said, the value never.
  if (provided && working === false) return `${line} Anthropic did not accept it, so agents cannot run on it yet.`
  if (!provided || !Object.hasOwn(CLAUDE_KINDS, kind || '')) return line
  // ent#1354: what the save reported, and nothing it did not: how many agents it
  // connected, which are already moving onto it, which are not on it.
  const facts = saveFacts({ connected, moving })
  let said = `${line} Saved as ${kind}.`
  if (facts.connected) said += ` It connected ${agentsWord(facts.connected)} that had no Claude credential.`
  if (facts.moving.length) said += ` Already moving onto it (do not ask about these): ${facts.moving.join(', ')}.`
  if (notUsing === null) {
    return `${said} Whether ${facts.switchedNone ? '' : 'other '}existing agents use it could not be checked.`
  }
  // ent#1390: `hidden` agents were left out of `notUsing`, so a claim about
  // every agent holds only for the ones the person can see.
  const seen = hidden > 0
  const words = notUsingWords(notUsing)
  if (words) {
    const who = seen ? 'Existing agents the person can see that are not on it' : 'Existing agents not on it'
    return `${said} ${who}${facts.switchedNone ? ' (nothing was switched)' : ''}: ${words}.`
  }
  if (facts.moving.length || facts.connected) return said
  return `${said} Every existing agent${seen ? ' the person can see' : ''} is on it.`
}

const agentsWord = (n) => (n === 1 ? '1 agent' : `${n} agents`)

/** What a save reported about agents it moved: a count it connected, and names already moving onto it. */
export function saveFacts({ connected, moving } = {}) {
  const n = Number.isInteger(connected) && connected > 0 ? connected : 0
  const names = Array.isArray(moving) ? moving.filter((m) => typeof m === 'string') : []
  return { connected: n, moving: names, switchedNone: n === 0 && names.length === 0 }
}

/**
 * The line the Claude field shows after a save (ent#1354): exactly what the
 * save reported. "Nothing was switched" only when it connected no agent and
 * none is moving onto it. `fallback` is the plain saved text.
 */
export function savedReportText({ connected, notUsing, moving } = {}, fallback) {
  const facts = saveFacts({ connected, moving })
  const rows = Array.isArray(notUsing) ? notUsing : []
  if (rows.length === 0 && facts.moving.length === 0) return fallback(connected)
  const parts = [facts.connected
    ? `Connected ${agentsWord(facts.connected)} that had no Claude credential; running ones restart in the background.`
    : 'Saved.']
  if (facts.moving.length) {
    const them = facts.moving.length === 1 ? 'it restarts' : 'they restart'
    parts.push(`Moving onto it as ${them}: ${facts.moving.join(', ')}.`)
  }
  if (rows.length) {
    const them = rows.length === 1 ? 'it' : 'them'
    parts.push(`Not on it yet: ${rows.map((r) => r.name).join(', ')}.`)
    parts.push(facts.switchedNone
      ? `Nothing was switched; the assistant asks you before it moves ${them}.`
      : `The assistant asks you before it moves ${them}.`)
  }
  return parts.join(' ')
}

// ---------------------------------------------------------------------------
// trinity-enterprise#1354 (ruled 2026-11-24, evening): existing agents and the
// Claude credential. Saving a credential through the card switches no agent.
// The instance reports which existing agents are not on it and whether each
// can run as it is; the assistant shows one `use-claude` card naming them, and
// only the person's yes switches exactly those agents.
// ---------------------------------------------------------------------------

export const CLAUDE_KINDS = Object.freeze({ subscription: 'this subscription', api_key: 'this API key' })
export const USE_CLAUDE_MAX_AGENTS = 20

/**
 * trinity-enterprise#1408: a switch in the first session carries the company
 * brain (`brain`, or null) along with the agents the assistant named, once.
 * trinity-enterprise#1416: `brain` may be a list — the core agents the install
 * came with (the Chief of Staff and the Company Brain) — each added once.
 */
export function withBrain(agents, brain) {
  const add = (Array.isArray(brain) ? brain : [brain]).filter((n) => n && !agents.includes(n))
  return add.length ? [...agents, ...add] : agents
}

/** One `use-claude` proposal: a kind and the agents, each one the page itself read. */
export function validUseClaude(raw, fleet) {
  if (!raw || raw.action !== 'use-claude' || !Object.hasOwn(CLAUDE_KINDS, raw.kind)) return null
  if (Object.keys(raw).some((k) => !['action', 'kind', 'agents'].includes(k))) return null
  if (!Array.isArray(raw.agents) || raw.agents.length === 0 || raw.agents.length > USE_CLAUDE_MAX_AGENTS) return null
  const names = new Set((fleet || []).map((a) => a.name))
  if (!raw.agents.every((a) => typeof a === 'string' && names.has(a))) return null
  return { action: 'use-claude', kind: raw.kind, agents: [...new Set(raw.agents)] }
}

/**
 * trinity-enterprise#1399: the kind a `use-claude` card switches agents onto is
 * the instance's, never the assistant's guess. The assistant reads the name the
 * card was asked under (ANTHROPIC_API_KEY), and on the walk of 2026-11-25 it
 * offered "this API key" after a subscription was saved; the confirm was refused.
 * `saved`: the kind this conversation's Claude card saved last; it decides the
 * kind only. `held`: what the instance holds now ("subscription", "api_key",
 * "subscription_and_api_key", null), or undefined when it could not be read.
 * `off`: per kind, the agents not on it (`not_using` ∪ `moving`, which is what
 * the switch accepts), read from the instance when the card is built — the
 * save's own lists only when that read failed — or undefined when no list could
 * be read. Answers the card with the kind and only the agents its confirm would
 * be accepted for, or null when none is left: the instance holds no kind (or no
 * longer holds the saved one), or every agent on the card is already on it.
 */
export function claudeSwitchFor(card, { saved, held, off } = {}) {
  const listed = (kind) => (off && Array.isArray(off[kind]) ? card.agents.filter((n) => off[kind].includes(n)) : card.agents)
  let kind
  if (Object.hasOwn(CLAUDE_KINDS, saved || '')) {
    // A saved kind the instance no longer holds: its confirm could only be refused.
    if (held !== undefined && held !== saved && held !== 'subscription_and_api_key') return null
    kind = saved
  } else if (held === null) return null
  else if (Object.hasOwn(CLAUDE_KINDS, held || '')) kind = held
  else if (!off) kind = card.kind      // unreadable: the instance could not say
  else {
    // Holding both: the kind most of the card's agents are off, the one named on a tie.
    const other = card.kind === 'subscription' ? 'api_key' : 'subscription'
    kind = listed(other).length > listed(card.kind).length ? other : card.kind
  }
  const agents = listed(kind)
  return agents.length ? { ...card, kind, agents } : null
}

/** What the instance said about its existing agents, in the words the assistant is given: names, never a value. */
export function notUsingWords(rows) {
  if (!Array.isArray(rows) || rows.length === 0) return ''
  const access = { true: 'runs as it is', false: 'cannot run as it is' }
  return rows.slice(0, USE_CLAUDE_MAX_AGENTS)
    .map((r) => `${r.name} (${access[String(r.model_access)] || 'cannot tell whether it runs'})`).join(', ')
}

/**
 * The person's yes on a `use-claude` card: the instance switches exactly those
 * agents, as the person, and answers which now use it. The line the assistant
 * is told names them.
 */
// ent#1419: the switch restarts each agent in turn (about a minute each), so
// its answer is waited for this long, not the client's 30-second default.
export const USE_CLAUDE_TIMEOUT_MS = 300000

/** ent#1419: what the card says while the agents move onto the credential. */
export function switchingWords(card) {
  const n = card.agents.length
  const what = card.kind === 'api_key' ? 'API key' : 'subscription'
  return `Switching ${n === 1 ? card.agents[0] : `${n} agents`} onto your ${what}. A running one restarts`
}

/**
 * trinity-enterprise#1449: where a switch of many agents stands while it runs,
 * read back from the instance. Each agent restarts in turn, so nine take
 * minutes; the card counts them as they land instead of waiting for the end.
 */
export function switchProgress(card, seen) {
  const what = card.kind === 'api_key' ? 'API key' : 'subscription'
  const restarting = seen.moving.length ? `. Restarting ${seen.moving.join(', ')}` : ''
  return `${seen.onIt.length} of ${card.agents.length} on your ${what}${restarting}`
}

/** What the switch's answer says, as the card's outcome. */
function switched(now, missed, label) {
  const onIt = now.length ? `Now on it: ${now.join(', ')}.` : 'None of them is on it yet.'
  if (!missed.length) return { kind: 'done', reason: onIt, line: `${outcomeLine('done', label)} ${onIt}` }
  const reason = `${onIt} Not switched: ${missed.map((m) => `${m.name} (${m.reason})`).join('; ')}`
  return { kind: now.length ? 'unsure' : 'refused', reason, line: outcomeLine(now.length ? 'unsure' : 'refused', label, reason) }
}

export async function useClaude(http, card, label) {
  try {
    const { data } = await http.post('/api/enterprise/assistant/credential/use', { kind: card.kind, agents: card.agents },
      { timeout: USE_CLAUDE_TIMEOUT_MS })
    const now = Array.isArray(data?.now_using) ? data.now_using : []
    const missed = Array.isArray(data?.not_switched) ? data.not_switched : []
    return switched(now, missed, label)
  } catch (error) {
    const f = failure(error)
    // ent#1419: no answer, or a 5xx, says nothing about what was made. The
    // caller reads it back from the instance before saying anything.
    return { kind: f.refused ? 'refused' : 'unsure', reason: f.reason, line: outcomeLine(f.refused ? 'refused' : 'unsure', label, f.reason), lost: !f.refused }
  }
}

/**
 * ent#1419: where the card's agents stand on its credential, read from the
 * instance (the check the card was offered from): `{ onIt, moving, off }` by
 * name, or null when it cannot be read.
 */
export async function claudeReadBack(http, card) {
  try {
    const { data } = await http.get('/api/enterprise/assistant/credential/agents', { params: { kind: card.kind } })
    if (!Array.isArray(data?.not_using) || !Array.isArray(data?.moving)) return null
    const off = data.not_using.map((r) => r?.name)
    return {
      onIt: card.agents.filter((n) => !off.includes(n) && !data.moving.includes(n)),
      moving: card.agents.filter((n) => data.moving.includes(n)),
      off: card.agents.filter((n) => off.includes(n)),
    }
  } catch {
    return null
  }
}

/** ent#1419: the outcome a read-back settles on, in the switch's own words. */
export function readBackOutcome(seen, label) {
  if (!seen) return { kind: 'unsure', reason: "I couldn't read where they stand. Ask me to check them.", line: outcomeLine('unsure', label, 'The instance could not be read back after the switch.') }
  const missed = [...seen.moving, ...seen.off].map((name) => ({ name, reason: seen.moving.includes(name) ? 'still restarting' : 'not on it yet' }))
  const o = switched(seen.onIt, missed, label)
  // Read back, nothing on it yet is not a refusal: the switch may still be going.
  return o.kind === 'refused' ? { ...o, kind: 'unsure', line: outcomeLine('unsure', label, o.reason) } : o
}

/**
 * ent#1419: the read-back has stood still (nothing restarting, the same agents
 * off it) for a while, so the switch is over. None moved onto it: the plain
 * failure, with what the request itself said when there is one. Some did:
 * the read-back's own partial outcome.
 */
export function stalledOutcome(seen, label, failed = '') {
  if (seen.onIt.length) return readBackOutcome(seen, label)
  const reason = `${failed ? `${failed.replace(/, so it may not have been made\.$/, '.')} ` : ''}None of them was switched.`
  return { kind: 'refused', reason, line: outcomeLine('refused', label, reason) }
}

const TOOL_NAME = /^[a-z0-9_]{2,80}$/

/**
 * A change that cannot be undone, by tool name and arguments. The page shows
 * exactly these, in its own words: nothing the model wrote is displayed as the
 * description of what will run. The instance decides whether the tool is one
 * that takes a confirmation at all.
 */
export function validTool(raw) {
  if (!raw || raw.action !== 'tool' || typeof raw.tool !== 'string' || !TOOL_NAME.test(raw.tool)) return null
  const args = raw.args
  if (!args || typeof args !== 'object' || Array.isArray(args)) return null
  let size = 0
  try {
    size = JSON.stringify(args).length
  } catch {
    return null
  }
  if (size > 4000 || Object.keys(raw).some((k) => !['action', 'tool', 'args', 'fills'].includes(k))) return null
  const card = { action: 'tool', tool: raw.tool, args: JSON.parse(JSON.stringify(args)) }
  // ent#1448: a chat_with_agent the gateway marks as writing one knowledge file. The mark stays on
  // the page: only `tool` and `args` are sent to the instance.
  if (raw.fills !== undefined) {
    if (raw.tool !== 'chat_with_agent' || !fillsPath(raw.fills)) return null
    card.fills = raw.fills
  }
  return card
}

// ent#1756: the workflows card. Its own limit, not the tool card's 4000: the whole
// card at most 140,000 characters, each change at most 64 KB (the instance's own
// measure, UTF-8). Anything it cannot show is the line below, never silence.
export const WORKFLOWS_CARD_MAX = 140000
export const WORKFLOW_CHANGE_MAX = 64 * 1024
export const MAX_WORKFLOW_CHANGES = 5
export const WORKFLOW_KINDS = Object.freeze(['create', 'update', 'pause', 'resume', 'archive', 'restore'])
export const UNSHOWN_LINE = 'The assistant proposed a change too large or malformed to show here, so nothing was done. Ask it to split the change.'
const UNSHOWN = Object.freeze({ action: 'unshown', what: 'workflows' })
const SET_KEYS = ['name', 'schedule', 'starters', 'stations_replace', 'stations_add', 'stations_remove']
const plainObject = (v) => Boolean(v) && typeof v === 'object' && !Array.isArray(v)
const utf8Size = (v) => new TextEncoder().encode(JSON.stringify(v)).length

function validWorkflowChange(c) {
  if (!plainObject(c) || !WORKFLOW_KINDS.includes(c.kind)) return null
  const allowed = { create: ['kind', 'definition'], update: ['kind', 'workflow', 'name', 'read_version', 'set'] }[c.kind] || ['kind', 'workflow', 'name']
  if (Object.keys(c).some((k) => !allowed.includes(k))) return null
  if (c.kind === 'create') {
    const d = c.definition
    if (!plainObject(d) || !Array.isArray(d.stations) || d.stations.length === 0) return null
  } else {
    if (typeof c.workflow !== 'string' || !c.workflow || c.workflow.length > 80) return null
    if (c.name !== undefined && typeof c.name !== 'string') return null
  }
  if (c.kind === 'update') {
    if (!Number.isInteger(c.read_version) || c.read_version < 1) return null
    const s = c.set
    if (!plainObject(s) || Object.keys(s).length === 0 || Object.keys(s).some((k) => !SET_KEYS.includes(k))) return null
    if (s.name !== undefined && (typeof s.name !== 'string' || !s.name.trim())) return null
    if (s.schedule !== undefined && s.schedule !== null && !plainObject(s.schedule)) return null
    if (s.starters !== undefined && !Array.isArray(s.starters)) return null
    for (const k of ['stations_replace', 'stations_add', 'stations_remove']) if (s[k] !== undefined && !Array.isArray(s[k])) return null
    if ((s.stations_replace || []).some((r) => !plainObject(r) || typeof r.key !== 'string' || !plainObject(r.station))) return null
    if ((s.stations_add || []).some((r) => !plainObject(r) || (r.after_key !== null && typeof r.after_key !== 'string') || !plainObject(r.station))) return null
    if ((s.stations_remove || []).some((k) => typeof k !== 'string')) return null
  }
  let size
  try {
    size = utf8Size(c)
  } catch {
    return null
  }
  return size <= WORKFLOW_CHANGE_MAX ? JSON.parse(JSON.stringify(c)) : null
}

/** One to five workflow changes, each checked; a card that fails is `unshown`, never dropped. */
export function validWorkflows(raw) {
  if (!plainObject(raw) || raw.action !== 'workflows' || Object.keys(raw).some((k) => !['action', 'changes'].includes(k))) return { ...UNSHOWN }
  const list = raw.changes
  if (!Array.isArray(list) || list.length < 1 || list.length > MAX_WORKFLOW_CHANGES) return { ...UNSHOWN }
  let size
  try {
    size = JSON.stringify(list).length
  } catch {
    return { ...UNSHOWN }
  }
  if (size > WORKFLOWS_CARD_MAX) return { ...UNSHOWN }
  const changes = list.map(validWorkflowChange)
  return changes.every(Boolean) ? { action: 'workflows', changes } : { ...UNSHOWN }
}

// A change the instance asks the person to confirm is not always one that
// cannot be taken back: only reading runs without a click. These are the ones
// that cannot (the instance holds the same list).
const IRREVERSIBLE = /^(delete_|remove_|teardown_|revoke_|clear_|reset_|withdraw_|close_)|^(rename_agent|deploy_system|apply_system|restart_system|unassign_skill_set)$/
export const irreversibleTool = (card) => card?.action === 'tool' && IRREVERSIBLE.test(card.tool || '')

// The web-address rule lives in `utils/webLink.js`; re-exported for this module's importers.
export { webLink } from './webLink'

/** `delete_agent` as words, and each argument as the person would read it. */
export function toolWords(card) {
  const words = card.tool.replace(/_/g, ' ')
  const details = Object.entries(card.args).map(([key, value]) => ({
    key: key.replace(/_/g, ' '),
    value: typeof value === 'string' ? value : JSON.stringify(value),
  }))
  return { title: words.charAt(0).toUpperCase() + words.slice(1), details }
}

/**
 * The cards of one reply. `raw` is what the gateway sent; every entry is
 * checked here. A tool or workflows card that does not pass becomes one visible
 * line (`unshown`, ent#1756); anything else that does not pass is dropped.
 */
export function acceptCards(raw, fleet) {
  const cards = []
  for (const item of Array.isArray(raw) ? raw : []) {
    let card = null
    if (item?.action === 'build') card = validBuild(item)
    else if (item?.action === 'tool') card = validTool(item) || { action: 'unshown', what: 'tool' }
    // ent#1756: one card for one to five workflow changes; one that cannot be shown is a visible line.
    else if (item?.action === 'workflows') card = validWorkflows(item)
    else if (item?.action === 'job') card = validJob(item)
    else if (item?.action === 'run') card = validRun(item, fleet)
    else if (item?.action === 'choice') card = validChoice(item)
    else if (item?.action === 'feedback') card = validFeedback(item)
    else if (item?.action === 'credential') card = validCredential(item, fleet)
    else if (item?.action === 'use-claude') card = validUseClaude(item, fleet)
    else if (item?.action === 'upgrade' && Object.keys(item).length === 1) card = { action: 'upgrade' }
    else if (item?.action === 'local-move' && Object.keys(item).length === 1) card = { action: 'local-move' }
    // ent#1505: the gateway sends it when the person asks to connect their own agent; the page fills it.
    else if (item?.action === 'private-access' && Object.keys(item).length === 1) card = { action: 'private-access' }
    else card = validCard(item, fleet)
    const duplicate = card && cards.some((c) => JSON.stringify(c) === JSON.stringify(card))
    if (card && !duplicate && cards.length < MAX_CARDS_PER_REPLY) cards.push(card)
  }
  return cards
}

/**
 * ent#1355: in the first session the gateway sends an agent's first run as one
 * `chat_with_agent` tool card. The page words it as that, in its own words.
 */
export function firstRunCard(card, firstSession) {
  return Boolean(firstSession) && card?.action === 'tool' && card.tool === 'chat_with_agent' && !card.fills
    && typeof card.args?.agent_name === 'string' && card.args.agent_name !== ''
}

// ---------------------------------------------------------------------------
// trinity-enterprise#1390: a tool card says in one plain sentence what will
// happen, and its button names the action. The tool's parameters are kept
// behind the card's Details toggle, never in its body.
// ---------------------------------------------------------------------------

const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
const pad = (v) => String(v).padStart(2, '0')
const and = (words) => (words.length < 2 ? words.join('') : `${words.slice(0, -1).join(', ')} and ${words.at(-1)}`)

/**
 * When a 5-field cron expression runs, in words: `every Monday at 09:00 (Europe/London)`.
 * Words only when they are exactly true; anything else is the expression itself.
 * `timezone` undefined is the create default (UTC); `null` means the zone is not
 * known, so none is named.
 */
export function cronWords(expr, timezone) {
  const raw = String(expr ?? '').trim()
  const tz = typeof timezone === 'string' && timezone.trim() ? timezone.trim() : (timezone === null ? '' : 'UTC')
  const zone = tz ? ` (${tz})` : ''
  const fallback = `on the schedule ${raw}${zone}`
  const f = raw.split(/\s+/)
  if (f.length !== 5) return fallback
  const [m, h, dom, mon, dow] = f
  const num = (v, max) => /^\d{1,2}$/.test(v) && Number(v) <= max
  // `*/N` is an even gap only when N divides the range: `*/45` runs at :00 and :45.
  const every = (v, range) => {
    const n = Number(v.match(/^\*\/(\d{1,2})$/)?.[1])
    return n > 0 && range % n === 0 ? n : 0
  }
  if (dom === '*' && mon === '*' && dow === '*') {
    if (h === '*' && (m === '*' || every(m, 60) === 1)) return 'every minute'
    if (h === '*' && every(m, 60)) return `every ${every(m, 60)} minutes`
    if (h === '*' && m === '0') return 'every hour'
    if (h === '*' && num(m, 59)) return `every hour at ${Number(m)} ${Number(m) === 1 ? 'minute' : 'minutes'} past`
    if (m === '0' && every(h, 24) === 1) return 'every hour'
    if (m === '0' && every(h, 24)) return `every ${every(h, 24)} hours`
  }
  if (!num(m, 59) || !num(h, 23) || mon !== '*') return fallback
  const at = `at ${pad(h)}:${pad(m)}${zone}`
  if (dom === '*' && dow === '*') return `every day ${at}`
  if (dom === '*' && dow === '1-5') return `every weekday ${at}`
  if (dom === '*' && /^[0-7](,[0-7])*$/.test(dow)) return `every ${and([...new Set(dow.split(',').map((d) => DAYS[Number(d)]))])} ${at}`
  // Only a day every month has: day 29-31 is skipped in shorter months.
  if (num(dom, 28) && Number(dom) > 0 && dow === '*') return `on day ${Number(dom)} of every month ${at}`
  return fallback
}

const str = (v, max = 80) => (typeof v === 'string' ? v.slice(0, max) : '')
function storedSchedule(args, fleet) {
  const agent = (fleet || []).find((a) => a.name === args.agent_name)
  return agent?.schedules?.find((s) => s.id === args.schedule_id) || null
}
function scheduleTitle(args, fleet) {
  const name = storedSchedule(args, fleet)?.name
  return name ? `“${str(name, 120)}”` : ''
}
// An update sends `timezone` only when it changes it; otherwise the schedule keeps
// its stored zone, which is named when the page read it and left out when not.
function updateZone(args, fleet) {
  if (typeof args.timezone === 'string' && args.timezone.trim()) return args.timezone
  const stored = storedSchedule(args, fleet)?.timezone
  return typeof stored === 'string' && stored.trim() ? stored : null
}
// Where a schedule's results go, when they go beyond the run record. On an update a
// blank address clears delivery, the same as null.
function delivery(args, agent, { update = false } = {}) {
  if (typeof args.deliver_to_workspace_email === 'string' && args.deliver_to_workspace_email.trim()) {
    return ` Each run's results are delivered to ${str(args.deliver_to_workspace_email.trim(), 120)}'s Workspace chat with ${agent}.`
  }
  const cleared = args.deliver_to_workspace_email === null || (update && typeof args.deliver_to_workspace_email === 'string')
  return cleared ? ' Its results are no longer delivered to a Workspace chat.' : ''
}

const wfName = (n) => (typeof n === 'string' && n.trim() ? ` “${n.trim().slice(0, 120)}”` : '')

const WF_VERB = Object.freeze({ update: 'change', pause: 'switch off', resume: 'switch on', archive: 'archive', restore: 'restore' })
const clip = (n) => (typeof n === 'string' && n.trim() ? n.trim().slice(0, 120) : '')

/**
 * ent#1756: the workflows card's label. A create by the name it saves; every
 * other kind by the name `read[i]` read from the instance, and plain words
 * until it is read: never a name only the model supplied (Must 4).
 */
export function workflowsLabel(card, read = []) {
  const parts = (card.changes || []).map((c, i) => (c.kind === 'create'
    ? clip(c.definition?.name) || 'a new workflow'
    : `${WF_VERB[c.kind] || 'change'} ${clip(read[i]) || 'a workflow'}`))
  return `Workflows: ${parts.length ? parts.join(', ') : 'changes'}`
}

// Tools the page has its own words for. `sentence` is what happens; `button` names it.
const TOOL_COPY = Object.freeze({
  chat_with_agent: (a, { firstSession, fills, fleet }) => (fills
    // ent#1448: writing a knowledge file before the first task; never worded as that task.
    ? { title: `Write ${str(fills, 200)} on ${who(a.agent_name, fleet)}`,
        sentence: `${who(a.agent_name, fleet)} writes ${str(fills, 200)} with what you told the assistant, as you, and does nothing else.`,
        button: 'Write the file' }
    : firstSession
    ? { sentence: `Starts ${who(a.agent_name, fleet)} on its first task now, as you.`, button: 'Run its first task' }
    : { sentence: `Gives ${who(a.agent_name, fleet)} this task to run now, as you.`, button: 'Run the task' }),
  create_agent_schedule: (a, { fleet }) => ({
    sentence: `${who(a.agent_name, fleet)} will run “${str(a.name, 120)}” ${cronWords(a.cron_expression, a.timezone)}.`
      + delivery(a, who(a.agent_name, fleet))
      + (a.enabled === false ? ' It is added switched off.' : ''),
    button: a.enabled === false ? 'Add it switched off' : 'Switch it on',
  }),
  toggle_agent_schedule: (a, { fleet }) => {
    const which = scheduleTitle(a, fleet)
    const its = `${who(a.agent_name, fleet)}'s schedule${which ? ` ${which}` : ''}`
    // ent#1399: the title in plain words too, not the tool's name.
    return a.enabled === false
      ? { title: `Switch off ${its}`, sentence: `Switches off ${its}: it does not run until it is switched on again.`, button: 'Switch it off' }
      : { title: `Switch on ${its}`, sentence: `Switches on ${its}: it runs at its times from now on.`, button: 'Switch it on' }
  },
  update_agent_schedule: (a, { fleet }) => {
    const which = scheduleTitle(a, fleet)
    const zone = typeof a.timezone === 'string' && a.timezone.trim() ? str(a.timezone.trim()) : ''
    const when = typeof a.cron_expression === 'string'
      ? `: it will run ${cronWords(a.cron_expression, updateZone(a, fleet))}`
      : (zone ? `: its times are now read in ${zone}` : '')
    const state = a.enabled === true ? ', and switches it on' : a.enabled === false ? ', and switches it off' : ''
    const sentence = `Changes ${who(a.agent_name, fleet)}'s schedule${which ? ` ${which}` : ''}${when}${state}.${delivery(a, who(a.agent_name, fleet), { update: true })}`
    return { sentence, button: 'Change it' }
  },
  trigger_agent_schedule: (a, { fleet }) => {
    const which = scheduleTitle(a, fleet)
    return { sentence: `${who(a.agent_name, fleet)} runs its schedule${which ? ` ${which}` : ''} once, now, as you.`, button: 'Run it now' }
  },
  start_agent: (a, { fleet }) => ({ sentence: `Starts ${who(a.name, fleet)}.`, button: 'Start it' }),
  stop_agent: (a, { fleet }) => ({ sentence: `Stops ${who(a.name, fleet)}. It can be started again.`, button: 'Stop it' }),
  delete_agent: (a, { fleet }) => ({ sentence: `Deletes ${who(a.name, fleet)} from this instance. This cannot be undone.`, button: 'Delete it' }),
  // ent#1756: every workflow tool in the page's words. The panel proposes saves on the workflows
  // card; these are the backstop so no workflow tool ever reads as its own name. A run-time
  // tool says "a workflow": `name` is not its parameter, so it could only be the model's text;
  // the exact arguments sit behind the tool card's Details line.
  declare_workflow: (a) => ({ sentence: `Saves a new workflow${wfName(a.definition?.name || a.name)}, as you.`, button: 'Save it' }),
  save_workflow_version: (a) => ({ sentence: `Saves a new version of the workflow${wfName(a.definition?.name || a.name)}, as you.`, button: 'Save it' }),
  start_workflow_run: () => ({ sentence: 'Starts a run of a workflow now, as you.', button: 'Start a run' }),
  pause_workflow: (a) => ({ sentence: `Switches off the workflow${wfName(a.name)}: no new run starts until it is switched on again.`, button: 'Switch it off' }),
  resume_workflow: (a) => ({ sentence: `Switches on the workflow${wfName(a.name)}: runs start again.`, button: 'Switch it on' }),
  archive_workflow: (a) => ({ sentence: `Archives the workflow${wfName(a.name)}: its schedule stops and no run starts. Every run and version is kept; restored, it comes back switched off.`, button: 'Archive it' }),
  restore_workflow: (a) => ({ sentence: `Restores the workflow${wfName(a.name)}. It comes back switched off.`, button: 'Restore it' }),
  cancel_workflow_run: () => ({ sentence: 'Cancels a run of a workflow. Steps already done stay done.', button: 'Cancel the run' }),
  retry_workflow_step: () => ({ sentence: 'Runs a failed step of a workflow again. It may already have done something: run it again only if that is safe.', button: 'Run the step again' }),
  approve_workflow_step: () => ({ sentence: 'Says yes to a step of a workflow waiting for approval, as you.', button: 'Approve' }),
  reject_workflow_step: () => ({ sentence: 'Says no to a step of a workflow waiting for approval. The run ends for good.', button: 'Reject' }),
  set_workflow_limits: () => ({ sentence: 'Changes how many runs of a workflow may be open at once and start in an hour.', button: 'Change the limits' }),
  approve_workflow_station: () => ({ sentence: 'Agrees, as the agent\'s owner, that a workflow may run this step on your agent.', button: 'Agree' }),
  reject_workflow_station: () => ({ sentence: 'Refuses, as the agent\'s owner, to let a workflow run this step on your agent: that version cannot run.', button: 'Refuse' }),
  withdraw_workflow_station: () => ({ sentence: 'Withdraws your agreement for a step on your agent: that version stops at its next step; a step already running finishes.', button: 'Withdraw' }),
  record_workflow_step_output: () => ({ sentence: 'Records what a step of a workflow handed on, as you.', button: 'Record it' }),
})

/** What a tool card says will happen, and what its button says. Never the tool's parameters. */
export function toolCopy(card, { firstSession = false, fleet = [] } = {}) {
  const words = Object.hasOwn(TOOL_COPY, card.tool) ? TOOL_COPY[card.tool](card.args || {}, { firstSession: firstRunCard(card, firstSession), fills: card.fills, fleet }) : null
  if (words) return words
  const { title } = toolWords(card)
  const sentence = `Runs “${title.toLowerCase()}” on this instance, as you.${irreversibleTool(card) ? ' This cannot be undone.' : ''}`
  return { sentence, button: title }
}

/** The name of a card's button, where the card has one of its own (else the panel's word for the action). */
export function cardButton(card, fleet, { firstSession = false } = {}) {
  return card?.action === 'tool' ? toolCopy(card, { firstSession, fleet }).button : ''
}

export function cardLabel(card, fleet, { firstSession = false } = {}) {
  if (firstRunCard(card, firstSession)) return `Run its first task: ${who(card.args.agent_name, fleet)}`
  if (card.action === 'job') return `Making "${card.title}"`
  if (card.action === 'run') return `${card.title} on ${agentWords(card.agent, fleet)}`
  if (card.action === 'choice') return card.question
  if (card.action === 'feedback') return `Send ${feedbackKind(card).toLowerCase()}: ${card.summary}`
  if (card.action === 'build') return `Build "${card.design.title}"`
  if (card.action === 'upgrade') return 'Subscribe to a plan'
  if (card.action === 'unshown') return UNSHOWN_LINE
  if (card.action === 'workflows') return workflowsLabel(card)
  if (card.action === 'local-move') return 'Bring in the agents you run in Claude Code'
  if (card.action === 'private-access') return PRIVATE_LABEL
  if (claudeCard(card)) return 'Connect Claude'
  if (card.action === 'credential') return `${card.name} for ${card.agent ? agentWords(card.agent, fleet) : 'this instance'}`
  if (card.action === 'use-claude') return `Use ${CLAUDE_KINDS[card.kind]} on these agents: ${card.agents.map((n) => agentWords(n, fleet)).join(', ')}`
  if (card.action === 'tool') {
    const own = toolCopy(card, { fleet }).title
    if (own) return own
    const { title, details } = toolWords(card)
    const first = details.find((d) => ['name', 'agent name', 'agent'].includes(d.key)) || details[0]
    if (!first) return title
    const value = ['name', 'agent name', 'agent'].includes(first.key) ? agentWords(first.value, fleet) : first.value
    return `${title}: ${value.slice(0, 80)}`
  }
  return CARD_ACTIONS[card.action].label(card, fleet)
}

/** The line under a card's title. Every change to an agent runs as the person. */
export function cardNote(card, { firstSession = false, fleet = [], brain = null, chief = null } = {}) {
  if (card.action === 'job') return "Each agent is made with the standard tools and checked. This takes a few minutes. Keep talking or close this panel: I'll come back when they're ready."
  if (card.action === 'run') return "Running on the agent. Keep talking or close this panel: I'll come back with the result."
  if (card.action === 'choice') return ''
  if (card.action === 'local-move') return 'You run these on your own machine. Nothing here changes until your agents arrive.'
  if (card.action === 'private-access') return PRIVATE_NOTE
  if (card.action === 'feedback') return 'Goes to the people who make Trinity, with the page you are on and your Trinity version. Nothing else is attached.'
  if (card.action === 'build') return 'Creates these agents on this instance, as you. Nothing is switched on.'
  if (card.action === 'tool') return toolCopy(card, { firstSession, fleet }).sentence
  // ent#1756: the workflows card says its own; nothing to add under a line that could not be shown.
  if (card.action === 'workflows') return 'Nothing is saved until you press the button. Each save is a new version, as you.'
  if (card.action === 'unshown') return ''
  if (claudeCard(card)) {
    return 'The assistant cannot see what you paste. It is saved on this instance as its Claude credential, and the assistant is only told whether it was saved.'
  }
  if (card.action === 'credential') {
    return `The assistant cannot see what you type. It is stored on ${credentialWhere(card)} as ${card.name}, and the assistant is only told whether it was provided.`
  }
  if (card.action === 'use-claude') {
    // ent#1408: the company brain on the card is said for what it is.
    // ent#1416: so is the Chief of Staff, when it is on the card too.
    const hasBrain = Boolean(brain && card.agents.includes(brain))
    const hasChief = Boolean(chief && card.agents.includes(chief))
    const [chiefWords, brainWords] = [agentWords(chief, fleet), agentWords(brain, fleet)]
    const why = hasBrain && hasChief
      ? ` ${chiefWords} and ${brainWords} are the chief of staff and the company brain this instance came with, so they run on the same Claude.`
      : hasBrain
        ? ` ${brainWords} is the company brain this instance came with, so it runs on the same Claude.`
        : hasChief
          ? ` ${chiefWords} is the chief of staff this instance came with, so it runs on the same Claude.`
          : ''
    return `Switches only these agents, as you.${why} A running one restarts, which takes about a minute. Nothing else changes.`
  }
  if (card.action === 'upgrade') return "A plan with credits every month. We email a code to this instance's registered address to confirm."
  return CARD_ACTIONS[card.action]?.note || 'Runs as you, not as the assistant.'
}

// A 4xx is Trinity refusing: nothing changed. No answer, or a 5xx, may have
// been applied anyway, so the page says it isn't sure rather than that it failed.
function failure(error) {
  const status = error?.response?.status
  if (!status) return { ok: false, refused: false, reason: "Couldn't reach Trinity, so it may not have been made." }
  if (status >= 500) return { ok: false, refused: false, reason: `Trinity had a problem (${status}), so it may not have been made.` }
  const detail = error.response.data?.detail
  const words = typeof detail === 'string' ? detail : detail?.message
  return { ok: false, refused: true, reason: words || `Trinity refused it (${status}).` }
}

/**
 * Makes one confirmed change with the person's session, then reads it back.
 * Returns the outcome kind the assistant is told about.
 */
export async function runCard(http, card, fleet) {
  if (!validCard(card, fleet)) {
    return { kind: 'refused', reason: "This page can't make that change." }
  }
  const spec = CARD_ACTIONS[card.action]
  const [method, url, body] = spec.call(card)
  try {
    await http[method](url, body)
  } catch (error) {
    const f = failure(error)
    return { kind: f.refused ? 'refused' : 'unsure', reason: f.reason }
  }
  let held = false
  try {
    held = await spec.held(http, card)
  } catch { /* unreadable: not confirmed (trinity-enterprise#1528) */ }
  return held
    ? { kind: 'done' }
    : { kind: 'unsure', reason: "The page couldn't confirm it took." }
}

/** The line the page sends the assistant after a card is answered. */
export function outcomeLine(kind, label, reason) {
  if (kind === 'done') return `Done: ${label}.`
  if (kind === 'declined') return `Not now: ${label}.`
  if (kind === 'refused') return `That didn't work: ${label}. ${reason || ''}`.trim()
  return `Not sure it worked: ${label}. ${reason || ''}`.trim()
}

/**
 * trinity-enterprise#1449: a build whose answer the page lost (it reloaded
 * while the agents were being made), read back from the agents this instance
 * has now. Some or all of the design's agents are there: it was built, and
 * the card says which are and which are not. Never a second Build.
 */
export function builtBeforeReload(card, made) {
  const label = cardLabel(card)
  const missing = card.design.agents.map((a) => a.name).filter((n) => !made.includes(n))
  const on = `It was built before the page reloaded. On this instance: ${made.join(', ')}.`
  if (!missing.length) return { kind: 'done', reason: on, line: `${outcomeLine('done', label)} ${on}`, created: made.length }
  const reason = `${on} Not on this instance: ${missing.join(', ')}.`
  return { kind: 'unsure', reason, line: outcomeLine('unsure', label, reason), created: made.length }
}

/**
 * trinity-enterprise#1528: a Build pressed again (offered again when its time ran out with none of
 * it on the instance, or pressed in another tab too), read from the agents this instance has now,
 * never from the builder's "already exists" rows. `already`: every agent was there before any build
 * request was sent, so none was. `report`: the answer of the build request that ran; the problems it
 * reports for an agent it created this time are kept.
 */
export function builtAgain(card, made, { already = false, report = null } = {}) {
  const label = cardLabel(card)
  const missing = card.design.agents.map((a) => a.name).filter((n) => !made.includes(n))
  const rows = Array.isArray(report?.agents) ? report.agents : []
  const troubled = rows.filter((r) => r?.created && r.problem).map((r) => `${r.name}: ${r.problem}`)
  const team = typeof report?.team?.line === 'string' ? ` ${report.team.line.slice(0, 900)}` : ''
  const reason = [
    already ? `It was already built. On this instance: ${made.join(', ')}.` : `On this instance now: ${made.join(', ')}.`,
    missing.length ? `Not on this instance: ${missing.join(', ')}.` : '',
    troubled.length ? `Not finished: ${troubled.join('; ')}.` : '',
  ].filter(Boolean).join(' ')
  if (!missing.length && !troubled.length) return { kind: 'done', reason, line: `${outcomeLine('done', label)} ${reason}${team}` }
  return { kind: 'unsure', reason, line: `${outcomeLine('unsure', label, reason)}${team}` }
}

/** What a finished build is told to the assistant as: what exists now, and what does not. */
export function buildOutcome(card, report) {
  const label = cardLabel(card)
  const rows = Array.isArray(report?.agents) ? report.agents : []
  const made = rows.filter((r) => r.created && !r.problem)
  const troubled = rows.filter((r) => r.problem)
  if (!rows.length) return { kind: 'unsure', line: outcomeLine('unsure', label, 'The instance reported nothing.'), reason: 'The instance reported nothing.' }
  const parts = made.map((r) => `${r.name} (${r.files} files${r.schedule ? `, schedule "${r.schedule.name}" added switched off, id ${r.schedule.id}` : ''})`)
  const problems = troubled.map((r) => `${r.name}: ${r.problem}`).join('; ')
  // trinity-enterprise#1446: how a built system shows on the Grid (titles, avatars,
  // department, lines) and what could not be set, with why. Never a problem of the build.
  const team = made.length && typeof report?.team?.line === 'string' ? ` ${report.team.line.slice(0, 900)}` : ''
  // trinity-enterprise#1872: `created` is how many it made, for the product analytics count.
  const created = made.length
  if (!troubled.length) return { kind: 'done', line: `${outcomeLine('done', label)} Built ${parts.join(', ')}.${team}`, reason: '', created }
  const kind = made.length ? 'unsure' : 'refused'
  const reason = made.length ? `Built ${parts.join(', ')}. Not finished: ${problems}.${team}` : problems
  return { kind, line: outcomeLine(kind, label, reason), reason, created }
}
