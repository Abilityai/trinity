// @vitest-environment jsdom
/**
 * #1512 — the one script mark on the agent's playbook list, MOUNTED.
 *
 * The agent's live listing carries `script` (the frontmatter `script:` file)
 * for a playbook that runs a script with no model. `buildSkillCards` turns it
 * into one `script` badge, and `SkillCard` draws it. Driven through both: the
 * real card builder feeds the real component, for an own playbook and for a
 * library-assigned one whose live copy declares a script.
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import SkillCard from '@/components/skills/SkillCard.vue'
import { buildSkillCards, scriptOf } from '@/utils/skillCards'

const live = (over = {}) => ({ name: 'nightly', description: 'backup', user_invocable: true,
  source: 'agent', dir: over.name || 'nightly', ...over })

function cards(agentList, extra = {}) {
  return buildSkillCards({ agentList, agentListState: 'live', running: true, ...extra })
}

function mountCard(card) {
  return mount(SkillCard, { props: { card } })
}

describe('script playbook badge (#1512)', () => {
  it('an own playbook that declares a script shows one script badge naming the file', () => {
    const { own } = cards([live({ script: 'run.sh' }), live({ name: 'notes' })])
    const w = mountCard(own.find((c) => c.name === 'nightly'))
    const badge = w.find('[data-testid="skill-script-nightly"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toBe('script')
    expect(badge.attributes('title')).toBe('Runs run.sh directly, with no model (capped at 120 s)')
    expect(w.findAll('[data-testid^="skill-script-"]')).toHaveLength(1)
  })

  it('a playbook with no script shows no script badge', () => {
    const { own } = cards([live({ name: 'notes' }), live({ name: 'blank', script: '   ' }),
      live({ name: 'odd', script: ['run.sh'] })])
    for (const card of own) {
      const w = mountCard(card)
      expect(w.find('[data-testid^="skill-script-"]').exists()).toBe(false)
    }
  })

  it('a library-assigned playbook whose live copy declares a script shows it too', () => {
    const { shared } = cards([live({ source: 'platform', script: 'run.sh' })], {
      assigned: [{ skill_name: 'nightly' }],
      library: [{ name: 'nightly', description: 'backup' }],
    })
    const w = mountCard(shared[0])
    expect(w.find('[data-testid="skill-script-nightly"]').exists()).toBe(true)
  })

  it('scriptOf reads only a non-blank string', () => {
    expect(scriptOf({ script: ' run.sh ' })).toBe('run.sh')
    expect([scriptOf({}), scriptOf({ script: '' }), scriptOf({ script: 3 }), scriptOf(null)])
      .toEqual([null, null, null, null])
  })
})
