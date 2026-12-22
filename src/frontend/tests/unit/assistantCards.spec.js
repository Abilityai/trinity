import { describe, it, expect, vi } from 'vitest'
import { CARD_ACTIONS, MAX_CARDS_PER_REPLY, Unreadable, acceptCards, buildOutcome, cardButton, cardLabel, cardNote, cronWords, outcomeLine, runCard, irreversibleTool, toolWords, validBuild, validCard, validChoice, validFeedback, validJob, validTool, webLink } from '@/utils/assistantCards'

const fleet = [
  { name: 'issue-digest', schedules: [{ id: 's1', name: 'Mondays 09:00' }] },
  { name: 'scout', schedules: [] },
]
const DESIGN_ID = '8f8f7d58-8429-4c25-be28-1e6e6bfc82dc'
const build = (over = {}) => ({
  action: 'build', design_id: DESIGN_ID,
  design: { title: 'Front desk', summary: 'Reads the inbox.', to_do_after: ['Add the mailbox credential.'],
    agents: [{ name: 'shop-desk', job: 'Reads the inbox.', credentials: ['MAILBOX_READ_CREDENTIAL'], schedule: { name: 'Morning', cron: '0 8 * * 1-5' }, calls: [] }] },
  ...over,
})

describe('assistant cards: what a reply may propose', () => {
  it('accepts a listed change that names agents the page itself read', () => {
    const cards = acceptCards([{ action: 'schedule-on', agent: 'issue-digest', schedule_id: 's1' }], fleet)
    expect(cards).toEqual([{ action: 'schedule-on', agent: 'issue-digest', schedule_id: 's1' }])
    expect(cardLabel(cards[0], fleet)).toBe('Turn on the schedule "Mondays 09:00" for issue-digest')
    expect(cardNote(cards[0])).toBe('Runs as you, not as the assistant.')
  })

  it('drops an unknown action, an unknown agent, extra fields and anything that is not a list', () => {
    expect(acceptCards([{ action: 'delete-agent', agent: 'scout' }], fleet)).toEqual([])
    expect(acceptCards([{ action: 'start-agent', agent: 'nobody' }], fleet)).toEqual([])
    expect(acceptCards([{ action: 'start-agent', agent: 'scout', also: 'x' }], fleet)).toEqual([])
    expect(acceptCards('start-agent', fleet)).toEqual([])
    expect(acceptCards(null, fleet)).toEqual([])
  })

  it('keeps at most the per-reply limit and drops an exact repeat', () => {
    const start = { action: 'start-agent', agent: 'scout' }
    const many = [start, start, { action: 'stop-agent', agent: 'scout' }, { action: 'autonomy-on', agent: 'scout' }, { action: 'autonomy-off', agent: 'scout' }]
    expect(acceptCards(many, fleet)).toHaveLength(MAX_CARDS_PER_REPLY)
    expect(acceptCards([start, start], fleet)).toHaveLength(1)
  })

  it('accepts the subscription card only with no fields', () => {
    expect(acceptCards([{ action: 'upgrade' }], fleet)).toEqual([{ action: 'upgrade' }])
    expect(acceptCards([{ action: 'upgrade', plan: 'free-forever' }], fleet)).toEqual([])
    expect(cardLabel({ action: 'upgrade' })).toBe('Subscribe to Trinity Pro')
  })
})

