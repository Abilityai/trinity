/**
 * trinity-enterprise#1655 — "How a run starts" in the workflow form: the
 * choices ↔ the five-field cron (read in UTC) both ways, a cron the choices
 * cannot express kept byte for byte, `enabled`, the plain sentence and next
 * run, the local-time line, the create and save bodies, and the rule that a
 * scheduled workflow takes no value from the start.
 */
import { describe, expect, it } from 'vitest'
import {
  choiceToCron,
  cronToChoice,
  scheduleState,
  scheduleBlock,
  scheduleSentence,
  nextRun,
  localTimeLine,
  readSchedule,
  startValueSteps,
  startConflictText,
  START_OFF,
} from '../../src/views/enterprise/workflows/workflowSchedule'
import { fromDefinition, toDefinition } from '../../src/views/enterprise/workflows/workflowForm'

const C = (often, extra = {}) => ({ often, hour: 9, minute: 30, weekday: 1, monthDay: 15, ...extra })

describe('choices → cron', () => {
  it.each([
    ['hour', '30 * * * *'],
    ['day', '30 9 * * *'],
    ['weekday', '30 9 * * 1-5'],
    ['week', '30 9 * * 1'],
    ['month', '30 9 15 * *'],
  ])('%s → %s', (often, cron) => {
    expect(choiceToCron(C(often))).toBe(cron)
  })
  it('a week on Sunday is 0; a month day is held to 1 to 28', () => {
    expect(choiceToCron(C('week', { weekday: 0, hour: 0, minute: 0 }))).toBe('0 0 * * 0')
    expect(choiceToCron(C('month', { monthDay: 31 }))).toBe('30 9 28 * *')
    expect(choiceToCron(C('month', { monthDay: 0 }))).toBe('30 9 1 * *')
  })
})

describe('cron → choices', () => {
  it.each(['30 * * * *', '30 9 * * *', '30 9 * * 1-5', '0 17 * * 5', '0 6 28 * *', '0 0 1 * *'])('%s round-trips', (cron) => {
    const c = cronToChoice(cron)
    expect(c).not.toBeNull()
    expect(choiceToCron(c)).toBe(cron)
  })
  it('reads each choice back', () => {
    expect(cronToChoice('30 * * * *')).toMatchObject({ often: 'hour', minute: 30 })
    expect(cronToChoice('5 7 * * *')).toMatchObject({ often: 'day', hour: 7, minute: 5 })
    expect(cronToChoice('5 7 * * 1-5')).toMatchObject({ often: 'weekday', hour: 7, minute: 5 })
    expect(cronToChoice('5 7 * * 3')).toMatchObject({ often: 'week', weekday: 3, hour: 7, minute: 5 })
    expect(cronToChoice('5 7 12 * *')).toMatchObject({ often: 'month', monthDay: 12, hour: 7, minute: 5 })
  })
  it.each(['*/15 * * * *', '00 9 * * *', '0 9 * * 0,6', '0 9 * * 7', '0 9 29 * *', '0 9 1 1 *', '0 9 1 * 1', '0 9-17 * * *', '0 9  * * *'])(
    'a cron the choices cannot express (%s) is custom',
    (cron) => expect(cronToChoice(cron)).toBeNull()
  )
})

describe('the schedule block the form sends', () => {
  it('by hand sends none; a new schedule sends {cron, enabled}', () => {
    expect(scheduleBlock(scheduleState(null), null)).toBeNull()
    const s = scheduleState(null)
    expect(s).toMatchObject({ mode: 'hand', enabled: true, custom: null })
    s.mode = 'schedule'
    s.choice = C('weekday')
    expect(scheduleBlock(s, null)).toEqual({ cron: '30 9 * * 1-5', enabled: true })
    s.enabled = false
    expect(scheduleBlock(s, null)).toEqual({ cron: '30 9 * * 1-5', enabled: false })
  })
  it('a saved custom schedule is kept byte for byte, its enabled switch still honoured, until another choice is picked', () => {
    const base = { cron: '*/15 * * * *', enabled: true }
    const s = scheduleState(base)
    expect(s).toMatchObject({ mode: 'schedule', custom: '*/15 * * * *', enabled: true })
    expect(s.choice.often).toBe('custom')
    expect(scheduleBlock(s, base)).toBe(base)
    s.enabled = false
    expect(scheduleBlock(s, base)).toEqual({ cron: '*/15 * * * *', enabled: false })
    s.choice.often = 'day'
    expect(scheduleBlock(s, base).cron).toBe(choiceToCron(s.choice))
    s.choice.often = 'custom'
    expect(scheduleBlock(s, base).cron).toBe('*/15 * * * *')
  })
  it('a saved schedule with enabled off reads as off; one without the key reads as on and is sent back unchanged', () => {
    expect(scheduleState({ cron: '0 9 * * *', enabled: false })).toMatchObject({ mode: 'schedule', enabled: false })
    const bare = { cron: '0 9 * * *' }
    const s = scheduleState(bare)
    expect(s.enabled).toBe(true)
    expect(scheduleBlock(s, bare)).toBe(bare)
  })
})

