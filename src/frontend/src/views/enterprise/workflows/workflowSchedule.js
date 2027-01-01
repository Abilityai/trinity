/**
 * "How a run starts" in the workflow form (trinity-enterprise#1655): the
 * choices a person picks ↔ the `schedule` block a definition carries
 * (`{cron, enabled}`, a five-field cron read in UTC). Pure functions, so the
 * form, the Setup tab, the header and the tests read one translation.
 *
 * A cron maps to choices only when the choices write it back character for
 * character; anything else is a custom schedule, kept as saved until the
 * person picks another choice. No cron is ever put into words here.
 */

export const OFTEN = [
  { id: 'hour', words: 'Every hour' },
  { id: 'day', words: 'Every day' },
  { id: 'weekday', words: 'Every weekday' },
  { id: 'week', words: 'Every week' },
  { id: 'month', words: 'Every month' },
]
export const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']
const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December']
export const MONTH_DAYS = Array.from({ length: 28 }, (_, i) => i + 1)

export const DEFAULT_CHOICE = Object.freeze({ often: 'weekday', hour: 9, minute: 0, weekday: 1, monthDay: 1 })

const clamp = (n, lo, hi, d) => {
  const x = Number.parseInt(n, 10)
  return Number.isFinite(x) ? Math.min(hi, Math.max(lo, x)) : d
}
const two = (n) => String(n).padStart(2, '0')
export const timeOf = (c) => `${two(clamp(c.hour, 0, 23, 0))}:${two(clamp(c.minute, 0, 59, 0))}`

/** The choices → the cron they declare (UTC). */
export function choiceToCron(c) {
  const m = clamp(c.minute, 0, 59, 0)
  const h = clamp(c.hour, 0, 23, 0)
  switch (c.often) {
    case 'hour':
      return `${m} * * * *`
    case 'day':
      return `${m} ${h} * * *`
    case 'weekday':
      return `${m} ${h} * * 1-5`
    case 'week':
      return `${m} ${h} * * ${clamp(c.weekday, 0, 6, 1)}`
    case 'month':
      return `${m} ${h} ${clamp(c.monthDay, 1, 28, 1)} * *`
    default:
      return null
  }
}

const INT = /^(0|[1-9]\d*)$/
/** A cron → the choices that write it back exactly, or null (a custom schedule). */
export function cronToChoice(cron) {
  if (typeof cron !== 'string') return null
  const p = cron.split(' ')
  if (p.length !== 5 || !INT.test(p[0])) return null
  const minute = Number(p[0])
  let c = null
  if (p[1] === '*' && p[2] === '*' && p[3] === '*' && p[4] === '*') c = { often: 'hour' }
  else if (INT.test(p[1]) && p[3] === '*') {
    const hour = Number(p[1])
    if (p[2] === '*' && p[4] === '*') c = { often: 'day', hour }
    else if (p[2] === '*' && p[4] === '1-5') c = { often: 'weekday', hour }
    else if (p[2] === '*' && INT.test(p[4])) c = { often: 'week', hour, weekday: Number(p[4]) }
    else if (INT.test(p[2]) && p[4] === '*') c = { often: 'month', hour, monthDay: Number(p[2]) }
  }
  if (!c) return null
  const choice = { ...DEFAULT_CHOICE, ...c, minute }
  return choiceToCron(choice) === cron ? choice : null
}

/** The form's state from a saved `schedule` block (or none). */
export function scheduleState(block) {
  if (!block || typeof block.cron !== 'string') return { mode: 'hand', choice: { ...DEFAULT_CHOICE }, custom: null, enabled: true }
  const choice = cronToChoice(block.cron)
  return {
    mode: 'schedule',
    choice: choice || { ...DEFAULT_CHOICE, often: 'custom' },
    custom: choice ? null : block.cron,
    enabled: block.enabled !== false,
  }
}

/**
 * The `schedule` block the form sends, or null for "By hand". An unchanged
 * saved block is sent back as the very object it read.
 */
export function scheduleBlock(state, base = null) {
  if (!state || state.mode !== 'schedule') return null
  const cron = state.choice.often === 'custom' ? state.custom : choiceToCron(state.choice)
  if (!cron) return null
  const enabled = state.enabled !== false
  if (base && base.cron === cron && (base.enabled !== false) === enabled) return base
  return { cron, enabled }
}

/** The choices in words, as the server says the same cron (ent#1655): "Weekdays at 09:00 UTC". */
export function choiceWords(c) {
  const t = `${timeOf(c)} UTC`
  switch (c.often) {
    case 'hour': {
      const m = clamp(c.minute, 0, 59, 0)
      return m ? `Every hour at ${m} minute${m === 1 ? '' : 's'} past` : 'Every hour on the hour'
    }
    case 'day':
      return `Every day at ${t}`
    case 'weekday':
      return `Weekdays at ${t}`
    case 'week':
      return `${DAYS[clamp(c.weekday, 0, 6, 1)]}s at ${t}`
    case 'month':
      return `On day ${clamp(c.monthDay, 1, 28, 1)} of every month at ${t}`
    default:
      return ''
  }
}