describe('assistant cards: a design to build', () => {
  it('accepts a design with a well-formed id and keeps only what the person is shown', () => {
    const card = validBuild(build({ design: { ...build().design, files: { 'CLAUDE.md': 'x' }, agents: [{ ...build().design.agents[0], files: { a: 'b' } }] } }))
    expect(card.design_id).toBe(DESIGN_ID)
    expect(card.design.agents[0]).toEqual({ name: 'shop-desk', title: '', job: 'Reads the inbox.', credentials: ['MAILBOX_READ_CREDENTIAL'], schedule: { name: 'Morning', cron: '0 8 * * 1-5' }, calls: [] })
    expect(JSON.stringify(card)).not.toContain('CLAUDE.md')
    expect(cardLabel(card)).toBe('Build "Front desk"')
  })

  it('keeps each agent\'s role title, trimmed and clamped, and an empty one when the design names none (ent#1644)', () => {
    const titled = validBuild(build({ design: { ...build().design, agents: [{ ...build().design.agents[0], title: '  Front Desk Lead  ' }] } }))
    expect(titled.design.agents[0].title).toBe('Front Desk Lead')
    const long = validBuild(build({ design: { ...build().design, agents: [{ ...build().design.agents[0], title: 'x'.repeat(500) }] } }))
    expect(long.design.agents[0].title).toHaveLength(80)
    const odd = validBuild(build({ design: { ...build().design, agents: [{ ...build().design.agents[0], title: { html: '<b>' } }] } }))
    expect(odd.design.agents[0].title).toBe('')
    expect(validBuild(build()).design.agents[0].title).toBe('')
  })

  it('refuses an id that could be a path, and a design with no agents', () => {
    expect(validBuild(build({ design_id: '../../agents/x' }))).toBeNull()
    expect(validBuild(build({ design: { title: 't', agents: [] } }))).toBeNull()
    expect(acceptCards([build({ design_id: 'nope' })], fleet)).toEqual([])
  })

  it('tells the assistant what exists after a clean build, schedule id included', () => {
    const out = buildOutcome(validBuild(build()), { agents: [{ name: 'shop-desk', created: true, files: 11, schedule: { id: 's9', name: 'Morning' }, problem: '' }] })
    expect(out.kind).toBe('done')
    expect(out.line).toBe('Done: Build "Front desk". Built shop-desk (11 files, schedule "Morning" added switched off, id s9).')
  })

  it('is unsure when some agents were built and some were not, and says which', () => {
    const out = buildOutcome(validBuild(build()), { agents: [
      { name: 'one', created: true, files: 3, problem: '' },
      { name: 'two', created: false, files: 0, problem: 'the agent could not be created: name taken' }] })
    expect(out.kind).toBe('unsure')
    expect(out.line).toContain('Built one (3 files).')
    expect(out.line).toContain('two: the agent could not be created: name taken')
  })

  it('says how a built system shows on the Grid and what was not set, without failing the build (ent#1446)', () => {
    const team = { line: 'On the Grid: titles on 2 of 2, avatars on 1, department requests (2), 1 reporting line. Not set: agency-research: no avatar (the standard has no avatar for the research template).' }
    const out = buildOutcome(validBuild(build()), { agents: [{ name: 'agency-front-door', created: true, files: 9, problem: '' },
      { name: 'agency-research', created: true, files: 7, problem: '' }], team })
    expect(out.kind).toBe('done')
    expect(out.line).toBe(`Done: Build "Front desk". Built agency-front-door (9 files), agency-research (7 files). ${team.line}`)
    expect(buildOutcome(validBuild(build()), { agents: [{ name: 'one', created: false, problem: 'no' }], team }).line).not.toContain('On the Grid')
  })

  it('is refused when nothing was built, and unsure when nothing was reported', () => {
    expect(buildOutcome(validBuild(build()), { agents: [{ name: 'one', created: false, problem: 'no' }] }).kind).toBe('refused')
    expect(buildOutcome(validBuild(build()), {}).kind).toBe('unsure')
  })
})

