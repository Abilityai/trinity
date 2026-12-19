/**
 * trinity-enterprise#1388: the saved line says what a save did to agents that
 * already run on OpenCode.
 *
 * The saved model is the default for every OpenCode agent and is read on every
 * turn, while the key or address reaches a container only on a restart. The
 * line said only what happens to new agents.
 */
import { describe, expect, it } from 'vitest'
import { modelSourceSavedText } from '../../src/components/onboarding/steps/credentialSteps'

const saved = (extra) => ({ model: 'ollama/qwen3', default_runtime: 'opencode', model_source: 'local', ...extra })

describe('modelSourceSavedText', () => {
  it('names how many existing agents switch, and that they need a restart', () => {
    const line = modelSourceSavedText(saved({ opencode_agents: 3 }))
    expect(line).toContain('The 3 agents already on OpenCode use this model from the next turn.')
    expect(line).toContain('Restart them so the new key or address reaches them.')
  })

  it('reads right for one agent', () => {
    const line = modelSourceSavedText(saved({ opencode_agents: 1 }))
    expect(line).toContain('The 1 agent already on OpenCode uses this model from the next turn. Restart it so')
  })

  it('says it too when new agents stay on Claude Code', () => {
    const line = modelSourceSavedText(saved({ default_runtime: 'claude-code', model_source: 'claude', opencode_agents: 2 }))
    expect(line).toContain('New agents keep running on Claude Code')
    expect(line).toContain('The 2 agents already on OpenCode use this model')
  })

  it.each([0, null, undefined, '2', 1.5])('says nothing about existing agents for %s', (count) => {
    expect(modelSourceSavedText(saved({ opencode_agents: count }))).not.toContain('already on OpenCode')
  })
})
