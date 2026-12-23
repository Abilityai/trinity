/**
 * #2196 — the roster availability chip.
 *
 * The Workspace lists agents whose container no longer exists. The fix is NOT to
 * hide them (see the backend tests for why that would empty a customer's roster
 * on any Docker fault) — it is to label them. So the rule this file guards is:
 * a chip for the two non-ready states, nothing for the other two, and no control
 * ever disabled.
 *
 * The rule lives in `portalUtils.js` rather than as a `v-if` in four templates
 * for a mechanical reason: this project has no component-mount harness
 * (`package.json` carries no @vue/test-utils, jsdom or happy-dom), so a rule
 * expressed in a template can only be guarded by regexing source — which catches
 * deletion but never a WRONG rule, and breaks on any reformat. A pure function
 * is genuinely executed. The source-regex assertions at the bottom are therefore
 * scoped to what only source can answer: that the surfaces consume the shared
 * helper, and that nothing became disabled.
 */
import { describe, it, expect } from 'vitest'
import { agentRowTitle } from '../../src/components/portal/portalUtils.js'
import { readFileSync } from 'fs'
import { fileURLToPath } from 'url'

import {
  availabilityChip, composerAvailabilityNotice, viewerIsMemberTier, assistantStarting,
  memberTierRefusal, MEMBER_RESTARTING_NOTICE, setupPollVerdict, SETUP_POLL_CEILING_MS,
} from '../../src/components/portal/portalUtils'

const read = (rel) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8')
const SIDEBAR = read('../../src/components/portal/PortalSidebar.vue')
// ent#523: the agent page was dismantled; its header facts (health beside
// availability) moved to the Agent-details panel, which is where the same
// two rules are now pinned.
const AGENT_PAGE = read('../../src/components/portal/PortalAgentDetails.vue')

/**
 * Remove every `<!-- … -->` span from a checked-in SFC's source text.
 * Index-walked, as `portalComposerAlignment.spec.js` does, rather than one
 * `replace(/<!--[\s\S]*?-->/g, '')`: a single pass leaves a `<!--` assembled
 * from the halves of two removed spans (`<!<!-- -->--` → `<!--`), so text the
 * assertions below then read could still sit inside a comment. The walk drops
 * everything from an opener to its closer, and an unterminated opener drops
 * the rest — no residue. (This is a source scrub, not an HTML sanitizer; it
 * is also what CodeQL's js/incomplete-multi-character-sanitization asks for.)
 */
function stripHtmlComments(text) {
  let out = ''
  let i = 0
  for (;;) {
    const open = text.indexOf('<!--', i)
    if (open === -1) return out + text.slice(i)
    out += text.slice(i, open)
    const close = text.indexOf('-->', open + 4)
    if (close === -1) return out
    i = close + 3
  }
}

describe('#2196 which states get a chip', () => {
  it('labels an agent whose container is gone', () => {
    const chip = availabilityChip({ availability: 'unavailable', owner: 'alice' })
    expect(chip).toBeTruthy()
    expect(chip.label).toBe('Unavailable')
  })

  it('labels a stopped agent too', () => {
    // Not a half-truth: a chip that appeared ONLY for containerless agents would
    // imply stopped agents are fine to chat with. They are not — they get a 502.
    expect(availabilityChip({ availability: 'stopped' })).toBeTruthy()
  })

  it('renders nothing for a healthy agent', () => {
    expect(availabilityChip({ availability: 'ready' })).toBeNull()
  })

  it('renders nothing for `unknown` — the fail-open direction', () => {
    // `unknown` means Trinity could not read container state at all, and one
    // unreadable socket marks EVERY card at once. Labelling it would put a
    // warning across the whole roster over an infrastructure fault the viewer
    // can neither see nor act on.
    expect(availabilityChip({ availability: 'unknown' })).toBeNull()
  })

  it('renders nothing for an absent or unrecognised value', () => {
    // An older payload predates the field entirely; anything unexpected must
    // degrade to today's appearance rather than to a scary chip.
    expect(availabilityChip({})).toBeNull()
    expect(availabilityChip(null)).toBeNull()
    expect(availabilityChip({ availability: 'running' })).toBeNull()   // Docker's word, not the card's
  })
})

