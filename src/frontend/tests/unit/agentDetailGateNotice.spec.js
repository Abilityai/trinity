/**
 * trinity#3274 — the agent page hands its toast host to the two panels whose
 * gated runs answer with a notice. That the host shows an `info` notice in the
 * info family, not in red, is measured on the mounted page in
 * `agentDetailSettingsPane.mount.spec.js`.
 *
 * What the panels DO with `notify` is mounted in `skillGateSenders.spec.js`
 * (each calls `notify(message, 'info', …)` on a 202 `pending_approval`).
 *
 * @source-text-pin: what is pinned here is call-site shape only: that both
 * panel elements receive `:notify="showNotification"`. A panel mounted on its
 * own passes identically with the prop missing, which is the regression this
 * guards.
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'fs'
import { fileURLToPath } from 'url'
import { stripComments } from './helpers/stripComments'

const source = stripComments(readFileSync(
  fileURLToPath(new URL('../../src/views/AgentDetail.vue', import.meta.url)), 'utf8'))

function element(tag) {
  const start = source.indexOf(`<${tag}`)
  expect(start, `<${tag}> is no longer in AgentDetail.vue`).toBeGreaterThan(-1)
  return source.slice(start, source.indexOf('/>', start))
}

describe('AgentDetail — the gated-run notice reaches a toast', () => {
  it.each(['SkillsTab', 'DashboardPanel'])('%s gets the toast host', (tag) => {
    expect(element(tag)).toMatch(/:notify="showNotification"/)
  })
})