describe('the sentence and the next run', () => {
  // Monday 14 December 2026, 15:29 UTC.
  const NOW = new Date(Date.UTC(2026, 11, 14, 15, 29))
  it('next run of each choice', () => {
    const at = (c) => nextRun(c, NOW).toISOString()
    expect(at(C('hour'))).toBe('2026-12-14T15:30:00.000Z')
    expect(at(C('hour', { minute: 10 }))).toBe('2026-12-14T16:10:00.000Z')
    expect(at(C('day'))).toBe('2026-12-15T09:30:00.000Z')
    expect(at(C('day', { hour: 18 }))).toBe('2026-12-14T18:30:00.000Z')
    expect(at(C('weekday', { hour: 18 }))).toBe('2026-12-14T18:30:00.000Z')
    expect(at(C('week', { weekday: 1 }))).toBe('2026-12-21T09:30:00.000Z')
    expect(at(C('month', { monthDay: 14 }))).toBe('2027-01-14T09:30:00.000Z')
    expect(at(C('month', { monthDay: 14, hour: 18 }))).toBe('2026-12-14T18:30:00.000Z')
    expect(at(C('month', { monthDay: 15 }))).toBe('2026-12-15T09:30:00.000Z')
  })
  it('weekday skips the weekend', () => {
    const fri = new Date(Date.UTC(2026, 11, 18, 12, 0))
    expect(nextRun(C('weekday'), fri).toISOString()).toBe('2026-12-21T09:30:00.000Z')
  })
  it('says what was chosen and when the next run is, in plain words with no cron', () => {
    const s = { mode: 'schedule', choice: C('weekday'), custom: null, enabled: true }
    expect(scheduleSentence(s, { now: NOW })).toBe('Every weekday at 09:30 UTC; the next run is Tuesday 15 December at 09:30 UTC.')
    expect(scheduleSentence({ ...s, choice: C('hour') }, { now: NOW })).toBe('Every hour at 30 minutes past; the next run is Monday 14 December at 15:30 UTC.')
    expect(scheduleSentence({ ...s, choice: C('week', { weekday: 5 }) }, { now: NOW })).toBe('Every Friday at 09:30 UTC; the next run is Friday 18 December at 09:30 UTC.')
    expect(scheduleSentence({ ...s, choice: C('month') }, { now: NOW })).toBe('On day 15 of every month at 09:30 UTC; the next run is Tuesday 15 December at 09:30 UTC.')
    expect(scheduleSentence({ ...s, enabled: false }, { now: NOW })).toBe('Every weekday at 09:30 UTC, but the schedule is off, so no run starts on its own.')
  })
  it('a custom schedule says the server\'s own sentence; by hand says so', () => {
    const s = { mode: 'schedule', choice: { ...C('day'), often: 'custom' }, custom: '*/15 * * * *', enabled: true }
    expect(scheduleSentence(s, { now: NOW, customText: 'On a custom schedule.' })).toBe('On a custom schedule.')
    expect(scheduleSentence(s, { now: NOW })).not.toContain('*')
    expect(scheduleSentence({ ...s, enabled: false }, { now: NOW, customText: 'On a custom schedule.' })).toBe('On a custom schedule. The schedule is off, so no run starts on its own.')
    expect(scheduleSentence({ ...s, mode: 'hand' }, { now: NOW })).toBe('A person or an agent starts each run.')
  })
  it('the same time in the person\'s own time zone today', () => {
    expect(localTimeLine(C('day'), NOW, 'Europe/Berlin')).toBe('That is 10:30 in your time zone (Europe/Berlin) today.')
    expect(localTimeLine(C('day', { hour: 20 }), NOW, 'Asia/Tokyo')).toBe('That is 05:30 the next day in your time zone (Asia/Tokyo).')
    expect(localTimeLine(C('day', { hour: 2 }), NOW, 'America/New_York')).toBe('That is 21:30 the day before in your time zone (America/New_York).')
    expect(localTimeLine(C('day'), NOW, 'UTC')).toBe('Your time zone is UTC too.')
    expect(localTimeLine(C('hour'), NOW, 'Europe/Berlin')).toBe('')
  })
  it('a read keeps the server\'s sentence unless it would show the cron and the choices can say it', () => {
    expect(readSchedule('0 * * * *', "On the schedule '0 * * * *' (UTC), or by hand, or by an agent.")).toBe('Every hour on the hour, or by hand, or by an agent.')
    expect(readSchedule('0 9 1 * *', "On the schedule '0 9 1 * *' (UTC), or by hand, or by an agent.")).toBe('On day 1 of every month at 09:00 UTC, or by hand, or by an agent.')
    expect(readSchedule('0 9 * * 1-5', 'Weekdays at 09:00 UTC, or by hand, or by an agent.')).toBe('Weekdays at 09:00 UTC, or by hand, or by an agent.')
    expect(readSchedule('*/5 * * * *', 'Server words.')).toBe('Server words.')
    expect(readSchedule(null, 'Starts by hand or by an agent; no schedule.')).toBe('Starts by hand or by an agent; no schedule.')
  })
})