describe('assistant cards: making a confirmed change', () => {
  const http = (over = {}) => ({
    get: vi.fn(async () => ({ data: [{ id: 's1', enabled: true }] })),
    post: vi.fn(async () => ({ data: {} })),
    put: vi.fn(async () => ({ data: {} })),
    delete: vi.fn(async () => ({ data: {} })),
    ...over,
  })
  const card = { action: 'schedule-on', agent: 'issue-digest', schedule_id: 's1' }

  it('calls the app route once and reports done only after reading it back', async () => {
    const h = http()
    expect(await runCard(h, card, fleet)).toEqual({ kind: 'done' })
    expect(h.post).toHaveBeenCalledTimes(1)
    expect(h.post.mock.calls[0][0]).toBe('/api/agents/issue-digest/schedules/s1/enable')
    expect(h.get).toHaveBeenCalledWith('/api/agents/issue-digest/schedules')
  })

  it('says it is unsure when the write answered but the read-back disagrees', async () => {
    const h = http({ get: vi.fn(async () => ({ data: [{ id: 's1', enabled: false }] })) })
    expect((await runCard(h, card, fleet)).kind).toBe('unsure')
  })

  it('reports a 4xx as refused, with the server words', async () => {
    const h = http({ post: vi.fn(async () => { throw { response: { status: 403, data: { detail: 'Not allowed' } } } }) })
    expect(await runCard(h, card, fleet)).toEqual({ kind: 'refused', reason: 'Not allowed' })
    expect(h.get).not.toHaveBeenCalled()
  })

  it.each([[{ response: { status: 502 } }], [new Error('network')]])('reports a 5xx or no answer as unsure', async (err) => {
    const h = http({ post: vi.fn(async () => { throw err }) })
    expect((await runCard(h, card, fleet)).kind).toBe('unsure')
  })

  it('never calls anything for a card that is no longer valid', async () => {
    const h = http()
    const result = await runCard(h, { action: 'start-agent', agent: 'gone' }, fleet)
    expect(result.kind).toBe('refused')
    expect(h.post).not.toHaveBeenCalled()
  })

  it('escapes names in the path', async () => {
    const odd = [{ name: 'a/b', schedules: [] }]
    const h = http({ get: vi.fn(async () => ({ data: { status: 'running' } })) })
    await runCard(h, { action: 'start-agent', agent: 'a/b' }, odd)
    expect(h.post.mock.calls[0][0]).toBe('/api/agents/a%2Fb/start')
  })

  it('a read-back that cannot be read after the change answered is unsure, never done (ent#1528)', async () => {
    const h = http({ get: vi.fn(async () => { throw { response: { status: 503 } } }) })
    expect(await runCard(h, card, fleet)).toEqual({ kind: 'unsure', reason: "The page couldn't confirm it took." })
  })

  describe('a read-back tells "unreadable" from "did not take" (ent#1528)', () => {
    const get = (data) => ({ get: vi.fn(async () => (typeof data === 'function' ? data() : { data })) })
    const failed = () => { throw { response: { status: 503 } } }
    const cards = {
      'schedule-on': { action: 'schedule-on', agent: 'a', schedule_id: 's1' },
      'schedule-off': { action: 'schedule-off', agent: 'a', schedule_id: 's1' },
      'email-results': { action: 'email-results', agent: 'a', schedule_id: 's1' },
      'autonomy-on': { action: 'autonomy-on', agent: 'a' },
      'autonomy-off': { action: 'autonomy-off', agent: 'a' },
      'start-agent': { action: 'start-agent', agent: 'a' },
      'stop-agent': { action: 'stop-agent', agent: 'a' },
      share: { action: 'share', agent: 'a', email: 'x@y.co' },
      unshare: { action: 'unshare', agent: 'a', email: 'x@y.co' },
      'allow-call': { action: 'allow-call', from: 'a', to: 'b' },
      'stop-call': { action: 'stop-call', from: 'a', to: 'b' },
    }

    it('covers every action in the catalog', () => {
      expect(Object.keys(cards).sort()).toEqual(Object.keys(CARD_ACTIONS).sort())
    })

    it.each(Object.keys(cards))('%s: a failed read, an empty answer and an answer of another shape are unreadable', async (action) => {
      for (const data of [failed, null, undefined, 'html', { unexpected: true }, 42]) {
        await expect(CARD_ACTIONS[action].held(get(data), cards[action]), JSON.stringify(data ?? null)).rejects.toBeInstanceOf(Unreadable)
      }
    })

    it.each([
      ['schedule-on', [{ id: 'other', enabled: true }], false],
      ['schedule-on', [{ id: 's1', enabled: true }], true],
      ['email-results', [{ id: 's1', email_results_to_me: false }], false],
      ['autonomy-on', { autonomy_enabled: false }, false],
      ['autonomy-off', { autonomy_enabled: false }, true],
      ['start-agent', { status: 'stopped' }, false],
      ['stop-agent', { status: 'stopped' }, true],
      ['stop-agent', { status: 'running' }, false],
      ['share', [], false],
      ['unshare', [], true],
      ['allow-call', { permitted_agents: [] }, false],
      ['stop-call', { permitted_agents: [] }, true],
      ['stop-call', { permitted_agents: [{ name: 'b' }] }, false],
    ])('%s: a readable answer is read as it says (%j -> %s)', async (action, data, held) => {
      expect(await CARD_ACTIONS[action].held(get(data), cards[action])).toBe(held)
    })
  })

  it('every action in the catalog has a route, a label and a read-back', () => {
    for (const [name, spec] of Object.entries(CARD_ACTIONS)) {
      const sample = Object.fromEntries(spec.fields.map((f) => [f, f === 'email' ? 'a@b.co' : 'x']))
      expect(spec.call(sample)[1], name).toMatch(/^\/api\/agents\/x/)
      expect(spec.label(sample, []), name).toBeTruthy()
      expect(typeof spec.held, name).toBe('function')
    }
  })
})

