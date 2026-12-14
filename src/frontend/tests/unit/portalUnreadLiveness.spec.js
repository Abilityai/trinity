/**
 * ent#557 — the wiring: the badge appears while you are elsewhere, and the two
 * obligations stay apart.
 *
 * `refreshThreads()` was event-driven only — a send, a navigation, a turn
 * finishing. A message an AGENT starts (the ent#523 Main case this feature is
 * about) therefore reached the sidebar on the user's next action and not before,
 * which is the same as not at all for someone in another tab.
 *
 * Source-asserted, and the reason is structural rather than laziness: this
 * project has no component-mount harness (`package.json` carries no
 * @vue/test-utils, jsdom or happy-dom; vitest runs `environment: 'node'`), so a
 * poll's wiring cannot be driven. What CAN be executed is the arithmetic, and
 * that lives in `portalUtils.js` and is exercised below against the same helper
 * the tab title uses — which is the actual "honest counts" property.
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'fs'
import { fileURLToPath } from 'url'

import { totalUnread, unreadByAgent, asksByAgent } from '../../src/components/portal/portalUtils'

const read = (rel) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8')
const SHELL = read('../../src/views/Portal.vue')
const SIDEBAR = read('../../src/components/portal/PortalSidebar.vue')
const ROUTER = read('../../src/router/index.js')

describe('ent#557 — the indicator arrives without a navigation', () => {
  it('the existing poll refreshes threads as well as asks', () => {
    // Folded into the ent#364 timer rather than given its own: the Workspace
    // has no WebSocket a portal client is on, and a second cadence for one
    // badge is a second thing to reason about.
    const poll = SHELL.slice(SHELL.indexOf('function startAsksPoll'), SHELL.indexOf('function stopAsksPoll'))
    expect(poll).toContain('store.fetchAsks()')
    expect(poll).toContain('refreshThreads()')
  })

  it('stays visibility-aware — a backgrounded tab polls nothing', () => {
    const poll = SHELL.slice(SHELL.indexOf('function startAsksPoll'), SHELL.indexOf('function stopAsksPoll'))
    expect(poll).toMatch(/document\.visibilityState !== 'visible'\) return/)
  })

  it('adds no second timer', () => {
    // One cadence. A `setInterval` count that grows here is the thing to notice.
    // ent#1201 noticed it on purpose: the set-up landing's poll runs only while
    // the roster says the viewer's agent is being set up, at 3 s for 3 minutes
    // and then once a minute up to 30 (trinity-enterprise#1226; one timer for
    // both phases, ended by `setupPollVerdict`) — a different cadence for a
    // different, bounded wait, so it does not ride the 20 s asks tick.
    const timers = SHELL.match(/setInterval\(/g) || []
    expect(timers.length, 'a new poll timer appeared').toBeLessThanOrEqual(3)
  })
})

describe('ent#557 — the tab marker is wired to the same number the rows show', () => {
  it('the shell computes the total through the shared helper', () => {
    // D13 (round 3): over `sidebarThreads`, the projection the sidebar and the
    // Inbox sum — raw `threads` counted a Main the sidebar hides.
    expect(SHELL).toMatch(/const unreadTotal = computed\(\(\) => totalUnread\(sidebarThreads\.value\)\)/)
    // trinity-enterprise#610 (D13): the sidebar's aggregate moved to the pinned
    // Inbox row, whose `came` is `totalUnread` over the same threads
    // (`inboxCounts`, property-tested in portalInbox.spec.js).
    expect(SIDEBAR).toMatch(/inboxCounts\(props\.threads/)
  })

  it('pushes it at the tab title, and clears on unmount', () => {
    expect(SHELL).toMatch(/watch\(unreadTotal, \(n\) => setUnreadCount\(n\), \{ immediate: true \}\)/)
    expect(SHELL).toMatch(/onUnmounted\(\(\) => clearUnreadCount\(\)\)/)
  })

  it('the router routes its title THROUGH the module, never writing it directly', () => {
    // Two direct writers would erase each other's half.
    // BRANDING-001: the label is rendered by routeTitle (brand-aware).
    expect(ROUTER).toMatch(/setBaseTitle\(routeTitle\(label, /)
    expect(ROUTER).not.toMatch(/document\.title\s*=/)
  })
})

describe('ent#557 — honest counts, and an ask is not an unread reply', () => {
  it('the total is the sum of the rows, so every unit is clickable', () => {
    const threads = [
      { agent_name: 'a', unread: 2 },
      { agent_name: 'b', unread: 1 },
      { agent_name: 'c', unread: 0 },
    ]
    expect(totalUnread(threads)).toBe(3)
    expect(unreadByAgent(threads)).toEqual({ a: 2, b: 1 })
  })

  it('zero threads is zero, not a badge', () => {
    expect(totalUnread([])).toBe(0)
    expect(totalUnread(null)).toBe(0)
  })

  it('asks are counted separately and never summed in (#2424)', () => {
    // Two different obligations: an ask waits on you to DECIDE, an unread reply
    // on you to READ. This feature adds nothing that merges them.
    const threads = [{ agent_name: 'a', unread: 2 }]
    const asks = [{ agent_name: 'a' }, { agent_name: 'a' }]
    expect(unreadByAgent(threads)).toEqual({ a: 2 })
    expect(asksByAgent(asks)).toEqual({ a: 2 })
    expect(totalUnread(threads)).toBe(2)
  })

  it('the two badges keep their separate renderings', () => {
    expect(SIDEBAR).toMatch(/data-testid="agent-ask-count"/)
    expect(SIDEBAR).toMatch(/v-if="waitingFor\(a\.name\)"/)
    // Different tokens, deliberately — the colours carry the distinction.
    // ent#610 §3g A3b, REVERSED on purpose: both counters moved to the 700
    // tier (white on urgent-500 was 2.80:1) — still two different tokens.
    // trinity-enterprise#836: the ask mark is an unfilled urgent RING now, the
    // unread pill a filled primary ground — two tokens AND two shapes.
    expect(SIDEBAR).toMatch(/ring-status-urgent-600/)
    expect(SIDEBAR).toMatch(/bg-action-primary-700/)
  })
})