describe('a scheduled workflow takes no value from the start', () => {
  const DEF = {
    slug: 'brief', name: 'Brief',
    schedule: { cron: '*/15 * * * *', enabled: true },
    stations: [
      { key: 'fetch', agent: 'ruby', playbook: 'draft-note', after: [], when: null, with: { topic: { start: 'topic' }, tone: { value: 'plain' } } },
      { key: 'draft', agent: 'sage', playbook: 'fact-check', after: ['fetch'], when: null, with: { text: { value: 'x' } } },
    ],
  }
  it('a saved start value is a value the form draws, and goes back unchanged', () => {
    const steps = fromDefinition(DEF, null)
    expect(steps[0].values.find((v) => v.name === 'topic')).toMatchObject({ mode: 'start' })
    expect(steps[0].extraWith).toEqual({})
    const body = toDefinition({ name: 'Brief', steps, catalog: null, base: DEF })
    expect(body).toEqual(DEF)
  })
  it('names the steps that take one, by number and name', () => {
    const steps = fromDefinition(DEF, null)
    expect(startValueSteps(steps).map((x) => x.index)).toEqual([0])
    expect(startConflictText(steps)).toBe('Step 1, Fetch takes a value from the start, and a scheduled run starts with nothing given. Change that value, or start runs by hand.')
    steps[1].values.push({ name: 'more', mode: 'start', spec: { start: 'more' } })
    expect(startConflictText(steps)).toBe('Steps 1, Fetch and 2, Draft take a value from the start, and a scheduled run starts with nothing given. Change those values, or start runs by hand.')
    steps.forEach((s) => (s.values = s.values.filter((v) => v.mode !== 'start')))
    expect(startConflictText(steps)).toBe('')
    expect(START_OFF).toMatch(/scheduled run/)
  })
  it('the create body carries the schedule block, and by hand on an edit drops the saved one', () => {
    const steps = fromDefinition(DEF, null)
    const created = toDefinition({ name: 'Brief', steps, catalog: null, limits: { open_runs: 1 }, schedule: { cron: '0 9 * * 1-5', enabled: true } })
    expect(created.schedule).toEqual({ cron: '0 9 * * 1-5', enabled: true })
    expect('schedule' in toDefinition({ name: 'Brief', steps, catalog: null, schedule: null })).toBe(false)
    const edited = toDefinition({ name: 'Brief', steps, catalog: null, base: DEF, schedule: null })
    expect('schedule' in edited).toBe(false)
    const kept = toDefinition({ name: 'Brief', steps, catalog: null, base: DEF, schedule: DEF.schedule })
    expect(kept.schedule).toBe(DEF.schedule)
  })
})
