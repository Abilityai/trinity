/**
 * trinity-enterprise#1551 — the workflow diagram layout, a pure function.
 * Column = longest path over `after`; order in a column = declared position;
 * fan-out / join = stub + one trunk + one arrow per target; an edge that skips
 * a column gets a pass-through slot.
 */
import { describe, expect, it } from 'vitest'
import { layoutWorkflow, CARD_W, COL_GAP } from '../../src/utils/workflowLayout'

const node = (l, key) => l.nodes.find((n) => n.key === key)
const kinds = (l, kind) => l.lines.filter((x) => x.kind === kind)
const step = (key, after = [], extra = {}) => ({ key, after, ...extra })

describe('layoutWorkflow', () => {
  it('a straight line: one column per step, one straight arrow per hop', () => {
    const l = layoutWorkflow([step('a'), step('b', ['a']), step('c', ['b'])])
    expect(l.columns).toBe(3)
    expect(['a', 'b', 'c'].map((k) => node(l, k).col)).toEqual([0, 1, 2])
    expect(new Set(l.nodes.map((n) => n.cy)).size).toBe(1)
    expect(kinds(l, 'arrow')).toHaveLength(2)
    expect(kinds(l, 'trunk')).toHaveLength(0)
    expect(kinds(l, 'stub')).toHaveLength(0)
    const first = kinds(l, 'arrow')[0]
    expect(first.x1).toBe(CARD_W)
    expect(first.x2).toBe(CARD_W + COL_GAP)
    expect(l.width).toBe(3 * CARD_W + 2 * COL_GAP)
  })

  it('fan-out and join: stub, one trunk, one arrow per target, as in the mockup', () => {
    // The mockup: draft → (facts, count) → assemble.
    const l = layoutWorkflow([
      step('draft'),
      step('facts', ['draft']),
      step('count', ['draft']),
      step('assemble', ['facts', 'count']),
    ])
    expect(node(l, 'facts').col).toBe(1)
    expect(node(l, 'count').col).toBe(1)
    expect(node(l, 'assemble').col).toBe(2)
    // Declared position orders the column.
    expect(node(l, 'facts').row).toBe(0)
    expect(node(l, 'count').row).toBe(1)
    // The single steps sit centred on the pair.
    expect(node(l, 'draft').cy).toBe((node(l, 'facts').cy + node(l, 'count').cy) / 2)

    const trunks = kinds(l, 'trunk')
    expect(trunks).toHaveLength(2)
    const [fan, join] = trunks.sort((a, b) => a.x1 - b.x1)
    expect(fan.x1).toBe(CARD_W + COL_GAP / 2)
    expect([fan.y1, fan.y2]).toEqual([node(l, 'facts').cy, node(l, 'count').cy])
    const arrows = kinds(l, 'arrow')
    // Two arrows out of the fan trunk (one per target), one out of the join trunk.
    expect(arrows.filter((a) => a.x1 === fan.x1)).toHaveLength(2)
    expect(arrows.filter((a) => a.x1 === join.x1)).toHaveLength(1)
    expect(arrows.filter((a) => a.x1 === join.x1)[0].to).toBe('assemble')
    // One stub out of the fan source, two into the join trunk.
    expect(kinds(l, 'stub').filter((s) => s.x2 === fan.x1)).toHaveLength(1)
    expect(kinds(l, 'stub').filter((s) => s.x2 === join.x1)).toHaveLength(2)
  })

  it('several approvals in one flow keep their step data and their columns', () => {
    const l = layoutWorkflow([
      step('draft'),
      step('ok1', ['draft'], { approval: true }),
      step('edit', ['ok1']),
      step('ok2', ['edit'], { approval: true }),
      step('ship', ['ok2'], { irreversible: true }),
    ])
    expect(l.nodes.filter((n) => n.step.approval).map((n) => n.col)).toEqual([1, 3])
    expect(node(l, 'ship').col).toBe(4)
    expect(node(l, 'ship').step.irreversible).toBe(true)
    expect(kinds(l, 'arrow')).toHaveLength(4)
  })

  it('a 30-wide fan with an edge that skips a column gets a pass-through slot', () => {
    const fan = Array.from({ length: 30 }, (_, i) => step(`w${i}`, ['start']))
    const l = layoutWorkflow([
      step('start'),
      ...fan,
      step('gather', fan.map((s) => s.key)),
      step('report', ['gather', 'start']), // start → report skips columns 1 and 2
    ])
    expect(l.columns).toBe(4)
    expect(l.nodes.filter((n) => n.col === 1)).toHaveLength(30)
    expect(l.nodes.filter((n) => n.col === 1).map((n) => n.row)).toEqual([...Array(30).keys()])
    // Pass-through slots in columns 1 and 2, after the real steps.
    expect(l.passes.map((p) => p.col)).toEqual([1, 2])
    const passCol1 = l.passes.find((p) => p.col === 1)
    expect(passCol1.y).toBeGreaterThan(Math.max(...l.nodes.filter((n) => n.col === 1).map((n) => n.y)))
    expect(kinds(l, 'through')).toHaveLength(2)
    // The skip edge still ends in exactly one arrow into "report" from its own lane.
    const intoReport = kinds(l, 'arrow').filter((a) => a.to === 'report')
    expect(intoReport.length).toBeGreaterThanOrEqual(1)
    expect(kinds(l, 'arrow').filter((a) => a.from === 'start' && a.to.startsWith('w'))).toHaveLength(30)
    // Nothing overlaps: every slot in a column has its own y.
    for (let c = 0; c < l.columns; c++) {
      const ys = [...l.nodes, ...l.passes].filter((n) => n.col === c).map((n) => n.y)
      expect(new Set(ys).size).toBe(ys.length)
    }
    expect(l.height).toBeGreaterThan(30 * 100)
  })

  it('a single step', () => {
    const l = layoutWorkflow([step('only')])
    expect(l.columns).toBe(1)
    expect(l.nodes).toHaveLength(1)
    expect(l.lines).toHaveLength(0)
    expect(l.width).toBe(CARD_W)
  })

  it('no steps, unknown predecessors and a cycle still render every step', () => {
    expect(layoutWorkflow([]).nodes).toHaveLength(0)
    expect(layoutWorkflow(null).columns).toBe(0)
    const l = layoutWorkflow([step('a', ['ghost']), step('b', ['c']), step('c', ['b'])])
    expect(l.nodes.map((n) => n.key).sort()).toEqual(['a', 'b', 'c'])
    expect(node(l, 'a').col).toBe(0)
  })
})