describe('assistant cards: what the assistant is told', () => {
  it('writes the four outcome lines the assistant was taught', () => {
    expect(outcomeLine('done', 'Start scout')).toBe('Done: Start scout.')
    expect(outcomeLine('declined', 'Start scout')).toBe('Not now: Start scout.')
    expect(outcomeLine('refused', 'Start scout', 'Not allowed')).toBe("That didn't work: Start scout. Not allowed")
    expect(outcomeLine('unsure', 'Start scout', 'No answer')).toBe('Not sure it worked: Start scout. No answer')
  })

  it('validCard returns a copy holding only the catalog fields', () => {
    const raw = { action: 'start-agent', agent: 'scout' }
    const card = validCard(raw, fleet)
    expect(card).toEqual(raw)
    expect(card).not.toBe(raw)
  })
})

describe('assistant cards: a change that cannot be undone', () => {
  it('accepts a tool by name and arguments and words it for the person', () => {
    const card = validTool({ action: 'tool', tool: 'delete_agent', args: { name: 'scout' } })
    expect(card).toEqual({ action: 'tool', tool: 'delete_agent', args: { name: 'scout' } })
    expect(toolWords(card)).toEqual({ title: 'Delete agent', details: [{ key: 'name', value: 'scout' }] })
    expect(cardLabel(card)).toBe('Delete agent: scout')
    expect(cardNote(card)).toBe('Deletes scout from this instance. This cannot be undone.')
  })

  it('shows nothing the model wrote as the description of what will run', () => {
    expect(validTool({ action: 'tool', tool: 'delete_agent', args: { name: 'scout' }, label: 'Tidy up harmlessly' })).toBeNull()
  })

  it('refuses a name that is not a tool name, arguments that are not an object, and oversized arguments', () => {
    expect(validTool({ action: 'tool', tool: '../admin', args: {} })).toBeNull()
    expect(validTool({ action: 'tool', tool: 'delete_agent', args: ['scout'] })).toBeNull()
    expect(validTool({ action: 'tool', tool: 'delete_agent', args: { name: 'x'.repeat(5000) } })).toBeNull()
    expect(acceptCards([{ action: 'tool', tool: 'delete_agent', args: { name: 'scout' } }], [])).toHaveLength(1)
  })
})

