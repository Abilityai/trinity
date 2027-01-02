// @vitest-environment jsdom
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import RuntimeBadge from '../../src/components/RuntimeBadge.vue'

/**
 * #5579: the badge had no case for OpenCode. Where it shows a label it printed
 * the raw id, and where it shows the icon alone (the Dashboard's tiles and
 * rows) it was an empty pill. An id it does not know had the same empty pill.
 */
const badge = (props) => mount(RuntimeBadge, { props })
const icon = (props) => badge(props).find('svg')

// An id no release ships, so it stays unknown when a runtime is added.
const UNKNOWN = 'runtime-from-a-later-release'

describe('RuntimeBadge', () => {
  it.each([
    ['claude-code', 'Claude'],
    ['gemini-cli', 'Gemini'],
    ['codex', 'Codex'],
    ['opencode', 'OpenCode'],
  ])('names %s as %s, in the label and on hover', (runtime, name) => {
    const w = badge({ runtime })
    expect(w.text()).toBe(name)
    expect(w.attributes('title')).toContain(name)
  })

  it('shows the id of a runtime it does not know', () => {
    const w = badge({ runtime: UNKNOWN })
    expect(w.text()).toBe(UNKNOWN)
    expect(w.attributes('title')).toContain(UNKNOWN)
  })

  it.each(['claude-code', 'gemini-cli', 'codex', 'opencode', UNKNOWN])(
    'is never an empty pill without its label: %s',
    (runtime) => {
      const props = { runtime, showLabel: false }
      expect(badge(props).text()).toBe('')
      expect(icon(props).exists()).toBe(true)
    },
  )

  it('gives OpenCode an icon of its own', () => {
    const openCode = icon({ runtime: 'opencode', showLabel: false })
    expect(openCode.exists()).toBe(true)
    for (const runtime of ['claude-code', 'gemini-cli', 'codex', UNKNOWN]) {
      expect(openCode.html()).not.toBe(icon({ runtime, showLabel: false }).html())
    }
  })
})
