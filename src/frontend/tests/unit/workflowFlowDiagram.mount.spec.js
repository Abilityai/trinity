// @vitest-environment jsdom
/**
 * trinity-enterprise#1551 — the workflow flow diagram, mounted.
 * Names, kind chips, pills, per-run states, the dashed approval card, the
 * "cannot be undone" note, selection, the phone-width "runs after" list, and
 * that no step key reaches the screen.
 */
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import WorkflowFlowDiagram from '../../src/components/workflows/WorkflowFlowDiagram.vue'

const STEPS = [
  { key: 'k_draft', name: 'Draft the note', agent: 'ruby', kind: 'ai' },
  { key: 'k_facts', name: 'Check the facts', agent: 'cornelius', kind: 'ai', after: ['k_draft'] },
  { key: 'k_count', name: 'Count words', agent: 'ruby', kind: 'script', after: ['k_draft'] },
  { key: 'k_ok', name: 'Approve', agent: 'Primary of corbin', kind: 'person', approval: true, after: ['k_facts', 'k_count'] },
  { key: 'k_pub', name: 'Publish', agent: 'corbin', after: ['k_ok'], irreversible: true },
]

const canvas = (w) => w.get('[data-testid="workflow-flow-canvas"]')
const cardFor = (w, name) =>
  canvas(w).findAll('[data-testid="workflow-step"]').find((c) => c.text().includes(name))

describe('WorkflowFlowDiagram', () => {
  it('renders every step name, agent and kind chip, "not known yet" when no kind', () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: STEPS } })
    const cards = canvas(w).findAll('[data-testid="workflow-step"]')
    expect(cards).toHaveLength(5)
    expect(cardFor(w, 'Draft the note').text()).toContain('ruby')
    const kinds = canvas(w).findAll('[data-testid="workflow-step-kind"]').map((k) => k.attributes('data-kind'))
    expect(kinds).toEqual(expect.arrayContaining(['ai', 'script', 'person']))
    expect(cardFor(w, 'Publish').find('[data-testid="workflow-step-kind"]').text()).toBe('Not known yet')
  })

  it('outlines the approval card and marks the irreversible step with a lock', () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: STEPS } })
    expect(cardFor(w, 'Approve').classes().join(' ')).toContain('border-status-urgent-500')
    expect(cardFor(w, 'Draft the note').classes().join(' ')).not.toContain('border-status-urgent')
    const notes = canvas(w).findAll('[data-testid="workflow-step-irreversible"]')
    expect(notes).toHaveLength(1)
    expect(notes[0].text()).toMatch(/Cannot be undone/)
  })

  it('shows a pill only where one is given', () => {
    const w = mount(WorkflowFlowDiagram, {
      props: { steps: STEPS, pills: { k_ok: { text: '2 waiting', tone: 'urgent' }, k_facts: { text: '1 running', tone: 'info' } } },
    })
    const pills = canvas(w).findAll('[data-testid="workflow-step-pill"]').map((p) => p.text())
    expect(pills.sort()).toEqual(['1 running', '2 waiting'])
    expect(cardFor(w, 'Approve').text()).toContain('2 waiting')
  })

  it('shows per-run states in words, unknown for a state it does not know, none without states', () => {
    const states = { k_draft: 'done', k_facts: 'working', k_count: 'stopped', k_ok: 'waiting', k_pub: 'not_started' }
    const w = mount(WorkflowFlowDiagram, { props: { steps: STEPS, states } })
    const text = (n) => cardFor(w, n).find('[data-testid="workflow-step-state"]').text()
    expect(text('Draft the note')).toBe('Done')
    expect(text('Check the facts')).toBe('Working')
    expect(text('Count words')).toBe('Stopped')
    expect(text('Approve')).toBe('Waiting on a person')
    expect(text('Publish')).toBe('Not started')

    const w2 = mount(WorkflowFlowDiagram, { props: { steps: STEPS, states: { k_draft: 'mystery' } } })
    expect(cardFor(w2, 'Draft the note').find('[data-testid="workflow-step-state"]').text()).toBe('Unknown')
    expect(cardFor(w2, 'Publish').find('[data-testid="workflow-step-state"]').text()).toBe('Unknown')

    const w3 = mount(WorkflowFlowDiagram, { props: { steps: STEPS } })
    expect(canvas(w3).findAll('[data-testid="workflow-step-state"]')).toHaveLength(0)
  })

  it('selectable steps emit their key; not selectable steps are not buttons', async () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: STEPS, selectable: true, selectedKey: 'k_ok' } })
    expect(cardFor(w, 'Approve').attributes('aria-pressed')).toBe('true')
    await cardFor(w, 'Count words').trigger('click')
    expect(w.emitted('select')).toEqual([['k_count']])
    const w2 = mount(WorkflowFlowDiagram, { props: { steps: STEPS } })
    expect(cardFor(w2, 'Count words').element.tagName).toBe('DIV')
  })

  it('draws one arrow per edge into a target with a plain-words label, inside a bounded region', () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: STEPS } })
    const labels = w.findAll('line[marker-end]').map((l) => l.attributes('aria-label'))
    expect(labels).toContain('From Draft the note to Check the facts')
    expect(labels).toContain('From Approve to Publish')
    expect(canvas(w).classes()).toEqual(expect.arrayContaining(['overflow-auto', 'max-h-[36rem]']))
  })

  it('phone list carries a "runs after" line per step', () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: STEPS } })
    const lines = w.get('[data-testid="workflow-flow-list"]').findAll('[data-testid="workflow-step-runs-after"]').map((l) => l.text())
    expect(lines).toEqual([
      'Runs first',
      'Runs after Draft the note',
      'Runs after Draft the note',
      'Runs after Check the facts and Count words',
      'Runs after Approve',
    ])
  })

  it('renders no step key', () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: STEPS, states: { k_draft: 'done' } } })
    expect(w.text()).not.toMatch(/k_(draft|facts|count|ok|pub)/)
  })
})
