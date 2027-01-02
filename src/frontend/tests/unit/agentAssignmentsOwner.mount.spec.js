// @vitest-environment jsdom
/**
 * trinity-enterprise#1626 — an agent's owner seats and unseats people on it.
 *
 * The pane shows the seat controls to whoever the server says may write
 * (`can_seat` on the roster, or an admin), never to anyone else, so a page and
 * a module of different ages cannot disagree. For an owner who is not an
 * admin the server seats only a person the agent is shared with, so the page
 * shares FIRST and then seats, in one click. Every Remove asks first, and the
 * confirm says what the removal does to that person.
 *
 * Mounted against a stubbed `@/api` (the assignment endpoints) and `axios`
 * (the agents store's share call), as the share spec does.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))
const ax = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('axios', () => ({ default: ax }))

import AgentAssignmentsSection from '@/components/AgentAssignmentsSection.vue'
import { useAuthStore } from '@/stores/auth'
import { useEnterpriseStore } from '@/stores/enterprise'
import { writeError } from '@/utils/assignments'
import { candidateAnswer, pickPerson, typePerson } from './helpers/pickPerson'

const AGENT = 'scout'
const BASE = `/api/enterprise/assignments/agents/${AGENT}`
const SHARE = `/api/agents/${AGENT}/share`

const PEOPLE_ROWS = [
  { id: 1, username: 'olga@example.com', name: 'Olga Owner', email: 'olga@example.com', role: 'creator' },
  { id: 2, username: 'bob@example.com', name: 'Bob Ray', email: 'bob@example.com', role: 'operator' },
  { id: 3, username: 'cat@example.com', name: 'Cat Moe', email: 'cat@example.com', role: 'user' },
  { id: 5, username: 'admin', name: 'The Admin', email: 'admin@example.com', role: 'admin' },
]
const OLGA = { id: 'r1', user_id: 1, display_name: 'Olga Owner', user_email: 'olga@example.com', role_id: null, kind: 'primary', drift_state: 'no_role', shared: true }
const BOB = { id: 'r2', user_id: 2, display_name: 'Bob Ray', user_email: 'bob@example.com', role_id: null, kind: 'approver', drift_state: 'no_role', shared: true }
const CAT = { id: 'r3', user_id: 3, display_name: 'Cat Moe', user_email: 'cat@example.com', role_id: null, kind: 'viewer', drift_state: 'no_role', shared: false }
const PEOPLE = () => [
  { email: 'bob@example.com', username: 'bob@example.com', role: 'operator', status: 'active' },
]

const RIGHTS = "From their next message the agent stops running commands for them."
const STAYS_SHARED = 'The agent stays shared with them.'

let roster
let lookupDown
function jwtFor(sub) {
  const b64 = (o) => btoa(JSON.stringify(o)).replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_')
  return `${b64({ alg: 'HS256' })}.${b64({ sub })}.sig`
}

function render({ admin = false, people = PEOPLE(), reloadPeople = vi.fn(async () => {}) } = {}) {
  const auth = useAuthStore()
  auth.user = admin
    ? { role: 'admin', email: 'admin@example.com' }
    : { role: 'creator', email: 'olga@example.com' }
  auth.token = jwtFor(admin ? 'admin' : 'olga@example.com')
  auth.profileVerified = true
  auth.isAuthenticated = true
  const ent = useEnterpriseStore()
  ent.enterpriseFeatures = ['assignments']
  ent.featureFlagsLoaded = true
  const w = mount(AgentAssignmentsSection, {
    props: { agentName: AGENT, people, reloadPeople, agentOwner: 'olga@example.com' },
    attachTo: document.body,
  })
  return { w, reloadPeople }
}

const q = (w, id) => w.find(`[data-testid="${id}"]`)
const rowFor = (w, name) => w.findAll('li').find((li) => li.text().includes(name))
const refused = (status, detail) => Object.assign(new Error(String(status)), { response: { status, data: { detail } } })
const dialog = () => document.body.querySelector('[data-testid="confirm-dialog"]')
const dialogText = () => document.body.querySelector('[data-testid="confirm-dialog-message"]')?.textContent.trim()
const dialogTitle = () => document.body.querySelector('[data-testid="confirm-dialog-title"]')?.textContent.trim()
async function clickInDialog(testid) {
  document.body.querySelector(`[data-testid="${testid}"]`).click()
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  for (const fn of [...Object.values(api), ...Object.values(ax)]) fn.mockReset()
  roster = { agent_name: AGENT, assignments: [OLGA, BOB, CAT], mine: null, primary: 'Olga Owner', can_seat: true }
  lookupDown = false
  api.get.mockImplementation(async (url, cfg) => {
    if (url === '/api/users') throw refused(403, 'Admin access required')
    if (url.endsWith('/candidates')) {
      if (lookupDown) throw new Error('Network Error')   // no response: the lookup is down
      const held = (kind) => roster.assignments.filter((a) => a.kind === kind).map((a) => a.user_id)
      return { data: candidateAnswer(PEOPLE_ROWS, held)(cfg?.params).map((r) => ({ ...r, role: null })) }
    }
    if (url.endsWith('/canon/roles')) return { data: { roles: [], reason: 'no_canon', message: 'none' } }
    return { data: roster }
  })
  api.post.mockResolvedValue({ data: {} })
  api.patch.mockResolvedValue({ data: {} })
  api.delete.mockResolvedValue({ data: {} })
  ax.post.mockResolvedValue({ data: {} })
})

afterEach(() => { document.body.innerHTML = '' })

describe('what the owner sees', () => {
  it('the seat controls, from the server\'s can_seat — but not the seat the agent itself holds', async () => {
    const { w } = render()
    await flushPromises()
    expect(q(w, 'assignment-add-form').exists()).toBe(true)
    expect(rowFor(w, 'Bob Ray').find('[data-testid="assignment-kind"]').exists()).toBe(true)
    expect(rowFor(w, 'Bob Ray').find('[data-testid="assignment-remove"]').exists()).toBe(true)
    expect(q(w, 'assignment-replace').exists()).toBe(true)
    expect(q(w, 'assignments-holder').exists()).toBe(false)
    expect(q(w, 'assignments-readonly-note').exists()).toBe(false)
    expect(api.get).not.toHaveBeenCalledWith('/api/users')
  })

  it('stays read-only when the module does not say it may seat (an older module)', async () => {
    delete roster.can_seat
    const { w } = render()
    await flushPromises()
    expect(q(w, 'assignment-add-form').exists()).toBe(false)
    expect(q(w, 'assignment-remove').exists()).toBe(false)
    expect(q(w, 'assignment-replace').exists()).toBe(false)
    expect(q(w, 'assignments-readonly-note').text())
      .toBe('Only the agent\'s owner or an instance admin can change who this agent serves.')
  })

  it('says under Add what a seat gives', async () => {
    const { w } = render()
    await flushPromises()
    expect(q(w, 'assignments-seat-gives').text()).toBe(
      'Primary, approver and collaborator get this agent in full: it can run commands for them. '
      + 'A viewer gets nothing extra. Settings › Guardrails turns this off.')
  })

  it('warns on a row the agent is not shared with, from the server, and offers the share', async () => {
    const { w } = render()
    await flushPromises()
    expect(rowFor(w, 'Olga Owner').find('[data-testid="assignment-not-shared"]').exists()).toBe(false)
    expect(rowFor(w, 'Bob Ray').find('[data-testid="assignment-not-shared"]').exists()).toBe(false)
    const cat = rowFor(w, 'Cat Moe')
    expect(cat.find('[data-testid="assignment-not-shared"]').text()).toContain('Not shared with Cat Moe')
    await cat.find('[data-testid="assignment-share"]').trigger('click')
    await flushPromises()
    expect(ax.post).toHaveBeenCalledWith(SHARE, { email: 'cat@example.com' }, expect.anything())
  })

  it('names the right no-primary consequence', async () => {
    roster = { ...roster, assignments: [BOB] }
    const { w } = render()
    await flushPromises()
    expect(q(w, 'assignments-no-primary').text()).toBe(
      "This agent has no primary. Its asks and approvals go to the owner, who can't approve a gated skill they asked for themselves.")
  })
})

describe('the owner adds a person: share first, then seat, one click', () => {
  it('shares the agent, then writes the seat', async () => {
    const { w, reloadPeople } = render()
    await flushPromises()
    await q(w, 'add-kind').setValue('collaborator')
    await pickPerson(w, 'add-user', 'ca', 'Cat Moe')
    await q(w, 'assignment-add-form').trigger('submit')
    await flushPromises()
    expect(ax.post).toHaveBeenCalledWith(SHARE, { email: 'cat@example.com' }, expect.anything())
    expect(api.post).toHaveBeenCalledWith(BASE, { user_id: 3, kind: 'collaborator' })
    expect(ax.post.mock.invocationCallOrder[0]).toBeLessThan(api.post.mock.invocationCallOrder[0])
    expect(reloadPeople).toHaveBeenCalled()
  })

  it('a failed share seats nobody and says why', async () => {
    ax.post.mockRejectedValueOnce(refused(403, 'This operation requires an interactive session'))
    const { w } = render()
    await flushPromises()
    await pickPerson(w, 'add-user', 'ca', 'Cat Moe')
    await q(w, 'assignment-add-form').trigger('submit')
    await flushPromises()
    expect(api.post).not.toHaveBeenCalled()
    expect(w.text()).toContain('This operation requires an interactive session')
  })

  it('shared, but the seat refused: says both', async () => {
    api.post.mockRejectedValueOnce(refused(409, 'That assignment already exists, or this agent already has a primary human.'))
    const { w } = render()
    await flushPromises()
    await pickPerson(w, 'add-user', 'ca', 'Cat Moe')
    await q(w, 'assignment-add-form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain('Shared with Cat Moe, but not added: That assignment already exists, or this agent already has a primary human.')
  })

  it('an admin keeps today\'s order: the seat, then the share', async () => {
    api.get.mockImplementation(async (url, cfg) => {
      if (url === '/api/users') return { data: PEOPLE_ROWS }
      if (url.endsWith('/candidates')) return { data: candidateAnswer(PEOPLE_ROWS)(cfg?.params) }
      if (url.endsWith('/canon/roles')) return { data: { roles: [], reason: 'no_canon', message: 'none' } }
      return { data: roster }
    })
    const { w } = render({ admin: true })
    await flushPromises()
    await q(w, 'add-kind').setValue('viewer')
    await pickPerson(w, 'add-user', 'ca', 'Cat Moe')
    await q(w, 'assignment-add-form').trigger('submit')
    await flushPromises()
    expect(api.post.mock.invocationCallOrder[0]).toBeLessThan(ax.post.mock.invocationCallOrder[0])
  })

  it('tells the owner who to ask when nobody matches', async () => {
    const { w } = render()
    await flushPromises()
    await typePerson(w, 'add-user', 'zz')
    expect(w.text()).toContain('No account on this instance matches “zz”. Ask an admin to give them one, then add them here.')
  })

  it('offers a retry, not an empty list, when the lookup is down', async () => {
    lookupDown = true
    const { w } = render()
    await flushPromises()
    await typePerson(w, 'add-user', 'ca')
    expect(q(w, 'add-user-select').exists()).toBe(false)
    expect(q(w, 'assignments-lookup-down').text()).toContain("Couldn't look people up. Try again.")
    lookupDown = false
    await q(w, 'assignments-lookup-down').find('button').trigger('click')
    await flushPromises()
    expect(q(w, 'add-user').exists()).toBe(true)
  })
})

describe('every Remove asks first', () => {
  it('Cancel writes nothing', async () => {
    const { w } = render()
    await flushPromises()
    await rowFor(w, 'Bob Ray').find('[data-testid="assignment-remove"]').trigger('click')
    await flushPromises()
    expect(dialog()).not.toBeNull()
    expect(dialogTitle()).toBe('Remove Bob Ray as approver?')
    await clickInDialog('confirm-dialog-cancel')
    expect(api.delete).not.toHaveBeenCalled()
  })

  it('Remove removes', async () => {
    const { w } = render()
    await flushPromises()
    await rowFor(w, 'Bob Ray').find('[data-testid="assignment-remove"]').trigger('click')
    await flushPromises()
    await clickInDialog('confirm-dialog-confirm')
    expect(api.delete).toHaveBeenCalledWith(`${BASE}/r2`)
  })

  it('the primary has a Remove too, and the confirm says where its asks go', async () => {
    roster = { ...roster, assignments: [{ ...BOB, id: 'r9', kind: 'primary' }, CAT] }
    const { w } = render()
    await flushPromises()
    await q(w, 'assignment-primary').find('[data-testid="assignment-remove"]').trigger('click')
    await flushPromises()
    expect(dialogTitle()).toBe('Remove Bob Ray as primary?')
    expect(dialogText()).toBe(
      "Until someone else is primary, this agent's asks and approvals go to its owner, who can't approve a gated skill they asked for themselves. "
      + `${RIGHTS} ${STAYS_SHARED}`)
    await clickInDialog('confirm-dialog-confirm')
    expect(api.delete).toHaveBeenCalledWith(`${BASE}/r9`)
  })

  it('an approver: the approvals already waiting stay with them, and they can still answer them', async () => {
    const { w } = render()
    await flushPromises()
    await rowFor(w, 'Bob Ray').find('[data-testid="assignment-remove"]').trigger('click')
    await flushPromises()
    expect(dialogText()).toBe(`Approvals already waiting for them stay with them, and they can still answer them. ${RIGHTS} ${STAYS_SHARED}`)
  })

  it('a viewer: what they stop getting', async () => {
    roster = { ...roster, assignments: [OLGA, BOB, { ...CAT, shared: true }] }
    const { w } = render()
    await flushPromises()
    await rowFor(w, 'Cat Moe').find('[data-testid="assignment-remove"]').trigger('click')
    await flushPromises()
    expect(dialogText()).toBe(`They no longer get what this agent sends to its viewers. ${STAYS_SHARED}`)
  })

  // A seat without a share gives nothing, and there is no share to stay: a
  // row the agent is not shared with keeps only the title and its kind's line.
  it('a row the agent is not shared with: neither the commands line nor "stays shared"', async () => {
    const BOB_UNSHARED = { ...BOB, shared: false }
    const PRIMARY_UNSHARED = { ...OLGA, id: 'r7', user_id: 3, display_name: 'Cat Moe', user_email: 'cat@example.com', shared: false }
    roster = { ...roster, assignments: [PRIMARY_UNSHARED, BOB_UNSHARED, { ...CAT, id: 'r8', user_id: 9, display_name: 'Vic Ory', user_email: 'vic@example.com' }] }
    const { w } = render({ people: [] })
    await flushPromises()
    const expected = [
      [q(w, 'assignment-primary'), 'Remove Cat Moe as primary?',
        "Until someone else is primary, this agent's asks and approvals go to its owner, who can't approve a gated skill they asked for themselves."],
      [rowFor(w, 'Bob Ray'), 'Remove Bob Ray as approver?',
        'Approvals already waiting for them stay with them, and they can still answer them.'],
      [rowFor(w, 'Vic Ory'), 'Remove Vic Ory as viewer?',
        'They no longer get what this agent sends to its viewers.'],
    ]
    for (const [row, title, text] of expected) {
      await row.find('[data-testid="assignment-remove"]').trigger('click')
      await flushPromises()
      expect(dialogTitle()).toBe(title)
      expect(dialogText()).toBe(text)
      await clickInDialog('confirm-dialog-cancel')
    }
  })

  it('the same for an admin', async () => {
    api.get.mockImplementation(async (url) => {
      if (url === '/api/users') return { data: PEOPLE_ROWS }
      if (url.endsWith('/canon/roles')) return { data: { roles: [], reason: 'no_canon', message: 'none' } }
      return { data: roster }
    })
    const { w } = render({ admin: true })
    await flushPromises()
    await rowFor(w, 'Cat Moe').find('[data-testid="assignment-remove"]').trigger('click')
    await flushPromises()
    expect(dialogText()).toBe('They no longer get what this agent sends to its viewers.')
  })

  it('never says commands stop for the owner, an admin, or a person with another such seat', async () => {
    const ADMIN_ROW = { ...BOB, id: 'r5', user_id: 5, display_name: 'The Admin', user_email: 'admin@example.com', kind: 'collaborator' }
    const BOB_TWICE = { ...BOB, id: 'r6', kind: 'collaborator' }
    roster = { ...roster, assignments: [OLGA, BOB, BOB_TWICE, ADMIN_ROW] }
    const people = [...PEOPLE(), { email: 'admin@example.com', username: 'admin', role: 'admin', status: 'active' }]
    const { w } = render({ people })
    await flushPromises()
    for (const [row, name] of [[q(w, 'assignment-primary'), 'Olga'], [rowFor(w, 'The Admin'), 'admin'], [w.findAll('[data-testid="assignment-row"]').find((r) => r.text().includes('Bob Ray')), 'Bob']]) {
      await row.find('[data-testid="assignment-remove"]').trigger('click')
      await flushPromises()
      expect(dialogText(), name).not.toContain(RIGHTS)
      await clickInDialog('confirm-dialog-cancel')
    }
  })

  it('an admin is asked too', async () => {
    api.get.mockImplementation(async (url) => {
      if (url === '/api/users') return { data: PEOPLE_ROWS }
      if (url.endsWith('/canon/roles')) return { data: { roles: [], reason: 'no_canon', message: 'none' } }
      return { data: roster }
    })
    const { w } = render({ admin: true })
    await flushPromises()
    await rowFor(w, 'Cat Moe').find('[data-testid="assignment-remove"]').trigger('click')
    await flushPromises()
    expect(api.delete).not.toHaveBeenCalled()
    expect(dialog()).not.toBeNull()
  })
})

describe('a coded refusal is read in its own words', () => {
  it('writeError reads detail.message', () => {
    const err = refused(422, { code: 'cannot_seat_person', message: 'Share it with them first.' })
    expect(writeError(err, 'x')).toBe('Share it with them first.')
  })
})
