// @vitest-environment jsdom
/**
 * ent#1647 — the assistant panel after an agent's run.
 * Mounted through the real AssistantWidget and the real store.
 *
 * - What the person reads names an agent by the label the screens show
 *   (`display_label`), never its short name, and never shows an execution id.
 *   The assistant itself is still told the agent's name and the run id.
 * - A reload keeps what ran shown as run: the finished card with its result,
 *   and the first-task button is not offered again.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const RUN_ID = 'BGGgo8vkxZuSqrBD1DtQAQ'
const RECEIPT = `{"status": "accepted", "execution_id": "${RUN_ID}"}`
const AGENT = 'kettle-bean-copywriter'
const LABEL = 'Copywriter'
const calls = []
let turns
let runEnded
let label          // the agent's display_label this test's instance answers with
let confirmOk

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return turns.shift() || { status: 'final', conversation_id: 'c1', text: 'Here is what it wrote.', cards: [], allowance: ALLOWANCE }
    }
    if (url === '/api/enterprise/assistant/tools/confirm') return confirmOk ? { ok: true, content: RECEIPT } : { ok: false, content: 'The agent is not running.' }
    if (url === '/api/agents') return [{ name: AGENT, status: 'running', display_label: label }]
    if (url === '/api/agents/autonomy-status') return {}
    if (url.startsWith('/api/enterprise/assistant/runs/')) return runEnded ? { status: 'success', ended: true, ok: true } : { status: 'running', ended: false }
    if (url === '/api/ops/schedules') return { schedules: [{ id: 's1', agent_name: AGENT, name: 'Weekly numbers', enabled: false, cron_expression: '0 9 * * 1' }] }
    return {}
  }
  const client = {
    get: vi.fn(async (url) => ({ data: respond('get', url) })),
    post: vi.fn(async (url, body) => ({ data: respond('post', url, body) })),
    put: vi.fn(async (url, body) => ({ data: respond('put', url, body) })),
    delete: vi.fn(async (url) => ({ data: respond('delete', url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'

const TURN = '/api/enterprise/assistant/turn'
const ARGS = { agent_name: AGENT, message: 'Write the product page', parallel: true, async: true }
const FIRST = { action: 'tool', tool: 'chat_with_agent', args: ARGS }
const RUN = { action: 'run', agent: AGENT, execution_id: RUN_ID, title: 'Product page: Chestnut C3' }
const posted = (url) => calls.filter((c) => c.url === url && c.method === 'post')
/** Every line the page told the assistant (a card's outcome, a run's end), in order. */
const toldLines = () => posted(TURN).map((c) => c.body.message).filter((m) => /^(Done|Not now|That didn't work|Not sure it worked|Finished):/.test(m))
const notes = (w) => w.findAll('[data-testid="assistant-note"]').map((n) => n.text())

describe('the panel after a run (ent#1647)', () => {
  let wrapper

  const ask = async (text, reply) => {
    turns = [reply]
    await wrapper.get('[data-testid="assistant-input"]').setValue(text)
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
  }

  const openPanel = async () => {
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }

  /** Offer the first task, press it, get the run card back, and let the run finish. */
  const runFirstTask = async () => {
    await openPanel()
    await ask('go on', { status: 'final', conversation_id: 'c1', text: 'Press the button below.', cards: [FIRST], allowance: ALLOWANCE })
    turns = [{ status: 'final', conversation_id: 'c1', text: 'It is running.', cards: [RUN], allowance: ALLOWANCE }]
    vi.useFakeTimers()
    try {
      const card = wrapper.get('[data-testid="assistant-card"]')
      await card.findAll('button').find((b) => b.text() === 'Run its first task').trigger('click')
      await vi.advanceTimersByTimeAsync(0)
      await flushPromises()
      runEnded = true
      await vi.runAllTimersAsync()
      await flushPromises()
    } finally {
      vi.useRealTimers()
    }
    await flushPromises()
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    sessionStorage.clear()
    calls.length = 0
    turns = []
    runEnded = false
    label = LABEL
    confirmOk = true
    wrapper = mount(AssistantWidget, { attachTo: document.body })
  })
  afterEach(() => wrapper.unmount())

  it('names the agent by its label and shows no execution id, while the assistant is still told both', async () => {
    await runFirstTask()
    const text = wrapper.text()
    expect(text).toContain(`Run its first task: ${LABEL}`)
    expect(text).toContain(`Starts ${LABEL} on its first task now, as you.`)
    expect(text).toContain(`Product page: Chestnut C3 on ${LABEL}`)
    const notes = wrapper.findAll('[data-testid="assistant-note"]').map((n) => n.text())
    expect(notes).toContain(`Finished: “Product page: Chestnut C3” on ${LABEL}.`)
    expect(text).not.toContain(RUN_ID)
    expect(text).not.toContain(AGENT)
    // The assistant still hears the agent's name and the run id, to read the result.
    const told = posted(TURN).map((c) => c.body.message).find((m) => m.includes('finished'))
    expect(told).toContain(AGENT)
    expect(told).toContain(RUN_ID)
  })

  it('a schedule card names the agent by its label', async () => {
    await openPanel()
    await ask('switch on the weekly numbers', { status: 'final', conversation_id: 'c1', text: '', allowance: ALLOWANCE,
      cards: [{ action: 'tool', tool: 'toggle_agent_schedule', args: { agent_name: AGENT, schedule_id: 's1', enabled: true } }] })
    const card = wrapper.get('[data-testid="assistant-card"]').text()
    expect(card).toContain(`Switch on ${LABEL}'s schedule`)
    expect(card).not.toMatch(new RegExp(`${AGENT}'s`))
  })

  it('after a reload the finished card and its result are still there, and the first task is not offered again', async () => {
    await runFirstTask()
    expect(wrapper.text()).toContain('Open the result')
    wrapper.unmount()
    setActivePinia(createPinia())               // a fresh page: only what this browser kept
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await openPanel()
    const text = wrapper.text()
    expect(text).toContain('Open the result')
    expect(text).toContain(`Product page: Chestnut C3 on ${LABEL}`)
    const runButtons = wrapper.findAll('button').filter((b) => b.text() === 'Run its first task' && !b.attributes('disabled'))
    expect(runButtons).toEqual([])
  })

  // The person reads the label; the assistant is told the agent's short name too, after the
  // sentence the panel shows, so two agents with the same label are never confused.
  describe('the lines told to the assistant after a card is pressed', () => {
    const press = async (reply, button) => {
      await openPanel()
      await ask('do it', { status: 'final', conversation_id: 'c1', text: '', allowance: ALLOWANCE, cards: [reply] })
      const card = wrapper.get('[data-testid="assistant-card"]')
      await card.findAll('button').find((b) => b.text() === button).trigger('click')
      await flushPromises()
    }

    it('Done: on the first-task card names the agent after the shown sentence', async () => {
      await runFirstTask()
      const told = toldLines()
      expect(told[0]).toBe(`Done: Run its first task: ${LABEL}. Agent: ${AGENT}. ${RECEIPT}`)
      expect(notes(wrapper)).toContain(`Done: Run its first task: ${LABEL}.`)
      expect(told.every((m) => m.includes(AGENT))).toBe(true)
    })

    it('Not now: on a schedule card names the agent', async () => {
      await press({ action: 'tool', tool: 'toggle_agent_schedule', args: { agent_name: AGENT, schedule_id: 's1', enabled: true } }, 'Not now')
      const [line] = toldLines()
      expect(line).toBe(`Not now: Switch on ${LABEL}'s schedule “Weekly numbers”. Agent: ${AGENT}.`)
      expect(notes(wrapper)).toEqual([`Not now: Switch on ${LABEL}'s schedule “Weekly numbers”.`])
    })

    it("That didn't work: on a refused tool names the agent before the reason", async () => {
      confirmOk = false
      await press({ action: 'tool', tool: 'stop_agent', args: { name: AGENT } }, 'Stop it')
      const [line] = toldLines()
      expect(line).toMatch(new RegExp(`^That didn't work: .*${LABEL}\\. Agent: ${AGENT}\\. The agent is not running\\.$`))
      expect(notes(wrapper).join(' ')).not.toContain(AGENT)
    })

    it('a change card (start an agent) names the agent in its outcome', async () => {
      await press({ action: 'start-agent', agent: AGENT }, 'Confirm')
      const [line] = toldLines()
      expect(line).toMatch(new RegExp(`^(Done|Not sure it worked): Start ${LABEL}\\. Agent: ${AGENT}\\.`))
      expect(notes(wrapper).join(' ')).not.toContain(AGENT)
    })
  })

  it('an after-run note stays whole when the label has a full stop in it', async () => {
    label = 'Dr. Lee'
    await runFirstTask()
    expect(notes(wrapper)).toContain('Finished: “Product page: Chestnut C3” on Dr Lee.')
    const finished = posted(TURN).map((c) => c.body.message).find((m) => m.includes('finished'))
    expect(finished).toContain(AGENT)
  })
})