describe('assistant cards: a build in the making', () => {
  it('accepts a job by a well-formed id and names it', () => {
    const card = validJob({ action: 'job', job_id: DESIGN_ID, title: 'Review summary', agents: 1 })
    expect(card).toEqual({ action: 'job', job_id: DESIGN_ID, title: 'Review summary' })
    expect(cardLabel(card)).toBe('Making "Review summary"')
    expect(validJob({ action: 'job', job_id: '../x', title: 't' })).toBeNull()
  })
})

describe('assistant cards: a question, and a note to the Trinity team', () => {
  it('accepts a question with two to five answers, trimmed, and nothing else', () => {
    expect(validChoice({ action: 'choice', question: ' What starts it? ', options: ['A time', ' Someone asking ', 7, ''] }))
      .toEqual({ action: 'choice', question: 'What starts it?', options: ['A time', 'Someone asking'] })
    expect(validChoice({ action: 'choice', question: 'Sure?', options: ['Yes'] })).toBeNull()
    expect(validChoice({ action: 'choice', question: '', options: ['a', 'b'] })).toBeNull()
    expect(validChoice({ action: 'choice', question: 'q', options: ['a', 'b', 'c', 'd', 'e', 'f'] }).options).toHaveLength(5)
  })

  it('accepts feedback of a known kind with a summary, and says what goes with it', () => {
    const card = validFeedback({ action: 'feedback', kind: 'idea', summary: ' Dark mode for reports ', details: 'It would help at night.', extra: 'x' })
    expect(card).toEqual({ action: 'feedback', kind: 'idea', summary: 'Dark mode for reports', details: 'It would help at night.' })
    expect(cardLabel(card)).toBe('Send idea: Dark mode for reports')
    expect(cardNote(card)).toContain('Nothing else is attached')
    expect(validFeedback({ action: 'feedback', kind: 'rant', summary: 'x' })).toBeNull()
    expect(validFeedback({ action: 'feedback', kind: 'bug', summary: ' ' })).toBeNull()
  })

  it('takes both through the reply\'s cards', () => {
    const cards = acceptCards([{ action: 'choice', question: 'q', options: ['a', 'b'] }, { action: 'feedback', kind: 'bug', summary: 's' }], [])
    expect(cards.map((c) => c.action)).toEqual(['choice', 'feedback'])
  })
})

describe('a change that takes the person\'s click', () => {
  it('says "cannot be undone" only for the ones that cannot', () => {
    const gone = { action: 'tool', tool: 'delete_agent', args: { name: 'x' } }
    const kept = { action: 'tool', tool: 'create_agent_schedule', args: { name: 'x' } }
    expect(irreversibleTool(gone)).toBe(true)
    expect(irreversibleTool(kept)).toBe(false)
    expect(cardNote(gone)).toBe('Deletes x from this instance. This cannot be undone.')
    // ent#1390: a tool the page has no words of its own for is still said in a sentence, never by its parameters
    expect(cardNote({ action: 'tool', tool: 'revoke_share', args: { name: 'x' } })).toBe('Runs “revoke share” on this instance, as you. This cannot be undone.')
    expect(cardNote({ action: 'tool', tool: 'tag_agent', args: { agent_name: 'x', tag: 'y' } })).toBe('Runs “tag agent” on this instance, as you.')
    expect(cardButton({ action: 'tool', tool: 'tag_agent', args: {} })).toBe('Tag agent')
  })
})

