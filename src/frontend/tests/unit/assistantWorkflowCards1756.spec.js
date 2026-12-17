/**
 * ent#1756: the workflows card's own check and limit, a visible line for every
 * card the page cannot show, and the page's words for every workflow tool.
 */
import { describe, it, expect } from 'vitest'
import { acceptCards, cardLabel, toolCopy, workflowsLabel, validWorkflows, WORKFLOWS_CARD_MAX, WORKFLOW_CHANGE_MAX, UNSHOWN_LINE } from '@/utils/assistantCards'

const def = { slug: 'weekly-report', name: 'Weekly report', stations: [{ key: 'draft', name: 'Draft', after: [], agent: 'writer', playbook: 'draft-report' }] }
const create = { kind: 'create', definition: def }
const update = { kind: 'update', workflow: 'w1', name: 'Weekly report', read_version: 3, set: { name: 'Monday report' } }

describe('the workflows card (ent#1756)', () => {
  it('accepts one to five changes of the six kinds', () => {
    const card = validWorkflows({ action: 'workflows', changes: [create, update, { kind: 'pause', workflow: 'w2', name: 'B' }] })
    expect(card.action).toBe('workflows')
    expect(card.changes).toHaveLength(3)
    expect(validWorkflows({ action: 'workflows', changes: [] }).action).toBe('unshown')
    expect(validWorkflows({ action: 'workflows', changes: Array(6).fill(create) }).action).toBe('unshown')
  })

  it('refuses a change missing what its kind needs', () => {
    expect(validWorkflows({ action: 'workflows', changes: [{ kind: 'create' }] }).action).toBe('unshown')
    expect(validWorkflows({ action: 'workflows', changes: [{ kind: 'update', workflow: 'w1', set: {} }] }).action).toBe('unshown') // no read_version
    expect(validWorkflows({ action: 'workflows', changes: [{ kind: 'archive' }] }).action).toBe('unshown') // no workflow
    expect(validWorkflows({ action: 'workflows', changes: [{ kind: 'delete', workflow: 'w1' }] }).action).toBe('unshown')
    expect(validWorkflows({ action: 'workflows', changes: [create], extra: 1 }).action).toBe('unshown')
  })

  it('has its own limit: the whole card, and each change', () => {
    expect(WORKFLOWS_CARD_MAX).toBe(140000)
    expect(WORKFLOW_CHANGE_MAX).toBe(64 * 1024)
    const big = { kind: 'create', definition: { ...def, note: 'x'.repeat(WORKFLOW_CHANGE_MAX) } }
    expect(validWorkflows({ action: 'workflows', changes: [big] }).action).toBe('unshown')
    // over the old 4000-character tool limit, still shown
    const fine = { kind: 'create', definition: { ...def, stations: [{ ...def.stations[0], instructions: 'y'.repeat(9000) }] } }
    expect(validWorkflows({ action: 'workflows', changes: [fine] }).action).toBe('workflows')
  })

  it('a card that cannot be shown is a visible line, never silence', () => {
    const cards = acceptCards([{ action: 'workflows', changes: [] }])
    expect(cards).toEqual([{ action: 'unshown', what: 'workflows' }])
    expect(cardLabel(cards[0], [])).toBe(UNSHOWN_LINE)
    expect(UNSHOWN_LINE).toMatch(/nothing was (saved|done)/i)
  })

  it('a tool card too large to show is a visible line too (T4)', () => {
    const cards = acceptCards([{ action: 'tool', tool: 'chat_with_agent', args: { agent_name: 'a', message: 'z'.repeat(5000) } }])
    expect(cards).toEqual([{ action: 'unshown', what: 'tool' }])
    expect(cardLabel(cards[0], [])).toBe(UNSHOWN_LINE)
  })

  it('every workflow tool has the page\'s own words, never its name', () => {
    const tools = ['declare_workflow', 'save_workflow_version', 'start_workflow_run', 'pause_workflow', 'resume_workflow', 'archive_workflow',
      'restore_workflow', 'cancel_workflow_run', 'retry_workflow_step', 'approve_workflow_step', 'reject_workflow_step', 'set_workflow_limits',
      'record_workflow_step_output', 'approve_workflow_station', 'reject_workflow_station', 'withdraw_workflow_station']
    for (const tool of tools) {
      const words = toolCopy({ action: 'tool', tool, args: { workflow_id: 'w1', name: 'Weekly report' } })
      expect(words.sentence, tool).not.toMatch(/Runs “/)
      expect(words.sentence, tool).not.toMatch(/_|w1/)
      expect(words.button, tool).toBeTruthy()
    }
  })
})

describe('the heading never shows a name only the model supplied (Must 4)', () => {
  const card = { action: 'workflows', changes: [
    { kind: 'create', definition: { name: 'New report', stations: [{ key: 'a' }] } },
    { kind: 'archive', workflow: 'w7', name: 'Weekly report' },
    { kind: 'update', workflow: 'w8', name: 'Payroll', read_version: 2, set: { name: 'X' } },
  ] }
  it('plain words until read, a create its own name', () => {
    const label = cardLabel(card, [])
    expect(label).toBe('Workflows: New report, archive a workflow, change a workflow')
    expect(label).not.toMatch(/Weekly report|Payroll/)
  })
  it('the name read from the instance once read', () => {
    expect(workflowsLabel(card, ['', 'Payroll export', ''])).toBe('Workflows: New report, archive Payroll export, change a workflow')
  })
})

describe('run-time workflow tools never quote a name the model sent (item 9, ruled)', () => {
  for (const tool of ['start_workflow_run', 'cancel_workflow_run', 'retry_workflow_step', 'set_workflow_limits', 'record_workflow_step_output', 'approve_workflow_step', 'reject_workflow_step']) {
    it(tool, () => {
      const { sentence } = toolCopy({ action: 'tool', tool, args: { workflow_id: 'w1', run_id: 'r1', name: 'Payroll export' } })
      expect(sentence).not.toContain('Payroll export')
      expect(sentence).toMatch(/\ba workflow\b/)
    })
  }
})