const matchesDay = (c, d) => {
  if (c.often === 'weekday') return d.getUTCDay() >= 1 && d.getUTCDay() <= 5
  if (c.often === 'week') return d.getUTCDay() === clamp(c.weekday, 0, 6, 1)
  if (c.often === 'month') return d.getUTCDate() === clamp(c.monthDay, 1, 28, 1)
  return true
}

/** The first time after `now` the choices fire (a Date, UTC). */
export function nextRun(c, now = new Date()) {
  const m = clamp(c.minute, 0, 59, 0)
  if (c.often === 'hour') {
    const d = new Date(now.getTime())
    d.setUTCSeconds(0, 0)
    d.setUTCMinutes(m)
    if (d <= now) d.setUTCHours(d.getUTCHours() + 1)
    return d
  }
  const h = clamp(c.hour, 0, 23, 0)
  for (let i = 0; i < 62; i += 1) {
    const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + i, h, m))
    if (d > now && matchesDay(c, d)) return d
  }
  return null
}

const dayWords = (d) => `${DAYS[d.getUTCDay()]} ${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`
// A switched-off schedule keeps its time and says who starts a run instead, in the server's words (ent#1655).
const offWords = (what, agents) => `${what}, switched off; starts by hand${(agents || []).filter(Boolean).length ? ' or by an agent' : ''}.`
export const BY_HAND = 'A person starts each run.'

/**
 * "By hand": a person starts each run, and so does each agent named as one that
 * may start it (`agents`, their labels): "A person or Ruby starts each run.",
 * "A person, Piper or Ruby starts each run." With none named, a person only.
 */
export function byHandSentence(agents = []) {
  const names = [...new Set((agents || []).filter(Boolean))]
  if (!names.length) return BY_HAND
  const who = ['A person', ...names]
  return `${who.slice(0, -1).join(', ')} or ${who.at(-1)} starts each run.`
}

/** One plain sentence: what was chosen and when the next run is. `agents`: the named starters' labels. */
export function scheduleSentence(state, { now = new Date(), customText = '', agents = [] } = {}) {
  if (!state || state.mode !== 'schedule') return byHandSentence(agents)
  if (state.choice.often === 'custom') {
    // `customText` is the server's sentence for the saved cron AND switch, so it already says on or off:
    // said as is, once. Once the switch moves away from the saved state the form says its own (ent#1655 F1).
    if (customText) return customText
    return state.enabled === false ? offWords('A custom schedule', agents) : 'A custom schedule, kept as it was saved.'
  }
  const what = choiceWords(state.choice)
  if (state.enabled === false) return offWords(what, agents)
  const next = nextRun(state.choice, now)
  return next ? `${what}; the next run is ${dayWords(next)} at ${two(next.getUTCHours())}:${two(next.getUTCMinutes())} UTC.` : `${what}.`
}

/** The person's own time zone (falls back to UTC). */
export const ownTimeZone = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
  } catch {
    return 'UTC'
  }
}

/** The chosen UTC time in the person's own time zone today, in one line ('' for every hour). */
export function localTimeLine(c, now = new Date(), tz = ownTimeZone()) {
  if (!c || c.often === 'hour' || c.often === 'custom') return ''
  if (tz === 'UTC' || tz === 'Etc/UTC') return 'Your time zone is UTC too.'
  const at = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), clamp(c.hour, 0, 23, 0), clamp(c.minute, 0, 59, 0)))
  let parts
  try {
    parts = Object.fromEntries(
      new Intl.DateTimeFormat('en-GB', { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
        .formatToParts(at)
        .map((p) => [p.type, p.value])
    )
  } catch {
    return ''
  }
  const local = `${parts.year}-${parts.month}-${parts.day}`
  const utc = at.toISOString().slice(0, 10)
  const time = `${parts.hour}:${parts.minute}`
  if (local === utc) return `That is ${time} in your time zone (${tz}) today.`
  return `That is ${time} ${local > utc ? 'the next day' : 'the day before'} in your time zone (${tz}).`
}

/** Who a scheduled run starts as (the schedule itself; the saver is recorded). */
export const SCHEDULED_AS = "A scheduled run starts in the schedule's own name, with no person at the keyboard; it is recorded as scheduled by you."

/** Shown on a step while "On a schedule" is chosen. */
export const START_OFF = "A value from the start can't be used: a scheduled run starts with nothing given."

/** The steps (with their index) that take a value from the start. */
export function startValueSteps(steps) {
  return (steps || [])
    .map((step, index) => ({ step, index }))
    .filter(({ step }) => step.kind === 'playbook' && (step.values || []).some((v) => v.mode === 'start'))
}

/** The sentence naming those steps, or '' when none does. */
export function startConflictText(steps) {
  const hit = startValueSteps(steps)
  if (!hit.length) return ''
  const named = hit.map(({ step, index }) => `${index + 1}, ${String(step.name || '').trim() || 'unnamed'}`)
  const list = named.length < 2 ? named[0] : `${named.slice(0, -1).join(', ')} and ${named.at(-1)}`
  return hit.length === 1
    ? `Step ${list} takes a value from the start, and a scheduled run starts with nothing given. Change that value, or start runs by hand.`
    : `Steps ${list} take a value from the start, and a scheduled run starts with nothing given. Change those values, or start runs by hand.`
}