describe('#2196 what the chip says', () => {
  it('names the owner, because the card already carries them', () => {
    const chip = availabilityChip({ availability: 'unavailable', owner: 'alice' })
    expect(chip.title).toContain('alice')
    expect(chip.title).toContain('start it')
  })

  it('falls back to "its owner" when the card has none', () => {
    const chip = availabilityChip({ availability: 'unavailable' })
    expect(chip.title).toContain('its owner')
  })

  it('never tells the viewer to try again', () => {
    // For both of these states, retrying cannot work — that is the misleading
    // half of the copy this issue is fixing.
    for (const availability of ['stopped', 'unavailable']) {
      for (const detailed of [false, true]) {
        const chip = availabilityChip({ availability }, { detailed })
        expect(chip.title.toLowerCase()).not.toContain('try again')
      }
    }
  })

  it('uses semantic variants only — never a raw palette colour', () => {
    for (const availability of ['stopped', 'unavailable']) {
      const chip = availabilityChip({ availability }, { detailed: true })
      expect(chip.variant).toMatch(/^(warning|danger)$/)
    }
  })
})

describe('#2196 the two states are collapsed for an external client', () => {
  it('shows one label for both to a client', () => {
    // The states differ only in whether the operator deleted or lost the agent.
    // Neither is actionable for an external client — the Workspace has no start
    // control, by design — so distinguishing them discloses operator-internal
    // state for no benefit.
    const stopped = availabilityChip({ availability: 'stopped' })
    const gone = availabilityChip({ availability: 'unavailable' })
    expect(stopped.label).toBe(gone.label)
    expect(stopped.title).toBe(gone.title)
  })

  it('distinguishes them for a platform session', () => {
    // An operator looking at their own fleet: for them it IS the difference
    // between "start it" and "find out what happened to it".
    const stopped = availabilityChip({ availability: 'stopped' }, { detailed: true })
    const gone = availabilityChip({ availability: 'unavailable' }, { detailed: true })
    expect(stopped.label).not.toBe(gone.label)
    expect(stopped.variant).not.toBe(gone.variant)
  })

  it('carries the raw state through so a caller can still branch on it', () => {
    expect(availabilityChip({ availability: 'stopped' }).state).toBe('stopped')
  })
})