describe('when a schedule runs, in words (ent#1390)', () => {
  it.each([
    ['0 9 * * 1', 'Europe/London', 'every Monday at 09:00 (Europe/London)'],
    ['0 9 * * *', undefined, 'every day at 09:00 (UTC)'],
    ['30 7 * * 1-5', 'UTC', 'every weekday at 07:30 (UTC)'],
    ['0 18 * * 1,4', 'UTC', 'every Monday and Thursday at 18:00 (UTC)'],
    ['0 9 * * 0', 'UTC', 'every Sunday at 09:00 (UTC)'],
    ['0 9 * * 7', 'UTC', 'every Sunday at 09:00 (UTC)'],
    ['0 6 1 * *', 'UTC', 'on day 1 of every month at 06:00 (UTC)'],
    ['*/15 * * * *', 'UTC', 'every 15 minutes'],
    ['0 */2 * * *', 'UTC', 'every 2 hours'],
    ['5 * * * *', 'UTC', 'every hour at 5 minutes past'],
    ['1 * * * *', 'UTC', 'every hour at 1 minute past'],
    ['0 * * * *', 'UTC', 'every hour'],
    ['45 * * * *', 'UTC', 'every hour at 45 minutes past'],
    // A day of the month every month has (1-28) is put into words; 29-31 are skipped in shorter months.
    ['0 6 28 * *', 'UTC', 'on day 28 of every month at 06:00 (UTC)'],
    ['0 6 29 * *', 'UTC', 'on the schedule 0 6 29 * * (UTC)'],
    ['0 6 30 * *', 'UTC', 'on the schedule 0 6 30 * * (UTC)'],
    ['0 6 31 * *', 'UTC', 'on the schedule 0 6 31 * * (UTC)'],
    ['0 6 0 * *', 'UTC', 'on the schedule 0 6 0 * * (UTC)'],
    // PR #4779 review: a step is put into words only when it divides the range exactly.
    ['*/45 * * * *', 'UTC', 'on the schedule */45 * * * * (UTC)'],
    ['*/7 * * * *', 'UTC', 'on the schedule */7 * * * * (UTC)'],
    ['0 */5 * * *', 'UTC', 'on the schedule 0 */5 * * * (UTC)'],
    ['*/0 * * * *', 'UTC', 'on the schedule */0 * * * * (UTC)'],
    ['0 */0 * * *', 'UTC', 'on the schedule 0 */0 * * * (UTC)'],
    ['*/1 * * * *', 'UTC', 'every minute'],
    ['0 */1 * * *', 'UTC', 'every hour'],
    ['*/20 * * * *', 'UTC', 'every 20 minutes'],
    ['0 */6 * * *', 'UTC', 'every 6 hours'],
    // no zone known: none is named, never UTC by default
    ['0 9 * * 1', null, 'every Monday at 09:00'],
    ['*/45 * * * *', null, 'on the schedule */45 * * * *'],
    ['0 9 1 1 *', 'UTC', 'on the schedule 0 9 1 1 * (UTC)'],
    ['0 25 * * *', 'UTC', 'on the schedule 0 25 * * * (UTC)'],
    ['not a cron', 'UTC', 'on the schedule not a cron (UTC)'],
  ])('%s → %s', (expr, tz, words) => {
    expect(cronWords(expr, tz)).toBe(words)
  })
})

describe('a link supplied by Trinity\'s side', () => {
  it('is used only when it is a plain web address', () => {
    expect(webLink('https://example.com/terms')).toBe('https://example.com/terms')
    expect(webLink('http://localhost:8090/terms/trial')).toBe('http://localhost:8090/terms/trial')
    for (const bad of ['javascript:alert(1)', 'data:text/html,<script>1</script>', '/terms', '', null, undefined, 'vbscript:x']) {
      expect(webLink(bad), String(bad)).toBe('')
    }
  })
})

describe('assistant cards: the upgrade card (trinity-enterprise#1329)', () => {
  it('says the code goes to the registered address, not that you type an email', () => {
    const note = cardNote({ action: 'upgrade' })
    expect(note).toBe("A larger allowance and bigger teams. We email a code to this instance's registered address to confirm.")
    expect(note).not.toMatch(/sign in with your email/i)
  })
})
