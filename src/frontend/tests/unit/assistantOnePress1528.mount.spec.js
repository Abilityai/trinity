// @vitest-environment jsdom
/**
 * trinity-enterprise#1528 — one press is one turn, in every shape the panel can
 * meet it.
 *
 * (a) A change card whose read-back cannot be read after a reload says it may
 *     already have run, with Check again, instead of asking the same question.
 * (b) The same card pressed in two tabs on one conversation is one press: the
 *     second tab sends the first tab's press (same id, same message), or sends
 *     nothing when that press can no longer be repeated safely. Every other
 *     confirmable card confirmed in another tab is not sent again.
 * (c) A Build offered again at its deadline reads what the instance has before
 *     it builds again; a Build whose agent list is unreadable at the deadline
 *     says the result is unknown, with Check again.
 * (d) A person's own message whose answer was lost is offered again for as
 *     long as a lost press, and Send again sends the step that was lost again
 *     under its own turn id. One Trinity was still working on when the panel
 *     stopped following it is not: that case keeps its own words (ent#1615).
 *
 * The fake instance follows the per-step hold contract (trinity-enterprise#1615):
 * every step (the message, and each continue) has a turn id of its own, held
 * for a day; while its run goes on a repeat answers 409 turn_running; once it
 * has an answer a repeat gets that answer without running anything. A response
 * lost on the way back (`drops`) is lost after the instance did the work.
 *
 * Mounted through the real AssistantWidget and the real store; two tabs are two
 * mounted panels, each with its own store, over this browser's localStorage.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 1, builds_limit: 1, reached: null, resets_at: null }
const DESIGN_ID = '11111111-2222-3333-4444-555555555555'
const DESIGN = ['agency-front', 'agency-research']
const HOLD_MS = 24 * 3600 * 1000
const calls = []
let script       // what the instance does for each NEW turn id: an answer, a failure, 'hang' or 'running'
let more         // what each continue moves the turn on to
let holds        // turn id -> { at, running, answer }
let drops        // responses lost on the way back, one per turn request, after the instance handled it
let dropContinue // how many continue responses in a row are lost on the way back, after the instance moved the turn on
let ran          // turns the instance actually ran
let present      // agents on the instance
let agentsDown   // GET /api/agents unreadable
let agentsDelay  // GET /api/agents answers after this long
let readBack     // what GET /api/agents/mine/autonomy answers: true / false / 'down' / 'null' / 'bad' / 'hang'
let emailOn      // email_results_to_me on schedule s1
let schedulesDown // GET /api/agents/mine/schedules unreadable
let emailRefused // the email-me request is refused
let emailHang    // the email-me request never answers
let finishEmail  // lets a hanging email-me request answer
let off          // the instance has the assistant off
let agentsBad    // GET /api/agents answers something that is not a list
let jobDone      // the design job is done
let buildMode    // 'report' | 'hang' | 'running'
let buildProblem // name -> problem the builder reports for an agent it created

const failure = (props) => Object.assign(new Error('failed'), { isAxiosError: true }, props)
const NO_RESPONSE = () => failure({ code: 'ERR_NETWORK' })
const TIMEOUT = () => failure({ code: 'ECONNABORTED' })
const BAD_GATEWAY = () => failure({ response: { status: 502, data: '<html>502 Bad Gateway</html>' } })
const GATEWAY_TIMEOUT = () => failure({ response: { status: 504, data: '<html>504 Gateway Time-out</html>' } })
const UNAVAILABLE = () => failure({ response: { status: 503, data: '<html>503</html>' } })
const RUNNING = () => failure({ response: { status: 409, data: { detail: { code: 'turn_running', message: 'Trinity is still answering that message.' } } } })
const CODED_502 = () => failure({ response: { status: 502, data: { detail: { code: 'gateway_interrupted', message: "Trinity didn't finish answering." } } } })
const SERVER_ERROR = () => failure({ response: { status: 500, data: 'Internal Server Error' } })
const NAMED_403 = () => failure({ response: { status: 403, data: { detail: { code: 'not_allowed', message: 'Not for you.' } } } })
const NOT_YET = () => failure({ response: { status: 403, data: { detail: { code: 'terms_required', message: 'Agree to the terms to start.' } } } })
const BUILD_RUNNING = () => failure({ response: { status: 409, data: { detail: { code: 'build_running', message: 'That design is still being built.' } } } })

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      if (off) return { available: false, off: { reason: 'do_not_track', message: 'Off on this instance, for this test.' } }
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/onboarding/first-run') return { first_run: false, seeded_agents: [], own_agent_count: 1 }
    if (url === '/api/enterprise/assistant/turn') {
      const id = body.turn_id
      const held = holds.get(id)
      let out
      if (held && Date.now() - held.at < HOLD_MS) {
        out = held.running ? RUNNING : held.answer
      } else {
        ran += 1
        const next = script.length ? script.shift() : final('Thanks.')
        if (next === 'hang') {
          holds.set(id, { at: Date.now(), running: true })
          return 'hang'
        }
        if (next === 'running') {
          holds.set(id, { at: Date.now(), running: true })
          return NO_RESPONSE
        }
        holds.set(id, { at: Date.now(), answer: next })
        out = next
      }
      const drop = drops.length ? drops.shift() : null
      return drop || out
    }
    if (url === '/api/enterprise/assistant/turn/continue') {
      const held = holds.get(body.turn_id)
      let out
      if (held && Date.now() - held.at < HOLD_MS) out = held.running ? RUNNING : held.answer
      else {
        out = more.length ? more.shift() : final('Ok.')
        if (out === 'running') {
          holds.set(body.turn_id, { at: Date.now(), running: true })
          return NO_RESPONSE
        }
        holds.set(body.turn_id, { at: Date.now(), answer: out })
      }
      if (dropContinue > 0) {
        dropContinue -= 1
        return NO_RESPONSE
      }
      return out
    }
    if (url === `/api/enterprise/assistant/designs/${DESIGN_ID}/build`) {
      if (buildMode === 'hang') return 'hang'
      if (buildMode === 'running') return BUILD_RUNNING
      const rows = DESIGN.map((name) => (present.includes(name)
        ? { name, created: false, files: 0, schedule: null, problem: 'an agent with that name already exists' }
        : { name, created: true, files: 3, schedule: null, problem: buildProblem[name] || '' }))
      present = [...new Set([...present, ...DESIGN])]
      return { design_id: DESIGN_ID, title: 'Agency', built: rows.filter((r) => r.created).length, asked: DESIGN.length, agents: rows }
    }
    if (url === '/api/enterprise/assistant/tools/confirm') return { ok: true, content: 'Deleted.' }
    if (url === '/api/enterprise/assistant/feedback') return {}
    if (url === `/api/enterprise/assistant/jobs/${DESIGN_ID}`) {
      return jobDone ? { status: 'done', steps: 1, steps_done: 1, card: designCard } : { status: 'running', steps: 2, steps_done: 0, doing: 'Designing' }
    }
    if (url === '/api/agents') {
      if (agentsDown) return UNAVAILABLE
      if (agentsBad) return { detail: 'not a list' }
      return [{ name: 'mine', status: 'running' }, ...present.map((name) => ({ name, status: 'running' }))]
    }
    if (url === '/api/agents/mine/autonomy') {
      if (method === 'put') return { autonomy_enabled: body.enabled }
      if (readBack === 'down') return UNAVAILABLE
      if (readBack === 'hang') return 'hang'
      if (readBack === 'null') return null
      if (readBack === 'bad') return { enabled: true }
      return { autonomy_enabled: readBack }
    }
    if (url === '/api/agents/mine/schedules/s1/email-me') {
      if (emailRefused) return NAMED_403
      if (emailHang) return 'email-hang'
      emailOn = true
      return { ok: true }
    }
    if (url === '/api/agents/mine/schedules' && schedulesDown) return UNAVAILABLE
    if (url === '/api/agents/mine/schedules') return [{ id: 's1', name: 'Morning', enabled: true, email_results_to_me: emailOn }]
    if (url === '/api/agents/autonomy-status') return {}
    if (url === '/api/ops/schedules') return { schedules: [{ agent_name: 'mine', id: 's1', name: 'Morning', enabled: true, cron_expression: '0 8 * * *' }] }
    return {}
  }
  const answer = (url, data) => {
    if (typeof data === 'function') throw data()
    if (data === 'hang') return new Promise(() => {})
    if (data === 'email-hang') {
      return new Promise((resolve) => {
        finishEmail = () => {
          emailOn = true
          resolve({ data: { ok: true } })
        }
      })
    }
    if (url === '/api/agents' && agentsDelay) return new Promise((resolve) => setTimeout(() => resolve({ data }), agentsDelay))
    return { data }
  }
  const client = {
    get: vi.fn(async (url) => answer(url, respond('get', url))),
    post: vi.fn(async (url, body) => answer(url, respond('post', url, body))),
    put: vi.fn(async (url, body) => answer(url, respond('put', url, body))),
    delete: vi.fn(async (url) => answer(url, respond('delete', url))),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'
import { useAuthStore } from '@/stores/auth'

const KEEP_KEY = 'trinity-assistant-conversation'
const PRESS_KEY = 'trinity-assistant-press:'
const TURN = '/api/enterprise/assistant/turn'
const CONTINUE = '/api/enterprise/assistant/turn/continue'
const BUILD = `/api/enterprise/assistant/designs/${DESIGN_ID}/build`
const WINDOW_MS = 24 * 3600 * 1000
// How long the panel follows a step still running (trinity-enterprise#1615).
const FOLLOW_MS = 50 * 60000
const BUILD_MS = 10 * 60000
const UNREADABLE = "The page reloaded before this answered and couldn't read whether it took, so it may already have run."
const TOO_LATE = 'Too long has passed to press that choice again safely. Ask what happened before choosing again.'
const OTHER_TAB = 'This was confirmed in another tab, so it may already have run. Check before doing it again.'
const OTHER_TAB_WAITING = "The other tab hasn't had its answer yet. Check again in a moment."
const UNKNOWN = "Couldn't read this instance's agents when the build should have finished, so the result is unknown. Press Check again, or look on the Agents page."
const MESSAGE_LOST = 'Trinity may already have your message. Send it again to get its answer.'
const MESSAGE_TOO_LATE = 'Too long has passed to send that message again safely. Ask what happened before sending it again.'
const NEW_MESSAGE = 'Sending it again counts as a new message.'
const final = (text, cards = []) => ({ status: 'final', conversation_id: 'c1', text, cards, allowance: ALLOWANCE })
const working = (step) => ({ status: 'working', conversation_id: 'c1', activity: ['Reading'], text: '', cards: [], step })
const posts = (url) => calls.filter((c) => c.url === url && c.method === 'post').map((c) => c.body)
const turnIds = () => posts(TURN).map((b) => b.turn_id)
const reads = (url) => calls.filter((c) => c.url === url && c.method === 'get').length
const finish = (id, answer) => holds.set(id, { at: Date.now(), answer })
const CHOICE = { action: 'choice', question: 'Which one first?', options: ['Inbox helper', 'Research scout'] }
const TOOL = { action: 'tool', tool: 'delete_agent', args: { name: 'mine' } }
const EMAIL = { action: 'email-results', agent: 'mine', schedule_id: 's1' }
const designCard = { action: 'build', design_id: DESIGN_ID,
  design: { title: 'Agency', summary: 's', to_do_after: [], agents: DESIGN.map((name) => ({ name, job: 'work', credentials: [], schedule: null, calls: [] })) } }

const mounted = []
// A new tab has its own sessionStorage; a reload keeps the tab's. The panels here share one window, so a
// new tab drops the tab id the panel before it kept there.
async function panel({ sameTab = false } = {}) {
  if (!sameTab) sessionStorage.removeItem('trinity-assistant-tab')
  setActivePinia(createPinia())
  const w = mount(AssistantWidget, { attachTo: document.body, global: { stubs: { HelpChatWidget: { template: '<div />' } } } })
  mounted.push(w)
  await flushPromises()
  await w.get('[data-testid="assistant-launcher"]').trigger('click')
  await flushPromises()
  return w
}
async function reload(w) {
  w.unmount()
  mounted.splice(mounted.indexOf(w), 1)
  return panel({ sameTab: true })
}
async function say(w, text) {
  await w.get('[data-testid="assistant-input"]').setValue(text)
  await w.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
  await flushPromises()
}
const card = (w, words) => w.findAll('[data-testid="assistant-card"], [data-testid="assistant-choice"]').find((c) => c.text().includes(words))
const button = (c, words) => c?.findAll('button').find((b) => b.text() === words)
const click = async (c, words) => {
  await button(c, words).trigger('click')
  await flushPromises()
}
const confirmTool = async (c) => {
  await c.findAll('button').find((b) => !['Not now', 'Details'].includes(b.text())).trigger('click')
  await flushPromises()
}
const sendAgain = (w) => w.find('[data-testid="assistant-send-again"]')
const check = (c) => c?.find('[data-testid="assistant-card-check"]')
const heading = (c) => c.find('p').text()
// The person's lines in the store of the panel mounted last.
const bubbles = (text) => useAssistantStore().messages.filter((m) => m.role === 'user' && m.content === text).length
const seed = (messages) => localStorage.setItem(KEEP_KEY, JSON.stringify({ at: Date.now(), conversationId: 'c1', since: null, messages }))

beforeEach(() => {
  vi.useFakeTimers()
  localStorage.clear()
  sessionStorage.clear()
  calls.length = 0
  script = []; more = []; holds = new Map(); drops = []; dropContinue = 0; ran = 0
  present = []; agentsDown = false; agentsDelay = 0; readBack = true; emailOn = false; schedulesDown = false; emailRefused = false; emailHang = false; finishEmail = null; off = false; agentsBad = false; jobDone = false; buildMode = 'report'; buildProblem = {}
})
afterEach(() => {
  while (mounted.length) mounted.pop().unmount()
  vi.useRealTimers()
  vi.restoreAllMocks()
  delete navigator.locks
})

describe('(a) a change card whose read-back is unreadable after a reload', () => {
  const runningAutonomy = () => seed([
    { id: 'm1', role: 'user', content: 'turn autonomy on' },
    { id: 'm2', role: 'assistant', content: 'Here.', cards: [
      { id: 'm3', card: { action: 'autonomy-on', agent: 'mine' }, label: 'Switch Autonomy on for mine', note: 'Runs as you.', state: 'running', reason: '' },
    ] },
  ])

  it.each([
    ['the read fails (503)', 'down'],
    ['the read answers nothing', 'null'],
    ['the read answers something else', 'bad'],
  ])('%s: may already have run, with Check again, not the same question', async (_, shape) => {
    runningAutonomy()
    readBack = shape
    const w = await panel()
    const c = card(w, 'Switch Autonomy on for mine')
    expect(button(c, 'Confirm')).toBeUndefined()
    expect(button(c, 'Not now')).toBeUndefined()
    expect(c.text()).toContain(`Not sure it all worked. ${UNREADABLE}`)
    expect(check(c).exists()).toBe(true)
    expect(calls.filter((x) => x.method === 'put')).toHaveLength(0)
  })

  it('Check again: still unreadable reads once more and stays; then taken reads as made before the reload', async () => {
    runningAutonomy()
    readBack = 'down'
    const w = await panel()
    const before = reads('/api/agents/mine/autonomy')
    await check(card(w, 'Switch Autonomy on for mine')).trigger('click')
    await flushPromises()
    expect(reads('/api/agents/mine/autonomy')).toBe(before + 1)
    expect(card(w, 'Switch Autonomy on for mine').text()).toContain(UNREADABLE)
    readBack = true
    await check(card(w, 'Switch Autonomy on for mine')).trigger('click')
    await flushPromises()
    const c = card(w, 'Switch Autonomy on for mine')
    expect(c.text()).toContain('Done. It was made before the page reloaded.')
    expect(check(c).exists()).toBe(false)
    expect(calls.filter((x) => x.method === 'put')).toHaveLength(0)
  })

  it('Check again: readable and not taken asks again', async () => {
    runningAutonomy()
    readBack = 'down'
    const w = await panel()
    readBack = false
    await check(card(w, 'Switch Autonomy on for mine')).trigger('click')
    await flushPromises()
    expect(button(card(w, 'Switch Autonomy on for mine'), 'Confirm')).toBeDefined()
  })

  it('a check the reload cut short: the card comes back unsure with its button, not mid-check', async () => {
    runningAutonomy()
    readBack = 'down'
    let w = await panel()
    readBack = 'hang'
    await check(card(w, 'Switch Autonomy on for mine')).trigger('click')
    await flushPromises()
    expect(check(card(w, 'Switch Autonomy on for mine')).attributes('disabled')).toBeDefined()
    readBack = 'down'
    w = await reload(w)
    const c = card(w, 'Switch Autonomy on for mine')
    expect(c.text()).toContain(UNREADABLE)
    expect(check(c).attributes('disabled')).toBeUndefined()
  })

  it('Check again reads nothing while the assistant is off', async () => {
    runningAutonomy()
    readBack = 'down'
    await panel()
    off = true
    const store = useAssistantStore()
    await store.loadStatus()
    const m = store.messages.find((x) => x.cards?.length)
    const before = reads('/api/agents/mine/autonomy')
    await store.checkAgain(m.id, m.cards[0].id, { path: '/' })
    await flushPromises()
    expect(reads('/api/agents/mine/autonomy')).toBe(before)
    expect(m.cards[0].state).toBe('unsure')
  })

  it('a feedback card a reload interrupted stays may-have-run, with nothing to press (pin)', async () => {
    seed([{ id: 'm2', role: 'assistant', content: 'Here.', cards: [
      { id: 'm3', card: { action: 'feedback', kind: 'idea', summary: 'Dark mode', details: '' }, label: 'Send this to the Trinity team', note: '', state: 'running', reason: '' },
    ] }])
    const w = await panel()
    const c = card(w, 'Send this to the Trinity team')
    expect(c.text()).toContain('The page reloaded before this answered, so it may have run.')
    expect(c.findAll('button')).toHaveLength(0)
  })
})

describe('(b) the same card pressed in two tabs', () => {
  const offerInTwoTabs = async (cards = [CHOICE]) => {
    const a = await panel()
    script = [final('Pick one.', cards)]
    await say(a, 'what first?')
    const b = await panel()          // a second tab: the same kept conversation
    return { a, b, offer: posts(TURN)[0].turn_id }
  }

  it('the same option in both tabs is one press: one id, one run, and the second tab shows its answer', async () => {
    const { a, b } = await offerInTwoTabs()
    script = [final('Building the inbox helper.')]
    await click(card(a, 'Which one first?'), 'Inbox helper')
    await click(card(b, 'Which one first?'), 'Inbox helper')
    const pressIds = turnIds().slice(1)
    expect(pressIds).toHaveLength(2)
    expect(new Set(pressIds).size).toBe(1)
    expect(ran).toBe(2)               // the offer, and the press
    expect(b.text()).toContain('Building the inbox helper.')
  })

  it('another option in the second tab sends the first press as it was', async () => {
    const { a, b } = await offerInTwoTabs()
    script = [final('Building the inbox helper.')]
    await click(card(a, 'Which one first?'), 'Inbox helper')
    await click(card(b, 'Which one first?'), 'Research scout')
    const [first, second] = posts(TURN).slice(1)
    expect(second).toMatchObject({ turn_id: first.turn_id, message: 'Inbox helper' })
    expect(button(card(b, 'Which one first?'), 'Inbox helper').attributes('aria-pressed')).toBe('true')
    expect(ran).toBe(2)
  })

  it.each([
    ['answered', async () => {}],
    ['lost and left alone', async () => { drops = [BAD_GATEWAY] }],
  ])('a press older than its window (%s) is not sent from the second tab', async (_, arrange) => {
    const { a, b } = await offerInTwoTabs()
    await arrange()
    await click(card(a, 'Which one first?'), 'Inbox helper')
    const sent = posts(TURN).length
    vi.setSystemTime(Date.now() + WINDOW_MS + 60000)
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(posts(TURN)).toHaveLength(sent)
    expect(b.text()).toContain(TOO_LATE)
  })

  it('one press lost in both tabs closes in each when its window ends (each tab keeps its own timer)', async () => {
    const { a, b } = await offerInTwoTabs()
    drops = [BAD_GATEWAY, BAD_GATEWAY]
    await click(card(a, 'Which one first?'), 'Inbox helper')
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(new Set(turnIds().slice(1)).size).toBe(1)
    for (const w of [a, b]) expect(button(card(w, 'Which one first?'), 'Inbox helper').attributes('disabled')).toBeUndefined()
    await vi.advanceTimersByTimeAsync(WINDOW_MS + 1000)
    await flushPromises()
    for (const w of [a, b]) {
      expect(button(card(w, 'Which one first?'), 'Inbox helper').attributes('disabled')).toBeDefined()
      expect(w.text()).toContain(TOO_LATE)
    }
  })

  it('a press the first tab closed by writing instead is not sent from the second tab', async () => {
    const { a, b } = await offerInTwoTabs()
    drops = [BAD_GATEWAY]
    await click(card(a, 'Which one first?'), 'Inbox helper')
    await say(a, 'never mind')
    const sent = posts(TURN).length
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(posts(TURN)).toHaveLength(sent)
    expect(b.text()).toContain(TOO_LATE)
  })

  it('a claim waits for the other tab holding the press lock, then takes what it wrote', async () => {
    const { b, offer } = await offerInTwoTabs()
    const names = []
    navigator.locks = {
      request: async (name, cb) => {
        names.push(name)
        // Another tab held this lock and pressed while this one waited.
        localStorage.setItem(`${PRESS_KEY}${offer}:0`, JSON.stringify({ kind: 'choice', id: 'other-tab-press-0001', shown: 'Research scout',
          message: 'Research scout', conversationId: 'c1', pressedAt: Date.now(), answered: false, closed: false, picks: { 0: 'Research scout' } }))
        return cb()
      },
    }
    script = [final('Scouting.')]
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(names).toEqual([`${PRESS_KEY}${offer}:0`])
    expect(posts(TURN).at(-1)).toMatchObject({ turn_id: 'other-tab-press-0001', message: 'Research scout' })
  })

  it('storage refused for presses: one tab presses and presses again exactly as before', async () => {
    const setItem = Storage.prototype.setItem
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (key, value) {
      if (String(key).startsWith(PRESS_KEY)) throw new Error('QuotaExceededError')
      return setItem.call(this, key, value)
    })
    const a = await panel()
    script = [final('Pick one.', [CHOICE])]
    await say(a, 'what first?')
    drops = [BAD_GATEWAY]
    await click(card(a, 'Which one first?'), 'Inbox helper')
    await click(card(a, 'Which one first?'), 'Inbox helper')
    const [first, again] = posts(TURN).slice(1)
    expect(again.turn_id).toBe(first.turn_id)
    expect(a.text()).toContain('Thanks.')
  })

  it('a reply kept by an older version (no turn id) presses in each tab as before, with no error', async () => {
    seed([
      { id: 'm1', role: 'user', content: 'what first?' },
      { id: 'm2', role: 'assistant', content: 'Pick one.', cards: [{ id: 'm3', card: CHOICE, label: '', note: '', state: 'open', reason: '', picked: '' }] },
    ])
    const a = await panel()
    const b = await panel()
    await click(card(a, 'Which one first?'), 'Inbox helper')
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(posts(TURN)).toHaveLength(2)
    expect(a.text()).toContain('Thanks.')
    expect(b.text()).toContain('Thanks.')
  })

  it('a Build built from the first tab is read back in the second, never built again', async () => {
    const { a, b } = await offerInTwoTabs([designCard])
    await click(card(a, 'Build "Agency"'), 'Build')
    expect(posts(BUILD)).toHaveLength(1)
    await click(card(b, 'Build "Agency"'), 'Build')
    expect(posts(BUILD)).toHaveLength(1)
    const c = card(b, 'Build "Agency"')
    expect(heading(c)).toBe('Created')
    expect(c.text()).toContain('It was already built. On this instance: agency-front, agency-research.')
  })

  it('a Build pressed in the second tab while the first one builds, part of it there: followed, never an outcome', async () => {
    const { a, b } = await offerInTwoTabs([designCard])
    buildMode = 'hang'
    await click(card(a, 'Build "Agency"'), 'Build')
    present = ['agency-front']
    buildMode = 'running'
    await click(card(b, 'Build "Agency"'), 'Build')
    const c = card(b, 'Build "Agency"')
    expect(heading(c)).toBe('Creating')
    expect(c.text()).not.toMatch(/Couldn't create|Partly created|Created/)
    await vi.advanceTimersByTimeAsync(6000)
    expect(card(b, 'Build "Agency"').text()).toContain('1 of 2 created')
  })

  it('a change that cannot be undone, confirmed in the first tab, is not run again from the second', async () => {
    const { a, b } = await offerInTwoTabs([TOOL])
    await confirmTool(card(a, 'Delete'))
    await confirmTool(card(b, 'Delete'))
    expect(posts('/api/enterprise/assistant/tools/confirm')).toHaveLength(1)
    const c = card(b, 'Delete')
    expect(c.text()).toContain(`Not sure it all worked. ${OTHER_TAB}`)
    expect(check(c).exists()).toBe(false)
  })

  it('emailed results confirmed in the first tab mail once; the second tab can check, and reads it as made', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    await click(card(a, 'Email each result'), 'Email it to me')
    await click(card(b, 'Email each result'), 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
    expect(card(b, 'Email each result').text()).toContain(OTHER_TAB)
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    expect(card(b, 'Email each result').text()).toContain('Done. It was made in another tab.')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
  })

  it('emailed results still being made in the first tab: the second tab cannot send them, and reads them once they are made', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    emailHang = true
    await click(card(a, 'Email each result'), 'Email it to me')
    await click(card(b, 'Email each result'), 'Email it to me')
    expect(card(b, 'Email each result').text()).toContain(OTHER_TAB)
    expect(card(b, 'Email each result').text()).not.toContain(OTHER_TAB_WAITING)
    const before = reads('/api/agents/mine/schedules')
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    expect(button(card(b, 'Email each result'), 'Email it to me')).toBeUndefined()   // not asked again while it runs there
    expect(card(b, 'Email each result').text()).toContain(OTHER_TAB)
    // Nothing read and nothing sent, and the press says why nothing happened.
    expect(card(b, 'Email each result').text()).toContain(OTHER_TAB_WAITING)
    expect(reads('/api/agents/mine/schedules')).toBe(before)
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
    finishEmail()
    await flushPromises()
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    expect(card(b, 'Email each result').text()).toContain('Done. It was made in another tab.')
    expect(card(b, 'Email each result').text()).not.toContain(OTHER_TAB_WAITING)
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
  })

  it('the other tab answered but its change still cannot be read: Check again reads, and no longer says the other tab is waiting', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    emailHang = true
    await click(card(a, 'Email each result'), 'Email it to me')
    await click(card(b, 'Email each result'), 'Email it to me')
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    expect(card(b, 'Email each result').text()).toContain(OTHER_TAB_WAITING)
    finishEmail()
    await flushPromises()
    schedulesDown = true
    const before = reads('/api/agents/mine/schedules')
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    expect(reads('/api/agents/mine/schedules')).toBe(before + 1)
    const c = card(b, 'Email each result')
    expect(c.text()).toContain(OTHER_TAB)
    expect(c.text()).not.toContain(OTHER_TAB_WAITING)
    expect(check(c).exists()).toBe(true)
  })

  it('a reload of the second tab does not bring back the line about the other tab waiting', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    emailHang = true
    await click(card(a, 'Email each result'), 'Email it to me')
    await click(card(b, 'Email each result'), 'Email it to me')
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    expect(card(b, 'Email each result').text()).toContain(OTHER_TAB_WAITING)
    const r = await reload(b)
    const c = card(r, 'Email each result')
    expect(c.text()).toContain(OTHER_TAB)
    expect(c.text()).not.toContain(OTHER_TAB_WAITING)
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
  })

  it('a tab opened while the first tab still makes the change cannot send it again', async () => {
    const a = await panel()
    script = [final('Shall I?', [EMAIL])]
    await say(a, 'email me')
    emailHang = true
    await click(card(a, 'Email each result'), 'Email it to me')
    const c = await panel()                        // restores the card the first tab is still making
    const cc = card(c, 'Email each result')
    if (button(cc, 'Email it to me')) await click(cc, 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
    expect(button(card(c, 'Email each result'), 'Email it to me')).toBeUndefined()
  })

  it('a change still unanswered in the first tab after the longest a request may run: Check again reads it, and asks again', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    emailHang = true
    await click(card(a, 'Email each result'), 'Email it to me')
    await click(card(b, 'Email each result'), 'Email it to me')
    vi.setSystemTime(Date.now() + 261000)
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    expect(button(card(b, 'Email each result'), 'Email it to me')).toBeDefined()
  })

  it('feedback sent from the first tab is not sent again from the second', async () => {
    const FEEDBACK = { action: 'feedback', kind: 'idea', summary: 'Dark mode', details: '' }
    const { a, b } = await offerInTwoTabs([FEEDBACK])
    await confirmTool(card(a, 'Trinity team'))
    await confirmTool(card(b, 'Trinity team'))
    expect(posts('/api/enterprise/assistant/feedback')).toHaveLength(1)
    expect(card(b, 'Trinity team').text()).toContain(OTHER_TAB)
  })

  it('a press adopted from the first tab keeps the first press\'s window: pressed again after it, nothing is sent', async () => {
    const { a, b } = await offerInTwoTabs()
    drops = [BAD_GATEWAY]
    await click(card(a, 'Which one first?'), 'Inbox helper')
    vi.setSystemTime(Date.now() + WINDOW_MS / 2)
    drops = [BAD_GATEWAY]
    await click(card(b, 'Which one first?'), 'Inbox helper')
    const sent = posts(TURN).length
    vi.setSystemTime(Date.now() + WINDOW_MS / 2 + 60000)    // past the first press's window, inside one counted from the second tab's own press
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(posts(TURN)).toHaveLength(sent)
    expect(b.text()).toContain(TOO_LATE)
  })

  it('a change this tab confirmed, asked again after a reload because it did not take, runs when confirmed again', async () => {
    let w = await panel()
    script = [final('Shall I?', [EMAIL])]
    await say(w, 'email me')
    emailHang = true
    await click(card(w, 'Email each result'), 'Email it to me')
    emailHang = false
    w = await reload(w)                             // the same tab: its own press, not another tab's
    await click(card(w, 'Email each result'), 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(2)
    expect(card(w, 'Email each result').text()).not.toContain(OTHER_TAB)
  })

  it('a duplicated tab (its sessionStorage copied) does not run a change that cannot be undone again', async () => {
    const a = await panel()
    script = [final('Shall I?', [TOOL])]
    await say(a, 'delete mine')
    const b = await panel({ sameTab: true })        // "Duplicate tab": the same tab id
    await confirmTool(card(a, 'Delete'))
    await confirmTool(card(b, 'Delete'))
    expect(posts('/api/enterprise/assistant/tools/confirm')).toHaveLength(1)
    expect(card(b, 'Delete').text()).toContain(OTHER_TAB)
  })

  it('a duplicated tab does not send emailed results the first tab is still sending', async () => {
    const a = await panel()
    script = [final('Shall I?', [EMAIL])]
    await say(a, 'email me')
    const b = await panel({ sameTab: true })
    emailHang = true
    await click(card(a, 'Email each result'), 'Email it to me')
    await click(card(b, 'Email each result'), 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
    expect(card(b, 'Email each result').text()).toContain(OTHER_TAB)
  })

  it('a "Not now" in the first tab claims nothing: the second tab confirms it as usual (pin)', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    await click(card(a, 'Email each result'), 'Not now')
    await click(card(b, 'Email each result'), 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
  })

  it('a change confirmed in the first tab that did not take: Check again asks again, and that confirm runs it', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    emailRefused = true
    await click(card(a, 'Email each result'), 'Email it to me')
    emailRefused = false
    await click(card(b, 'Email each result'), 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(1)
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    await click(card(b, 'Email each result'), 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(2)
    expect(card(b, 'Email each result').text()).toContain('Done.')
  })

  it('a press that did not take is taken over inside the lock, never written outside it', async () => {
    const { a, b } = await offerInTwoTabs([EMAIL])
    emailRefused = true
    await click(card(a, 'Email each result'), 'Email it to me')
    emailRefused = false
    await click(card(b, 'Email each result'), 'Email it to me')
    await check(card(b, 'Email each result')).trigger('click')
    await flushPromises()
    let held = false
    const outside = []
    navigator.locks = { request: async (name, cb) => { held = true; try { return await cb() } finally { held = false } } }
    const set = Storage.prototype.setItem
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (k, v) {
      if (String(k).startsWith(PRESS_KEY) && !held && JSON.parse(v).settled === false) outside.push(k)   // a claim, not its answer
      return set.call(this, k, v)
    })
    await click(card(b, 'Email each result'), 'Email it to me')
    expect(posts('/api/agents/mine/schedules/s1/email-me')).toHaveLength(2)
    expect(outside).toEqual([])
  })

  it('a press adopted while the first tab\'s step still runs: the second tab follows that step and shows its answer, run once', async () => {
    const { a, b } = await offerInTwoTabs()
    script = ['hang']                                     // the first tab's request never answers; the instance runs it
    await click(card(a, 'Which one first?'), 'Inbox helper')
    const id = posts(TURN).at(-1).turn_id
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(posts(TURN).at(-1).turn_id).toBe(id)
    expect(useAssistantStore().activity).toBe('Still working on it')
    finish(id, final('Building the inbox helper.'))
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()
    expect(b.text()).toContain('Building the inbox helper.')
    expect(ran).toBe(2)                                   // the offer, and the press
    expect(new Set(turnIds().slice(1)).size).toBe(1)
  })

  it('a press adopted after the first tab moved on to a continue: the second tab asks for that continue by its id, never runs a step again', async () => {
    const { a, b } = await offerInTwoTabs()
    script = [working(0)]
    more = ['running']                                    // the first tab's continue runs on the instance; its answer does not come back
    await click(card(a, 'Which one first?'), 'Inbox helper')
    await vi.advanceTimersByTimeAsync(2000)
    const step = posts(CONTINUE).at(-1)
    const turns = posts(TURN).length
    await click(card(b, 'Which one first?'), 'Inbox helper')
    expect(posts(TURN)).toHaveLength(turns)               // the message is not sent from the second tab
    expect(posts(CONTINUE).at(-1)).toEqual(step)
    finish(step.turn_id, final('Building the inbox helper.'))
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()
    expect(b.text()).toContain('Building the inbox helper.')
    expect(new Set(posts(CONTINUE).map((x) => x.turn_id)).size).toBe(1)
    expect(ran).toBe(2)                                   // the offer, and the press
  })

  it('a Build the first tab\'s press was refused for (every name already there) is refused in the second too, never read as built', async () => {
    const { a, b } = await offerInTwoTabs([designCard])
    present = [...DESIGN]                                 // agents of these names were there before any build
    await click(card(a, 'Build "Agency"'), 'Build')
    expect(heading(card(a, 'Build "Agency"'))).toBe("Couldn't create")
    await click(card(b, 'Build "Agency"'), 'Build')
    const c = card(b, 'Build "Agency"')
    expect(heading(c)).toBe("Couldn't create")
    expect(c.text()).not.toContain('It was already built')
  })
})

describe('(c) a Build offered again at its 10-minute deadline', () => {
  const pressThenReload = async () => {
    let w = await panel()
    script = [final('Here is the design.', [designCard])]
    await say(w, 'build the agency')
    buildMode = 'hang'
    await click(card(w, 'Build "Agency"'), 'Build')
    w = await reload(w)               // the reload caught the build: followed
    return w
  }

  it('pressed again after the build finished: read back as built, no second build request', async () => {
    const w = await pressThenReload()
    await vi.advanceTimersByTimeAsync(BUILD_MS + 6000)     // nothing there for the whole window: Build offered again
    expect(button(card(w, 'Build "Agency"'), 'Build')).toBeDefined()
    present = [...DESIGN]                                    // the build finished after the deadline
    buildMode = 'report'
    await click(card(w, 'Build "Agency"'), 'Build')
    const c = card(w, 'Build "Agency"')
    expect(posts(BUILD)).toHaveLength(1)
    expect(heading(c)).toBe('Created')
    expect(c.text()).toContain('It was already built. On this instance: agency-front, agency-research.')
    expect(posts(TURN).at(-1).message).toContain('It was already built.')
  })

  it('pressed again with part of it there: the build runs for the rest and reads what is on the instance, never "Couldn\'t create"', async () => {
    const w = await pressThenReload()
    await vi.advanceTimersByTimeAsync(BUILD_MS + 6000)
    present = ['agency-front']
    buildMode = 'report'
    await click(card(w, 'Build "Agency"'), 'Build')
    const c = card(w, 'Build "Agency"')
    expect(posts(BUILD)).toHaveLength(2)
    expect(heading(c)).toBe('Created')
    expect(c.text()).toContain('On this instance now: agency-front, agency-research.')
  })

  it('the problems a build reports for an agent it created this time are kept', async () => {
    const w = await pressThenReload()
    await vi.advanceTimersByTimeAsync(BUILD_MS + 6000)
    present = ['agency-front']
    buildMode = 'report'
    buildProblem = { 'agency-research': 'its files could not be written' }
    await click(card(w, 'Build "Agency"'), 'Build')
    const c = card(w, 'Build "Agency"')
    expect(heading(c)).toBe('Partly created')
    expect(c.text()).toContain('On this instance now: agency-front, agency-research.')
    expect(c.text()).toContain('agency-research: its files could not be written')
  })

  it('an agent list unreadable at the deadline: result unknown with Check again, never Build', async () => {
    const w = await pressThenReload()
    agentsDown = true
    await vi.advanceTimersByTimeAsync(BUILD_MS + 6000)
    let c = card(w, 'Build "Agency"')
    expect(button(c, 'Build')).toBeUndefined()
    expect(heading(c)).toBe('Result unknown')
    expect(c.text()).toContain(UNKNOWN)
    const before = reads('/api/agents')
    await check(c).trigger('click')
    await flushPromises()
    expect(reads('/api/agents')).toBe(before + 1)
    expect(heading(card(w, 'Build "Agency"'))).toBe('Result unknown')
    agentsDown = false
    present = [...DESIGN]
    await check(card(w, 'Build "Agency"')).trigger('click')
    await flushPromises()
    c = card(w, 'Build "Agency"')
    expect(heading(c)).toBe('Created')
    expect(c.text()).toContain('On this instance: agency-front, agency-research.')
    expect(posts(BUILD)).toHaveLength(1)
  })

  it('Check again with none of it there offers Build again', async () => {
    const w = await pressThenReload()
    agentsDown = true
    await vi.advanceTimersByTimeAsync(BUILD_MS + 6000)
    agentsDown = false
    await check(card(w, 'Build "Agency"')).trigger('click')
    await flushPromises()
    expect(button(card(w, 'Build "Agency"'), 'Build')).toBeDefined()
  })

  it('part of it seen, then unreadable until the deadline: unknown, naming what was last seen', async () => {
    const w = await pressThenReload()
    present = ['agency-front']
    await vi.advanceTimersByTimeAsync(6000)
    agentsDown = true
    await vi.advanceTimersByTimeAsync(BUILD_MS)
    const c = card(w, 'Build "Agency"')
    expect(heading(c)).toBe('Result unknown')
    expect(c.text()).toContain(`${UNKNOWN} Last seen on this instance: agency-front.`)
  })

  it('an agent list that is not a list at the deadline is unreadable: result unknown, never Build', async () => {
    const w = await pressThenReload()
    agentsBad = true
    await vi.advanceTimersByTimeAsync(BUILD_MS + 6000)
    const c = card(w, 'Build "Agency"')
    expect(button(c, 'Build')).toBeUndefined()
    expect(heading(c)).toBe('Result unknown')
  })

  it('pressed again with none of it there and built in full: the build\'s own report is told, not a read-back', async () => {
    const w = await pressThenReload()
    await vi.advanceTimersByTimeAsync(BUILD_MS + 6000)
    buildMode = 'report'
    await click(card(w, 'Build "Agency"'), 'Build')
    expect(posts(BUILD)).toHaveLength(2)
    expect(heading(card(w, 'Build "Agency"'))).toBe('Created')
    expect(posts(TURN).at(-1).message).toContain('Built agency-front (3 files), agency-research (3 files).')
  })

  it('a first press whose agent names already exist is refused as before (pin)', async () => {
    const w = await panel()
    script = [final('Here is the design.', [designCard])]
    await say(w, 'build the agency')
    present = [...DESIGN]
    await click(card(w, 'Build "Agency"'), 'Build')
    expect(heading(card(w, 'Build "Agency"'))).toBe("Couldn't create")
  })
})

describe('(d) a message whose answer was lost', () => {
  it.each([
    ['a proxy error (bare 502)', () => { drops = [BAD_GATEWAY] }, 0, 'Trinity answered with an error (error 502) instead of a reply.'],
    ['a proxy timeout (504)', () => { drops = [GATEWAY_TIMEOUT] }, 0, 'Trinity took too long to answer (error 504), so the answer was lost on the way.'],
    ['a browser timeout', () => { drops = [TIMEOUT] }, 0, "The assistant didn't answer within 4 minutes, so this panel stopped waiting."],
    ['no response after the automatic re-sends', () => { drops = Array.from({ length: 6 }, () => NO_RESPONSE) }, 31000, 'The connection dropped before the answer arrived.'],
  ])('%s: says why, then Send again re-sends it under its turn id, and the instance runs it once', async (_, arrange, wait, cause) => {
    const w = await panel()
    arrange()
    await say(w, 'how many agents do I have?')
    await vi.advanceTimersByTimeAsync(wait)
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(true)
    // The known cause stays beside Send again; no advice that would send a new turn or contradict it.
    expect(useAssistantStore().sendError).toBe(`${cause} ${MESSAGE_LOST}`)
    expect(useAssistantStore().sendError).not.toMatch(/try again|before sending that again|check your connection|ask what it did/i)
    expect(w.text()).not.toContain(NEW_MESSAGE)
    const id = posts(TURN)[0].turn_id
    finish(id, final('You have one agent.'))
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(new Set(turnIds()).size).toBe(1)
    expect(posts(TURN).at(-1)).toMatchObject({ turn_id: id, message: 'how many agents do I have?', counted: true })
    expect(ran).toBe(1)
    expect(w.text()).toContain('You have one agent.')
    expect(sendAgain(w).exists()).toBe(false)
    expect(bubbles('how many agents do I have?')).toBe(1)
  })

  it('the offer ends with its window, said so', async () => {
    const w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    await vi.advanceTimersByTimeAsync(WINDOW_MS - 1000)
    expect(sendAgain(w).exists()).toBe(true)
    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(false)
    expect(w.text()).toContain(MESSAGE_TOO_LATE)
  })

  it('Send again after the window, when the window timer never fired, sends nothing and closes', async () => {
    const w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    const sent = posts(TURN).length
    vi.setSystemTime(Date.now() + WINDOW_MS + 1000)
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(posts(TURN)).toHaveLength(sent)
    expect(sendAgain(w).exists()).toBe(false)
    expect(w.text()).toContain(MESSAGE_TOO_LATE)
  })

  it('a re-send still running when the window ends stops there: closed, said so, nothing more sent', async () => {
    const w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    const id = posts(TURN)[0].turn_id
    holds.set(id, { at: Date.now(), running: true })      // the instance still runs it
    vi.setSystemTime(Date.now() + WINDOW_MS - 2000)
    holds.set(id, { at: Date.now(), running: true })
    await sendAgain(w).trigger('click')
    await vi.advanceTimersByTimeAsync(8000)
    await flushPromises()
    expect(posts(TURN)).toHaveLength(2)                   // the re-send, and no poll after the window
    expect(sendAgain(w).exists()).toBe(false)
    expect(w.text()).toContain(MESSAGE_TOO_LATE)
  })

  it('a reload while it was being answered: the step is asked for again by its id, shown once, run once', async () => {
    let w = await panel()
    script = ['hang']
    await say(w, 'hello there')
    const id = posts(TURN)[0].turn_id
    w = await reload(w)
    expect(posts(TURN).at(-1).turn_id).toBe(id)           // picked up on the reload (ent#1615)
    finish(id, final('Hi.'))
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()
    expect(w.text()).toContain('Hi.')
    expect(bubbles('hello there')).toBe(1)
    expect(ran).toBe(1)
    expect(sendAgain(w).exists()).toBe(false)
  })

  it('a reload while it was being answered, lost again on the reload: offered with its id', async () => {
    let w = await panel()
    script = ['hang']
    await say(w, 'hello there')
    const id = posts(TURN)[0].turn_id
    holds.set(id, { at: Date.now(), answer: final('Hi.') })
    drops = [BAD_GATEWAY]
    w = await reload(w)
    expect(sendAgain(w).exists()).toBe(true)
    expect(w.text()).toContain(`Trinity answered with an error (error 502) instead of a reply. ${MESSAGE_LOST}`)
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(posts(TURN).at(-1).turn_id).toBe(id)
    expect(w.text()).toContain('Hi.')
    expect(bubbles('hello there')).toBe(1)
    expect(ran).toBe(1)
  })

  it('a reload once the window has passed: closed, said so, nothing sent', async () => {
    let w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    const sent = posts(TURN).length
    vi.setSystemTime(Date.now() + WINDOW_MS / 2)
    useAssistantStore().keep()                            // something else in the conversation was kept later on
    w.unmount()
    mounted.splice(mounted.indexOf(w), 1)
    vi.setSystemTime(Date.now() + WINDOW_MS / 2 + 60000)
    w = await panel({ sameTab: true })
    expect(sendAgain(w).exists()).toBe(false)
    expect(w.text()).toContain(MESSAGE_TOO_LATE)
    expect(posts(TURN)).toHaveLength(sent)
  })

  it('sent again and lost again: still offered, also after a reload', async () => {
    let w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    drops = [BAD_GATEWAY]
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(true)
    w = await reload(w)
    expect(sendAgain(w).exists()).toBe(true)
  })

  it('a kept message is offered from its record alone, never from a stale flag', async () => {
    const record = (over) => ({ id: `turn-${Math.random().toString(36).slice(2, 10)}`, at: Date.now(), step: null, closed: false, ...over })
    const step = { path: '/turn', body: { turn_id: 'turn-kept', conversation_id: 'c1', message: 'x' }, at: Date.now() }
    seed([
      { id: 'm1', role: 'user', content: 'closed one', lost: true, record: record({ closed: true, step }) },
      { id: 'm2', role: 'user', content: 'no step kept', lost: true, record: record() },
    ])
    const w = await panel()
    expect(sendAgain(w).exists()).toBe(false)
  })

  it('an offer closed by a new message stays closed after a reload', async () => {
    let w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    await say(w, 'something else')
    w = await reload(w)
    expect(sendAgain(w).exists()).toBe(false)
  })

  it('a lost "yes" sent again stays that message, even with a design now waiting for its Build button', async () => {
    const w = await panel()
    script = [final('Designing it.', [{ action: 'job', job_id: DESIGN_ID, title: 'Agency' }])]
    await say(w, 'design me an agency')
    drops = [BAD_GATEWAY]
    await say(w, 'yes')                             // nothing waits for Build yet: a message, recorded
    const id = posts(TURN).at(-1).turn_id
    jobDone = true
    await vi.advanceTimersByTimeAsync(5000)          // the design is ready: its Build button waits
    await flushPromises()
    expect(button(card(w, 'Build "Agency"'), 'Build')).toBeDefined()
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(posts(TURN).at(-1).turn_id).toBe(id)
    expect(posts(BUILD)).toHaveLength(0)
  })

  it('a message still running when the panel stopped following it is not offered again: it keeps the still-working words (ent#1615)', async () => {
    const w = await panel()
    script = ['running']
    await say(w, 'hello there')
    await vi.advanceTimersByTimeAsync(FOLLOW_MS + 60000)
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(false)
    expect(useAssistantStore().sendError).toBe('Trinity is still working on that message, and this panel stopped waiting for it. '
      + `Wait a minute, then ask what it did. ${NEW_MESSAGE}`)
    expect(w.text()).not.toContain(MESSAGE_LOST)
  })

  it('sent again and then still running when the panel stopped following it: the offer goes, with the still-working words (ent#1615)', async () => {
    const w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    const id = posts(TURN)[0].turn_id
    holds.set(id, { at: Date.now(), running: true })      // the instance is still on it
    await sendAgain(w).trigger('click')
    await vi.advanceTimersByTimeAsync(FOLLOW_MS + 60000)
    await flushPromises()
    expect(new Set(turnIds())).toEqual(new Set([id]))
    expect(sendAgain(w).exists()).toBe(false)
    expect(useAssistantStore().sendError).toBe('Trinity is still working on that message, and this panel stopped waiting for it. '
      + `Wait a minute, then ask what it did. ${NEW_MESSAGE}`)
  })

  it('a note still running when no Send again is on screen keeps the full still-working words', async () => {
    const w = await panel()
    script = [final('Shall I?', [TOOL])]
    await say(w, 'delete mine')
    script = ['running']
    await click(card(w, 'Delete'), 'Not now')
    await vi.advanceTimersByTimeAsync(FOLLOW_MS + 60000)
    await flushPromises()
    expect(useAssistantStore().sendError).toBe('Trinity is still working on that message, and this panel stopped waiting for it. '
      + `Wait a minute, then ask what it did. ${NEW_MESSAGE}`)
  })

  it('writing a new message closes the offer; the new one has its own id and only its own words', async () => {
    const w = await panel()
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    expect(sendAgain(w).exists()).toBe(true)
    await say(w, 'something else')
    expect(sendAgain(w).exists()).toBe(false)
    const [first, second] = posts(TURN)
    expect(second.turn_id).not.toBe(first.turn_id)
    expect(second.message).toBe('something else')
  })

  it('a note the page writes meanwhile leaves the offer, and its own error never calls a re-send a new message', async () => {
    const w = await panel()
    script = [final('Shall I?', [TOOL])]
    await say(w, 'delete mine')
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    expect(sendAgain(w).exists()).toBe(true)
    script = ['running']
    await click(card(w, 'Delete'), 'Not now')              // the page tells the assistant: a note, not the person
    await vi.advanceTimersByTimeAsync(FOLLOW_MS + 60000)
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(true)
    expect(w.text()).toContain('Trinity is still working on that message')
    expect(w.text()).not.toContain(NEW_MESSAGE)
  })

  it('lost while it continued: Send again sends that continue again under its own id, and goes on from its answer', async () => {
    const w = await panel()
    script = [working(0)]
    more = [working(1)]
    dropContinue = 6                                  // the continue and its five automatic re-sends
    await say(w, 'hello there')
    await vi.advanceTimersByTimeAsync(31000)
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(true)
    const lost = posts(CONTINUE).at(-1)
    const before = posts(CONTINUE).length
    more = [final('All done.')]
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(posts(TURN)).toHaveLength(1)                   // the message is not sent again
    const [again, next] = posts(CONTINUE).slice(before)
    expect(again).toEqual(lost)                           // the lost step, as it was
    expect(next.turn_id).not.toBe(lost.turn_id)           // the step after it has an id of its own
    expect(w.text()).toContain('All done.')
    expect(ran).toBe(1)
  })

  it('a re-send that gets the refusal the instance held is closed with its words', async () => {
    const w = await panel()
    script = [NAMED_403]
    drops = [BAD_GATEWAY]
    await say(w, 'hello there')
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(false)
    expect(w.text()).toContain('Not for you.')
  })

  it.each([
    ["Trinity's own coded 502", CODED_502],
    ['a plain 500', SERVER_ERROR],
    ['a named refusal (403)', NAMED_403],
  ])('a message Trinity answered with %s is not offered again (pin)', async (_, refusal) => {
    const w = await panel()
    script = [refusal]
    await say(w, 'hello there')
    expect(sendAgain(w).exists()).toBe(false)
  })

  it('a message held until Trinity has the registration, whose retry is then lost: Send again re-sends the retry under its id', async () => {
    const w = await panel()
    useAuthStore().isAuthenticated = true          // an admin signed in: a held message goes again only for one
    script = [NOT_YET, final('Hi.')]                // refused before Trinity has the registration: held, then sent again
    drops = [null, BAD_GATEWAY]                     // the retry runs, and its answer is lost on the way back
    await say(w, 'hello there')
    expect(sendAgain(w).exists()).toBe(false)       // held, not lost: nothing to send again yet
    await vi.advanceTimersByTimeAsync(2500)
    await flushPromises()
    expect(sendAgain(w).exists()).toBe(true)
    const [refused, retry] = posts(TURN)
    expect(retry.turn_id).not.toBe(refused.turn_id)  // the refused turn never ran: the retry is a turn of its own
    await sendAgain(w).trigger('click')
    await flushPromises()
    expect(posts(TURN).at(-1).turn_id).toBe(retry.turn_id)
    expect(ran).toBe(2)                              // the refusal and the retry; the re-send ran nothing
    expect(w.text()).toContain('Hi.')
    expect(bubbles('hello there')).toBe(1)
  })

  it('a fault in this page while handling the answer is not offered again: the answer reached the page', async () => {
    const w = await panel()
    script = [null]                   // an answer this page cannot read
    await say(w, 'hello there')
    expect(sendAgain(w).exists()).toBe(false)
    expect(w.text()).toContain('Something went wrong in this page')
  })

  it('a note the page wrote whose answer was lost is not offered again (pin)', async () => {
    const w = await panel()
    script = [final('Shall I?', [TOOL])]
    await say(w, 'delete mine')
    drops = [BAD_GATEWAY]
    await click(card(w, 'Delete'), 'Not now')
    expect(sendAgain(w).exists()).toBe(false)
    expect(w.text()).not.toContain(MESSAGE_LOST)
  })
})