describe('#2196 the surfaces consume the shared rule', () => {
  it('the sidebar row renders the chip from portalUtils', () => {
    expect(SIDEBAR).toMatch(/availabilityChip/)
    expect(SIDEBAR).toMatch(/<BaseBadge[^>]*chipFor\(a\)\.variant/)
  })

  it('agent details uses the SAME helper, not a second rule', () => {
    // Four inline conditions across four components is how four surfaces end up
    // disagreeing about the same agent.
    expect(AGENT_PAGE).toMatch(/availabilityChip/)
    expect(AGENT_PAGE).not.toMatch(/availability === 'unavailable'/)
  })

  it('agent details keeps availability BESIDE health, not inside it', () => {
    // Health is the last persisted agent_health_checks row — stale by design —
    // while availability is read at request time. One dot carrying both
    // freshness semantics tells the viewer neither.
    expect(AGENT_PAGE).toMatch(/healthDot/)
    expect(AGENT_PAGE).toMatch(/availabilityDot/)
    expect(AGENT_PAGE).not.toMatch(/healthDot.*availability|availability.*: healthDot/)
  })

  it('nothing is disabled by availability', () => {
    // The reversal that survived review: disabling would relocate the dead state
    // rather than remove it — a client whose agents are all stopped (a routine
    // resource-saving posture) would get an entirely inert Workspace.
    for (const src of [SIDEBAR, AGENT_PAGE]) {
      expect(src).not.toMatch(/:disabled="[^"]*availability/)
      expect(src).not.toMatch(/:disabled="[^"]*chipFor/)
    }
  })

  it('the roster is not re-sorted by availability', () => {
    // Rows would jump as agents start and stop — the design system's
    // layout-stability rule forbids that, and the top-5 fold is #2159's design.
    const shown = SIDEBAR.match(/const shownAgents = computed\([\s\S]*?\)\)/)
    expect(shown).toBeTruthy()
    expect(shown[0]).not.toMatch(/sort|availability/)
  })

  it('a start/stop never moves the row\'s horizontal layout', () => {
    // ent#610 sign-off: was "the chip slot reserves its footprint". The
    // reservation (#2641: on every row once any visible row had a chip) left
    // the names 0px in the sidebar, so the chip moved to the subtitle line
    // under the name. The right-hand strip — date, draft, counts — now carries
    // nothing that depends on availability, which is the no-reflow property
    // itself: the name's truncation point cannot change when an agent stops.
    const bare = stripHtmlComments(SIDEBAR)
    const block = bare.slice(bare.indexOf('v-for="a in shownAgents"'))
    const row = block.slice(0, block.indexOf('</button>'))
    const DATE = 'class="shrink-0 w-14 text-right'
    expect(row.indexOf(DATE)).toBeGreaterThan(-1)
    const strip = row.slice(row.indexOf(DATE))
    expect(strip).not.toMatch(/chipFor\(a\)|availability/i)
    const name = row.slice(row.indexOf('{{ agentLabel(a) }}'), row.indexOf(DATE))
    expect(name).toMatch(/<BaseBadge v-if="chipFor\(a\)"/)
  })

  it('the row title carries the state, so it is reachable without colour', () => {
    // #2424 moved the composition into portalUtils::agentRowTitle, so this
    // asserts the property instead of the old inline ternary. Stronger: it now
    // catches a chip title that is dropped as well as one that is reworded.
    const withChip = agentRowTitle({
      label: 'a', name: 'a', chipTitle: 'This agent is stopped — ask admin to start it.',
    })
    expect(withChip).toContain('This agent is stopped')
    expect(agentRowTitle({ label: 'a', name: 'a' })).not.toMatch(/—/)
    // #2424 additionally requires a pending ask to be reachable the same way.
    expect(agentRowTitle({ label: 'a', name: 'a', askCount: 2 })).toMatch(/2 asks/i)
  })
})

// ent#1201 — a member-tier viewer (a person on an agent shared to them as a
// member, `is_member_agent && !owned`) is never told to go and ask an account
// to start their assistant, and is shown nothing at all while it is starting.
describe('ent#1201 a member-tier viewer', () => {
  const MEMBER = { is_member_agent: true, owned: false, owner: 'ops-account@example.com' }

  it('the tier is read off the card', () => {
    expect(viewerIsMemberTier(MEMBER)).toBe(true)
    expect(viewerIsMemberTier({ ...MEMBER, owned: true })).toBe(false)
    expect(viewerIsMemberTier({ owner: 'x' })).toBe(false)
    expect(viewerIsMemberTier(null)).toBe(false)
  })

  it('a stopped or containerless agent reads "Restarting" and never names the owner', () => {
    for (const availability of ['stopped', 'unavailable']) {
      for (const detailed of [false, true]) {
        const chip = availabilityChip({ ...MEMBER, availability }, { detailed })
        expect(chip.label).toBe('Restarting')
        expect(chip.title).toBe(MEMBER_RESTARTING_NOTICE)
        expect(`${chip.label} ${chip.title}`).not.toMatch(/ops-account|@|owner|start it/)
      }
      const notice = composerAvailabilityNotice({ ...MEMBER, availability })
      expect(notice.message).toBe('Your assistant is restarting.')
      expect(notice.message).not.toMatch(/ops-account|@|owner/)
    }
  })

  it('while the assistant is starting there is no chip and no notice', () => {
    for (const availability of ['stopped', 'unavailable', 'ready']) {
      expect(availabilityChip({ ...MEMBER, availability }, { starting: true })).toBeNull()
      expect(composerAvailabilityNotice({ ...MEMBER, availability }, { starting: true })).toBeNull()
    }
  })

  it('ready and unknown still render nothing', () => {
    expect(availabilityChip({ ...MEMBER, availability: 'ready' })).toBeNull()
    expect(availabilityChip({ ...MEMBER, availability: 'unknown' })).toBeNull()
  })

  it('an operator-facing card is unchanged (regression)', () => {
    const chip = availabilityChip({ availability: 'stopped', owner: 'alice' }, { detailed: true })
    expect(chip.label).toBe('Stopped')
    expect(chip.title).toContain('alice')
    // `starting` is a member-tier rule only.
    expect(availabilityChip({ availability: 'stopped', owner: 'alice' }, { starting: true })).toBeTruthy()
    expect(composerAvailabilityNotice({ availability: 'unavailable', owner: 'alice' }).message).toContain('alice')
  })

  it('"starting" is the assistant_ready step in progress, nothing else', () => {
    const at = (state) => ({ steps: [{ key: 'assistant_ready', state }] })
    expect(assistantStarting(at('in_progress'))).toBe(true)
    expect(assistantStarting(at('done'))).toBe(false)
    expect(assistantStarting(at('failed'))).toBe(false)
    expect(assistantStarting({ steps: [{ key: 'other', state: 'in_progress' }] })).toBe(false)
    expect(assistantStarting(null)).toBe(false)
    expect(assistantStarting({})).toBe(false)
  })

  it('a turn refused because the agent is down reads as restarting for a member', () => {
    const err = { response: { status: 502, data: { detail: "This agent isn't running right now — its owner needs to start it." } } }
    expect(memberTierRefusal(err, MEMBER)).toBe(MEMBER_RESTARTING_NOTICE)
    // Anyone else keeps the server's own words.
    expect(memberTierRefusal(err, { owner: 'alice' })).toBeNull()
    // A different 502 (usage limit, agent error) is not relabelled.
    expect(memberTierRefusal({ response: { status: 502, data: { detail: 'The agent has reached its usage limit.' } } }, MEMBER)).toBeNull()
    expect(memberTierRefusal({ response: { status: 422, data: { detail: 'x' } } }, MEMBER)).toBeNull()
  })

  // The match is on the server's free-text 502 body — no category reaches the
  // response — so every refusal the server can send is read from its source and
  // run through the rule. A copy edit there turns this red, not the rewrite off.
  // Its consumer is CI: the backend file is the contract, not this component.
  it("matches every availability refusal the server sends", () => {
    const service = read('../../../backend/client_portal/service.py')
    const body = service.slice(service.indexOf('_AVAILABILITY_REFUSAL = {'),
                               service.indexOf('def _usage_limit_detail'))
    const copies = [...body.matchAll(/"(This agent [^"]+)"/g)].map((m) => m[1])
    expect(copies.length).toBe(3)
    for (const detail of copies) {
      expect(memberTierRefusal({ response: { status: 502, data: { detail } } }, MEMBER)).toBe(MEMBER_RESTARTING_NOTICE)
    }
  })
})

describe('ent#1201 the set-up poll', () => {
  it('polls while pending, stops when the flag clears, and slows down at the ceiling', () => {
    expect(SETUP_POLL_CEILING_MS).toBe(3 * 60 * 1000)
    expect(setupPollVerdict({ pending: true, elapsedMs: 0 })).toBe('poll')
    expect(setupPollVerdict({ pending: true, elapsedMs: SETUP_POLL_CEILING_MS - 1 })).toBe('poll')
    // trinity-enterprise#1226: past the fast ceiling the poll slows down.
    expect(setupPollVerdict({ pending: true, elapsedMs: SETUP_POLL_CEILING_MS })).toBe('slow')
    expect(setupPollVerdict({ pending: false, elapsedMs: 0 })).toBe('idle')
    expect(setupPollVerdict({ pending: false, elapsedMs: SETUP_POLL_CEILING_MS * 2 })).toBe('idle')
  })
})
