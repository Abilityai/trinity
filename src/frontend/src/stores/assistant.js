/**
 * The assistant panel's store.
 *
 * The assistant runs on Trinity's side. This store carries one conversation
 * to it through the instance's backend (`/api/enterprise/assistant/*`), which
 * also runs whatever the assistant needs to look up, as the signed-in admin.
 * On a build without those routes they answer 404/403, `absent` stays true and
 * the panel is never offered.
 *
 * Nothing is sent anywhere until the person sends a message. Reading the
 * status does not contact Trinity for an instance that never has.
 *
 * A turn is a few short requests, not one long one: each answer is either the
 * reply or "working", with a line saying what is being looked at.
 *
 * A change the assistant proposes is a card the person confirms; the page
 * makes it and reads it back (utils/assistantCards.js). The allowance and the
 * plan are whatever the gateway reports; nothing here counts or caches them.
 */
import { defineStore } from 'pinia'
import api from '../api'
import { track } from '../utils/productAnalytics'
import { pressWorkflows } from '../utils/assistantWorkflows'
import { workflowsLabel } from '../utils/assistantCards'
import { useOnboardingStore } from './onboarding'
import { buildContext, buildFleet, describePage } from '../utils/assistantContext'
import { acceptCards, agentWords, buildOutcome, builtAgain, cardAgents, CARD_ACTIONS, cardButton, cardLabel, cardNote, CLAUDE_KINDS, claudeCard, claudeReadBack, claudeSwitchFor, credentialLine, outcomeLine, readBackOutcome, runCard, stalledOutcome, switchingWords, switchProgress, builtBeforeReload, USE_CLAUDE_TIMEOUT_MS, useClaude, validBuild, webLink, withBrain } from '../utils/assistantCards'
import { useAgentsStore } from './agents'
import { useNetworkStore } from './network'
import { useAuthStore } from './auth'
import { useEnterpriseStore } from './enterprise'
import { useFirstRunStore } from './firstRun'
import { examplesOutOfSight, examplesShownOnRequest, examplesToHide, firstResultSeen, inFirstSession, markFirstResultSeen, resultPath } from '../utils/firstSession'
import { markPrivateOffer, privateLine } from '../utils/privateAccess'
import { usePrivateAccessStore } from './privateAccess'
import { BRAIN_SETUP_MESSAGE, brainButton, brainContext, brainLabel, brainLine, brainNote, brainOfferAnswered, chiefWords, markBrainOffer, offerable, readyWords } from '../utils/companyBrain'

export const FEATURE_ID = 'assistant'

const BASE = '/api/enterprise/assistant'
const STEP_TIMEOUT_MS = 260000
const WORKFLOWS_FEATURE = 'workflow_runs'   // ent#1756: the same entitlement the workflow pages are gated by
const BUILD_TIMEOUT_MS = 600000
const BUILD_POLL_MS = 5000       // ent#1449: a build the reload caught, read back from the instance's agents
const BUILD_STILL_MS = 60000     // the same few of its agents there for this long: the build is over (none there waits for BUILD_TIMEOUT_MS)
const MAX_STEPS = 40
const SAID_CHARS = 400           // ent#1760: the most of a tool's answer a card shows and the assistant is told

/** A tool's answer as a card says it: whole, or cut with a mark so a cut never reads as the whole answer. */
function shortSaid(content) {
  const said = String(content || '')
  return said.length > SAID_CHARS ? `${said.slice(0, SAID_CHARS - 1).trimEnd()}…` : said
}
const JOB_POLL_MS = 4000
const RUN_FIRST_POLL_MS = 1500   // a short run is over before the first slow poll
// ent#1460: the instance answering "no such run" for this long ends the following (not half an hour of "Starting…").
const RUN_LOST_MS = 60000
// A plain yes to a design that is waiting. Nothing longer: "yes but change the name" is a message.
const SAID_YES = /^(yes|yep|yeah|ok|okay|sure|go|go ahead|do it|build it|build|create it|create them|make it|please do|yes please|yes go ahead|ok build it|yes build it)[.! ]*$/i
const FOLLOWED = ['job', 'run']    // cards the page follows instead of asking about
// ent#1409: an execution's ending statuses, for the brain's setup run.
const BRAIN_ENDED = ['success', 'failed', 'cancelled', 'error', 'skipped']
// A turn waits this long for the brain's state, then goes without it (the read carries on).
export const BRAIN_TURN_BUDGET_MS = 2000
const BRAIN_READ_TIMEOUT_MS = 30000
// Until the person has opened the assistant once, the launcher says there is something to read.
const SEEN_KEY = 'trinity-assistant-seen'
const neverOpened = () => {
  try {
    return !localStorage.getItem(SEEN_KEY)
  } catch {
    return false
  }
}
const JOB_POLL_LIMIT = 450 // 30 minutes
const CLAUDE_POLL_MS = 5000      // ent#1419: a switch read back while its agents restart
const CLAUDE_FOLLOW_MS = 300000  // 5 minutes from the press, across reloads (the card's `since`)
const CLAUDE_STILL_MS = 30000    // nothing restarting and nothing moved on for this long: it is over
// trinity-enterprise#1330: right after setup the status can be read before the
// instance's account report has landed, and says so with `bind.state: 'pending'`.
// It is read again after each of these waits; after the last one the panel
// carries on with what it has, exactly as a status without the marker does.
const SETTLE_DELAYS_MS = [500, 1000, 2000, 4000]
const reportPending = (status) => status?.bind?.state === 'pending'
let settleRun = 0   // bumped by stopSettling(): a loop from an earlier run reads nothing more
// trinity-enterprise#1463: right after setup this instance has the registration on record while
// Trinity may not have received it yet, and refuses a turn (terms_required). A message refused so
// is shown waiting and sent again after each of these waits; then the panel says so and keeps it.
const HELD_RETRY_MS = [2000, 3000, 5000, 8000, 12000]
const HELD_STUCK = "Trinity hasn't finished setting up this instance yet, so your message wasn't sent. Send it again in a minute."
// The status says no hand-over is under way (none is due: DO_NOT_TRACK, for one), so a minute changes nothing.
const HELD_NOT_HANDED = "Trinity doesn't have this instance's registration, so your message wasn't sent. This instance isn't sending it to Trinity, so sending again won't help until it does."
// What is true once the tries run out, by the last status read: a hand-over under way, one refused, or none.
const heldStuck = (status) => {
  const bind = status?.bind
  if (bind?.state === 'pending') return HELD_STUCK
  if (typeof bind?.message === 'string' && bind.message.trim()) return bind.message
  return HELD_NOT_HANDED
}
const HELD_STOPPED = "Your message wasn't sent yet. Press Send now to send it."
let heldTry = 0
let heldRun = 0

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

let nextId = 1
const newId = () => `m${nextId++}`
let statusFlight = null

const detail = (error) => error?.response?.data?.detail
// trinity-enterprise#1320: the instance has the assistant off and its status says
// why, in its own words. The page words nothing: an `off` without a message is
// read as no assistant at all. While it is off nothing is sent, followed or kept.
const offOf = (state) => {
  const off = state.absent ? null : state.status?.off
  return off && typeof off.message === 'string' && off.message.trim() ? off : null
}
const turnedOff = (error) => detail(error)?.code === 'do_not_track'
// The client a follower reads through: a refusal saying the assistant is off is noted on `seen`.
const noting = (seen) => ({
  get: (...args) => api.get(...args).catch((error) => {
    if (turnedOff(error)) seen.off = true
    throw error
  }),
})
// trinity-enterprise#1406, #1415: a press whose answer did not come back may still have
// reached Trinity and run (ent#1463 saw a turn answered in full with no response at the
// browser). Every step of a turn goes under a turn id of its own, and the instance holds
// each step's answer under that id (ent#1615), so pressing the choice again sends the step
// whose answer was lost again, as it was, and gets that run instead of starting a second
// one. Lost: no response at all, a timeout, a timed-out or bare proxy status (a 502/503
// with no named code), or a step still running when the panel stopped following it.
// Trinity's named refusals, a 500, and its own coded 502s are answers: closed.
const NOT_REACHED = new Set([502, 503])
const answerLost = (error) => {
  if (stillRunning(error)) return true
  const status = error?.response?.status
  if (!status) return true
  return TIMED_OUT.has(status) || (NOT_REACHED.has(status) && !detail(error)?.code)
}
const CHOICE_LOST = 'Trinity may already have your choice. Press it again to get its answer.'
const CHOICE_TOO_LATE = 'Too long has passed to press that choice again safely. Ask what happened before choosing again.'
// A change or feedback card whose press a reload interrupted: it may have run, and nothing can read it back.
const RELOAD_MAY_HAVE_RUN = 'The page reloaded before this answered, so it may have run. Check before doing it again.'
// The end of a lost press's offer: as long as the instance holds the lost step (HOLD_MS), from its start.
const pressEnds = (press) => (press?.step?.at || press?.at || 0) + HOLD_MS
// A step sent again keeps its first start: the instance holds it from then.
const keptStep = (before, step) => ({ path: step.path, body: step.body,
  at: before?.body?.turn_id && before.body.turn_id === step.body?.turn_id ? before.at : step.at || Date.now() })
// trinity-enterprise#1528 (a): a change whose press a reload interrupted, and whose read-back cannot be read now.
const RELOAD_UNREADABLE = "The page reloaded before this answered and couldn't read whether it took, so it may already have run."
const MADE_BEFORE_RELOAD = 'It was made before the page reloaded.'
// (b): a card confirmed in another tab of this browser, on the same conversation, is not sent again from this one.
const OTHER_TAB = 'This was confirmed in another tab, so it may already have run. Check before doing it again.'
const MADE_IN_OTHER_TAB = 'It was made in another tab.'
// Check again pressed while the other tab's request has not answered: nothing is read or sent, and it says why.
const OTHER_TAB_WAITING = "The other tab hasn't had its answer yet. Check again in a moment."
// (c): a Build whose agent list could not be read when its time ran out.
const BUILD_UNKNOWN = "Couldn't read this instance's agents when the build should have finished, so the result is unknown. Press Check again, or look on the Agents page."
// (d): the person's own message whose answer was lost, sent again as itself while the instance holds its step.
const MESSAGE_LOST = 'Trinity may already have your message. Send it again to get its answer.'
const MESSAGE_TOO_LATE = 'Too long has passed to send that message again safely. Ask what happened before sending it again.'
// Thrown instead of posting a step whose offer has ended: nothing is sent.
const TOO_LATE = Object.freeze({ tooLate: true })
// Each store keeps its own window timers (two panels in one page must not clear each other's).
const timerSets = new WeakMap()
const timersOf = (store) => {
  let timers = timerSets.get(store)
  if (!timers) timerSets.set(store, (timers = new Map()))
  return timers
}
// trinity-enterprise#1528 (b): every press is also written to this browser's storage, one key per card,
// so a second tab on the same conversation finds it, with the step it is waiting on. A card is known
// across tabs by the turn id of the step whose answer carried it and its place in that reply: message
// ids are counted per tab.
const PRESS_KEY = 'trinity-assistant-press:'
// Which tab wrote a press: an id kept in this tab's sessionStorage, so a reload of the same tab is still
// that tab and another tab never is. Read once per store, when its panel mounts.
const TAB_KEY = 'trinity-assistant-tab'
const tabs = new WeakMap()
const tabOf = (store) => {
  if (!tabs.has(store)) {
    let id = null
    try {
      id = sessionStorage.getItem(TAB_KEY)
      if (!id) sessionStorage.setItem(TAB_KEY, (id = newTurnId()))
    } catch { /* refused: this page load is its own tab */ }
    tabs.set(store, id || newTurnId())
  }
  return tabs.get(store)
}
// A change confirmed in another tab whose request has not answered yet, for as long as that request may run:
// nothing read back now could say whether it took.
const runningElsewhere = (record, tab) => Boolean(record) && record.tab !== tab && !record.settled
  && Date.now() - record.pressedAt < STEP_TIMEOUT_MS
const cardKey = (m, c) => (m?.turn && Array.isArray(m.cards) ? `${m.turn}:${m.cards.indexOf(c)}` : null)
function readShared(key) {
  try {
    const record = JSON.parse(localStorage.getItem(PRESS_KEY + key) || 'null')
    return record && typeof record.id === 'string' && typeof record.pressedAt === 'number' ? record : null
  } catch {
    return null
  }
}
function writeShared(key, record) {
  try {
    localStorage.setItem(PRESS_KEY + key, JSON.stringify(record))
    for (let i = localStorage.length - 1; i >= 0; i--) {       // a press a day old is let go
      const k = localStorage.key(i)
      if (k?.startsWith(PRESS_KEY) && !(Date.now() - readShared(k.slice(PRESS_KEY.length))?.pressedAt < KEEP_MS)) localStorage.removeItem(k)
    }
  } catch { /* refused or full: this tab presses as if it were the only one */ }
}
function patchShared(keys, id, patch) {
  for (const key of keys || []) {
    const record = readShared(key)
    if (record?.id === id) writeShared(key, { ...record, ...patch })
  }
}
// The record a press goes by: one another tab wrote for any of these cards, or `mine`, written now for
// each of them. `replace(had)`: a record found that this press may take over. The read and the write
// run under the browser's lock for the cards when it offers one (a secure context); without it they
// run unlocked.
async function claim(keys, mine, replace = () => false) {
  const run = () => {
    for (const key of keys) {
      const had = readShared(key)
      if (had && !replace(had)) return had
    }
    for (const key of keys) writeShared(key, mine)
    return mine
  }
  if (!keys.length) return mine
  const locks = typeof navigator === 'undefined' ? null : navigator.locks
  if (typeof locks?.request === 'function') {
    try {
      return await locks.request(PRESS_KEY + keys[0], run)
    } catch { /* no lock to be had: unlocked */ }
  }
  return run()
}

const words = (error, fallback) => {
  const d = detail(error)
  return (typeof d === 'string' ? d : d?.message) || fallback
}

// trinity-enterprise#1463: a first message seconds after setup met the gateway's handshake, was
// answered in full, and the browser's request got no response at all. Each send now carries a
// turn id; a send that got no answer is sent again with the same id, and the instance hands over
// the answer it already gave (not asked again, so not counted again), or says it is still on it.
const RECOVER_DELAYS_MS = [1000, 2000, 4000, 8000, 15000]
const RUNNING_POLL_MS = 3000
const lostOnTheWay = (error) => Boolean(error?.isAxiosError) && !error?.response
  && !['ECONNABORTED', 'ETIMEDOUT', 'ERR_CANCELED'].includes(error?.code)
const stillRunning = (error) => error?.response?.status === 409 && detail(error)?.code === 'turn_running'
function newTurnId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  return `t${Date.now().toString(36)}${Math.random().toString(36).slice(2, 12)}`
}
// trinity-enterprise#1615: a step (the message, and each continue after it) still running on Trinity is
// followed within Trinity's own limits (up to 14 model calls of up to 3 minutes each), never ended at
// STEP_TIMEOUT_MS: the instance answers `turn_running` for it, and asking again with the same turn id
// starts nothing. Past FOLLOW_LIMIT_MS from the step's start it is no longer followed while it runs.
// The instance holds a step's answer for HOLD_MS (`held.HELD_SECONDS`): a step kept that long is asked
// for once more on a reload or a return, whenever that is, and its answer comes back with its cards.
const FOLLOW_LIMIT_MS = 50 * 60000
const HOLD_MS = 24 * 3600 * 1000
const STILL_WORKING = 'Still working on it'
// `endBy` (ent#1415): the end of a lost press's offer; nothing of it is sent again after that.
async function postStep(path, body, onRunning, since = Date.now(), endBy = Infinity) {
  const until = Math.min(since + FOLLOW_LIMIT_MS, endBy)
  let lost = 0
  for (;;) {
    // trinity-enterprise#1528: checked right before every post, after whatever ran first (a wait, or the
    // fleet and brain reads): a repeat posted after the offer could reach an instance that no longer holds it.
    if (Date.now() >= endBy) throw TOO_LATE
    try {
      return await api.post(`${BASE}${path}`, body, { timeout: STEP_TIMEOUT_MS })
    } catch (error) {
      if (lostOnTheWay(error) && lost < RECOVER_DELAYS_MS.length && Date.now() + RECOVER_DELAYS_MS[lost] < endBy) {
        await wait(RECOVER_DELAYS_MS[lost++])
      } else if (stillRunning(error) && Date.now() < until) {
        onRunning?.()
        await wait(RUNNING_POLL_MS)
      } else {
        throw error
      }
    }
  }
}

// trinity-enterprise#1460: why a turn got no answer, when the answer carries no words of its own.
// Only a request that got no answer at all is about the connection.
const TIMED_OUT = new Set([408, 504, 522, 524])
const STEP_MINUTES = Math.floor(STEP_TIMEOUT_MS / 60000)
function turnWords(error, { offered = false } = {}) {
  // trinity-enterprise#1463: postTurn only lets a `turn_running` through once it has stopped
  // waiting, so the 409's own words ("the answer will show here") would be untrue by now.
  // ent#1528: never beside a Send again, which sends a message as itself, not as a new one.
  if (stillRunning(error)) {
    return 'Trinity is still working on that message, and this panel stopped waiting for it. '
      + (offered ? 'Wait a minute, then ask what it did.' : 'Wait a minute, then ask what it did. Sending it again counts as a new message.')
  }
  const d = detail(error)
  const own = typeof d === 'string' ? d : d?.message
  if (own) return own
  const status = error?.response?.status
  if (status && TIMED_OUT.has(status)) {
    return `Trinity took too long to answer (error ${status}), so the answer was lost on the way. It may have done part of it: ask what it did before sending that again.`
  }
  if (status) return `Trinity answered with an error (error ${status}) instead of a reply. Try again in a moment; if it keeps happening, tell the Trinity team.`
  if (['ECONNABORTED', 'ETIMEDOUT'].includes(error?.code)) {
    return `The assistant didn't answer within ${STEP_MINUTES} minutes, so this panel stopped waiting. It may still have done some of it: ask what it did before sending that again.`
  }
  if (!error?.isAxiosError) return 'Something went wrong in this page while handling the answer. Reload the page and try again; the conversation is kept.'
  return "Couldn't reach the assistant. Check your connection and try again."
}

// trinity-enterprise#1528: why the person's own message lost its answer, said beside Send again. Only the
// cause: advice to try again or to ask first would send a new turn, where Send again repeats this one.
function lostCause(error) {
  const status = error?.response?.status
  if (status && TIMED_OUT.has(status)) return `Trinity took too long to answer (error ${status}), so the answer was lost on the way.`
  if (status) return `Trinity answered with an error (error ${status}) instead of a reply.`
  if (['ECONNABORTED', 'ETIMEDOUT'].includes(error?.code)) return `The assistant didn't answer within ${STEP_MINUTES} minutes, so this panel stopped waiting.`
  return 'The connection dropped before the answer arrived.'
}

// The conversation is kept in this browser so a reload does not lose it, or the
// builds and runs being followed. A day old, it is let go.
const KEEP_KEY = 'trinity-assistant-conversation'
const KEEP_MS = 24 * 3600 * 1000
const KEEP_MESSAGES = 80

/**
 * ent#1647: the first sentence of a run's outcome line, the one the panel shows as a note (the
 * rest is for the assistant). The agent as the screens name it and no execution id. A full stop
 * inside the title is dropped, so the note is never cut short in the middle of it.
 */
const whole = (text) => String(text).replace(/[.!?](?=\s)/g, '')
function shownRun(state, title, agent) {
  return `${state}: “${whole(title || 'The run')}” on ${whole(agent)}.`
}

/**
 * ent#1647: a card's outcome as the assistant is told it. Its first sentence, the note the panel
 * shows, names agents by their label; right after it the assistant is told their short names,
 * so two agents with the same label are never confused. A name the label already says is not repeated.
 */
function toldAbout(entry, line) {
  const names = cardAgents(entry.card).filter((n) => !String(entry.label).includes(n))
  if (!names.length) return line
  const said = ` ${names.length === 1 ? 'Agent' : 'Agents'}: ${names.join(', ')}.`
  const end = line.indexOf(`${entry.label}.`)
  if (end < 0) return `${line}${said}`
  const at = end + String(entry.label).length + 1
  return `${line.slice(0, at)}${said}${line.slice(at)}`
}

// `stale`: the account is known but the terms it accepted are no longer the current ones.
const closedAccount = () => ({ step: null, email: '', devCode: '', terms: null, busy: false, error: '', stale: false })

// trinity-enterprise#1331: subscribing by code. The code goes to the instance's
// registered admin, whose address the panel only ever shows masked. Each named
// refusal is a sentence that says what to do next; the gateway's own words are
// the fallback for a code this list does not know.
const TOO_MANY_CODES = 'Too many codes have been sent for now. Wait a few minutes, then send a new code.'
const BY_CODE_REFUSALS = Object.freeze({
  wrong_code: "That code isn't right. Check the email and type it again, or send a new code.",
  code_expired: 'That code has expired. Send a new code and use that one.',
  too_many_attempts: 'Too many tries with that code. Send a new code to try again.',
  code_required: 'Enter the code from the email.',
  terms_required: 'Tick the subscription terms to continue.',
  terms_changed: 'The subscription terms changed while you were reading. Read the current terms below and tick them again.',
  register_first: "This instance is not registered yet, so no code can be sent. Its admin needs to register it before anyone can subscribe.",
  unknown_instance: "Trinity doesn't recognise this instance, so no code can be sent. Its admin needs to register it again before anyone can subscribe.",
  workspace_only: "This account can't subscribe the instance. Ask this instance's admin to sign in and subscribe.",
  subscription_key_refused: "Subscribing needs a person signed in, not a key. Sign in to Trinity in this browser as the instance's admin, then subscribe.",
  invalid_ip: "Trinity couldn't record where this request came from, so the subscription didn't start. Press Confirm to try again; if it happens again, contact Trinity support.",
  invalid_who: "Trinity couldn't record who accepted the terms, so the subscription didn't start. Press Confirm to try again; if it happens again, contact Trinity support.",
  code_limit: TOO_MANY_CODES,
  address_limit: TOO_MANY_CODES,
  email_limit: TOO_MANY_CODES,
  email_off: "Trinity can't send email right now, so no code was sent. Try again later.",
  email_failed: "The code couldn't be sent. Try again in a moment.",
  // trinity-enterprise#1698: starting a paid subscription.
  already_on_plan: 'This instance is already on a plan, so there is nothing to start.',
  invalid_gold_support: "Trinity couldn't read that request, so the subscription didn't start. Try again; if it happens again, contact Trinity support.",
  payment_provider_unavailable: "The payment page couldn't be reached just now, so nothing was started. Try again in a moment.",
  start_in_progress: 'A subscription for this instance is already being started. Finish paying in the tab that opened, or try again in a minute.',
  no_subscription: 'This instance has no subscription to change.',
  billing_not_wired: "Payments aren't set up on Trinity's side yet, so nothing can be changed here. Try again later.",
})

// ent#1698: the plan section. Which states offer the payment page and cancelling.
const PLAN_STATES = new Set(['pending', 'active', 'past_due', 'cancelling', 'ended'])
const MANAGE_STATES = new Set(['active', 'past_due', 'cancelling'])
const CANCEL_STATES = new Set(['active', 'past_due'])
// Refusals a new code or another press cannot fix: the panel offers neither.
const BY_CODE_DEAD_ENDS = new Set(['register_first', 'unknown_instance', 'workspace_only', 'subscription_key_refused', 'subscription_admin_only'])
const deadEnd = (error) => BY_CODE_DEAD_ENDS.has(detail(error)?.code)
// ent#1698: manage and cancel share the subscribing gate and its refusals; these
// say what was refused there (the plan), not subscribing.
const PLAN_REFUSALS = Object.freeze({
  register_first: 'This instance is not registered yet. Its admin needs to register it before the plan can be changed or cancelled.',
  too_many_requests: 'Too many tries for now. Wait a minute, then try again.',
})
const planWords = (error, fallback) => {
  const d = detail(error)
  if (d?.code === 'subscription_admin_only' && d.admin) {
    return `Only this instance's admin (${d.admin}) can change or cancel the plan. Ask them to sign in.`
  }
  return PLAN_REFUSALS[d?.code] || byCodeWords(error, fallback)
}
const TERMS_UNREAD = "The subscription terms couldn't be loaded. Try again in a moment."
const byCodeWords = (error, fallback) => {
  const d = detail(error)
  if (d?.code === 'subscription_admin_only') {
    return d.admin ? `Only this instance's admin (${d.admin}) can subscribe. Ask them to sign in and subscribe.` : words(error, fallback)
  }
  return BY_CODE_REFUSALS[d?.code] || words(error, fallback)
}
/** The address as the panel may show it: first letter and domain. Empty when there is none. */
export function maskAddress(value) {
  const [local, domain] = String(value || '').trim().split('@')
  return local && domain ? `${local[0]}•••@${domain}` : ''
}
const byCodeAccount = (fields = {}) => ({
  ...closedAccount(), byCode: true, subTerms: null, ticked: false, sentTo: '', expiresIn: null, resent: false, stuck: false, blocked: false, ...fields,
})


const LOW_MESSAGES = 5

/** The getting-started steps the person sees in the panel, for the assistant to steer by. Titles and ticks only. */
function setupSteps() {
  const setup = useOnboardingStore()
  if (!setup.visible) return {}
  return { setup: setup.items.slice(0, 12).map((i) => ({ title: String(i.title || '').slice(0, 80), done: Boolean(i.done) })) }
}

// Whether this browser session has already had the hello, opened or waved away.
const HELLO_KEY = 'trinity-assistant-hello'
function helloGiven() {
  try {
    return Boolean(sessionStorage.getItem(HELLO_KEY))
  } catch {
    return true      // storage refused: say nothing rather than say it on every page
  }
}
function markHelloGiven() {
  try {
    sessionStorage.setItem(HELLO_KEY, '1')
  } catch { /* it is simply offered again */ }
}

/** A date as the person reads it, day and month ("21 Dec"); empty when absent or unreadable. */
function dayOf(iso) {
  const at = iso ? new Date(iso) : null
  return at && !Number.isNaN(at.getTime()) ? at.toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) : ''
}

/** When the oldest use frees up, in words: "in about 3 hours", "on Friday". Empty when unknown or past. */
function backIn(resetsAt) {
  const at = resetsAt ? new Date(resetsAt) : null
  if (!at || Number.isNaN(at.getTime())) return ''
  const hours = Math.round((at.getTime() - Date.now()) / 3600000)
  if (hours < 0) return ''
  if (hours <= 1) return 'within the hour'
  return hours < 24 ? `in about ${hours} hours` : `on ${at.toLocaleDateString(undefined, { weekday: 'long' })}`
}

/**
 * trinity-enterprise#1645: how much of the period's included usage is used, in plain words. Usage is
 * counted by the work done, not by messages, so it can run out first; `usage` is absent on an older gateway.
 */
function usageWords(a) {
  const period = a.period_hours === 24 ? "today's" : a.period_hours === 168 ? "this week's" : "this period's"
  if (a.reached === 'spend' || a.usage === 'used') return `${period} included usage used`
  if (a.usage === 'low') return `most of ${period} included usage used`
  return ''
}

/**
 * trinity-enterprise#1876: the plans an instance can be on, by the name a person reads.
 * Any other value (no plan, a retired one, one this build does not know) is no plan.
 */
const PLAN_NAMES = Object.freeze({ start: 'Start', grow: 'Grow', scale: 'Scale' })
function planName(plan) {
  return typeof plan === 'string' && Object.hasOwn(PLAN_NAMES, plan) ? PLAN_NAMES[plan] : ''
}

/** ent#1697: a whole number of credits, as people write it ("4,200"). */
function creditCount(n) {
  return Math.max(0, Math.round(Number(n) || 0)).toLocaleString('en-US')
}

/**
 * ent#1697: the header line when the allowance is counted in credits; '' when it is not
 * (an older instance), so the line below reads as before. A trial has no reset: it shows the
 * end date its allowance still carries (the instance keeps it), else it ends when its credits
 * are used. A trial ended on its days is said by planLine before this. Nothing left: the
 * instance's own notice when it sends one. The cost of the last turn is not shown.
 */
function creditsLine(a, name) {
  const c = a?.credits
  if (!c || typeof c !== 'object' || typeof c.left !== 'number') return ''
  const plan = name ? `${name} · ` : ''
  const resets = dayOf(c.resets_at)
  const when = resets ? ` · resets ${resets}` : ''
  if (Math.round(c.left) <= 0) {
    const notice = typeof a.notice === 'string' ? a.notice.trim() : ''
    return notice ? `${plan}${notice}` : `${plan}No credits left${when}`
  }
  const left = creditCount(c.left)
  const noun = Math.round(c.left) === 1 ? 'credit' : 'credits'
  if (!name && c.resets_at == null) {
    const until = dayOf(a.trial_ends_at)
    if (until) return `${left} trial ${noun} left · until ${until}`
    if (typeof a.days_left === 'number') return `${left} trial ${noun} left · ${a.days_left} ${a.days_left === 1 ? 'day' : 'days'} left`
    return `${left} trial ${noun} left; the trial ends when they are used`
  }
  return `${plan}${left} ${noun} left${when}`
}

/** ent#1424: what the owner's own agent used of the same allowance, said once it used any. */
function agentUsed(a) {
  const n = a?.agent_messages_used
  return typeof n === 'number' && n > 0 ? ` · your agent used ${n}` : ''
}

/**
 * trinity-enterprise#1872: a build the panel read back is `agent_created`
 * from the assistant, with how many it made (never which). Once per card:
 * `counted` is kept with the conversation, so the read-back after a reload
 * does not count a build the page already counted.
 */
function countBuilt(entry, outcome) {
  if (entry.counted || !(outcome?.created > 0)) return false
  entry.counted = true
  track('agent_created', { source: 'assistant', created_count: outcome.created })
  return true
}

export const useAssistantStore = defineStore('assistant', {
  state: () => ({
    absent: false,       // 404/403 seen: no assistant on this build
    status: null,        // GET /status; null until first read
    statusError: '',
    settling: false,     // the status said the account report is still pending: it is being read again
    conversationId: null,
    messages: [],        // { id, role: 'user' | 'assistant' | 'note', content, cards? }
    sending: false,
    pendingStep: null,   // ent#1615: the step being followed ({ path, body, at, steps, saying }), kept so a reload picks it up and shows the progress
    pressing: null,      // ent#1415: the press whose steps are being sent, so a lost step can be pressed again
    lastStep: null,      // ent#1415: the latest step sent ({ path, body, at, press }), the one a lost answer belongs to
    activity: '',        // what is being looked at right now
    steps: [],           // every step of the turn in hand, in order
    saying: '',          // what it said it is about to do, while it does it
    startedAt: 0,        // when the turn in hand began
    panelOpen: false,    // set by the panel
    resizing: false,     // the panel's edge is being dragged: the page follows it without easing
    unread: neverOpened() ? 1 : 0,   // answers that arrived while the panel was closed; one to start with, on a first visit
    opening: '',         // a line the assistant opened with, told to it with the person's reply
    keptSince: undefined, // set for a conversation restored from this browser: when Trinity first knew the instance it was had with
    openingKey: '',      // which line that was, until Trinity has been told the person saw it
    corner: 'undecided', // which button the corner of the app holds: 'assistant', 'help', or not yet known (set by App.vue)
    peek: neverOpened(), // a first visit: the launcher says hello in a few words, until opened or waved away
    peekLift: 0, // px from the bottom of a phone screen for that hello, where the page keeps a row of its own above the corner button (the Grid's legend; set by the Dashboard). 0: the usual place
    checkedAt: 0,        // when the status was last read
    held: '',            // the message the limit stopped, to ask again after subscribing
    waiting: '',         // what the person wrote before agreeing to the terms; sent once they agree
    agreeing: false,
    agreeError: '',
    termsText: '',       // the trial's terms, read when the person asks to see them
    fullTermsText: '',   // the terms accepted at sign-in, read the same way
    termsError: '',
    sendError: '',
    limit: null,         // the allowance, when the last answer was "limit"
    account: closedAccount(),
    byCode: null,        // the module offers subscribing by code: null until Subscribe is first pressed (trinity-enterprise#1331)
    fleet: [],
    systemAgents: [],    // ent#1390: names of the instance's system agents, never named to the person
    openResult: '',      // ent#1355: a first result the page should open in front of the person (the panel does it)
    labels: {},          // ent#1409: agent name → the label the screens show
    brain: null,         // ent#1409: the company brain as the instance last said it: { agent, state, notes }
    brainReading: null,  // #4820: the brain read in flight, shared by every turn that asks while it runs
    brainFresh: false,   // whether `brain` still stands: false until read; read again when a set-up run ends, and next turn after a return to the dashboard
  }),

  getters: {
    available: (state) => !state.absent && Boolean(state.status?.available),
    /** ent#1320: `{ reason, message }` when the instance has the assistant off; else null. */
    off: (state) => offOf(state),
    // trinity-enterprise#1876: on Start, Grow or Scale; anything else is no plan.
    subscribed: (state) => Boolean(planName(state.status?.plan)),
    /** The plan's name ("Start", "Grow", "Scale"), or '' when the instance is on none. */
    planName: (state) => planName(state.status?.plan),
    /** ent#1876: the plan the status offers to subscribe to (`start` / `grow` / `scale`), or '' when it names none. */
    offeredPlan: (state) => (planName(state.status?.plan_offered) ? state.status.plan_offered : ''),
    offeredPlanName: (state) => planName(state.status?.plan_offered),
    // trinity-enterprise#1663: subscribing is offered only when Trinity says so
    // plainly. Off (prod, until legal clears the subscription terms), unknown or an
    // older module: no Subscribe button, no terms screen, no request is sent.
    // ent#1876: and only to a plan the status names; with none named nothing is offered
    // (there is no plan picker here).
    subscribing: (state) => state.status?.subscribing === true && Boolean(planName(state.status?.plan_offered)),
    /** ent#1698: 'given' (a plan Trinity gave), the subscription's status, or '' when there is no plan to show. */
    planState: (state) => {
      if (state.status?.billing === 'given') return planName(state.status?.plan) ? 'given' : ''
      const s = state.status?.subscription?.status
      return PLAN_STATES.has(s) ? s : ''
    },
    /** ent#1698: what the plan section says and offers. The notice is Trinity's words, as sent. */
    planSection() {
      const st = this.planState
      if (!st) return null
      const sub = this.status?.subscription || {}
      const name = planName(sub.plan) || planName(this.status?.plan) || 'Your plan'
      const notice = typeof sub.notice?.text === 'string' ? sub.notice.text : ''
      const next = dayOf(sub.next_payment_at)
      const lines = {
        given: `${name} — given to this instance by Trinity.`,
        pending: `${name} starts once your payment goes through.`,
        active: next ? `${name}. Next payment on ${next}.` : `${name}.`,
        past_due: `${notice ? '' : "Your last payment didn't go through. "}${name} is kept for now.`,
        cancelling: dayOf(sub.cancel_at) ? `${name} ends on ${dayOf(sub.cancel_at)}.` : `${name} is cancelled.`,
        ended: `Your ${name} plan has ended.`,
      }
      const can = st !== 'given' && sub.can_manage === true
      return { state: st, name, line: lines[st], notice: st === 'given' ? '' : notice, manage: can && MANAGE_STATES.has(st), cancel: can && CANCEL_STATES.has(st) }
    },
    /** ent#1698: the latest payment notice when it says a payment failed: its words, exactly as Trinity sent them; else ''. */
    paymentFailedText: (state) => {
      const notice = state.status?.subscription?.notice
      return notice?.kind === 'payment_failed' && typeof notice.text === 'string' ? notice.text : ''
    },
    // False only when the account is known and the terms it accepted are not the
    // current version. No current version to compare with: let Trinity decide.
    termsCurrent: (state) => {
      const s = state.status
      if (!s?.email || !s.terms?.version) return true
      return s.terms_accepted === s.terms.version
    },
    /** Someone at this instance has agreed to the trial's terms. Nothing is sent before that. */
    agreed: (state) => Boolean(state.status?.trial_terms?.accepted),
    /** How many builds and runs are being followed right now. */
    // ent#1320: none while the assistant is off. Its followers have stopped and left
    // their cards as they were, so the launcher must not say it is working.
    following: (state) => (offOf(state) ? 0 : state.messages.reduce((n, m) => n + (m.cards || []).filter((c) => c.state === 'making').length, 0)),
    /**
     * ent#1697: what the credits were spent on, one line each, in the words the instance sends
     * (its `label`, and how many when it says). No kind of spending is named here, so one the
     * panel has never heard of still shows. Empty when the allowance is not in credits.
     */
    creditsSpent: (state) => {
      if (offOf(state) || !state.status?.contacted || state.status.reachable === false) return []
      const list = state.status?.allowance?.credits?.spent_by
      if (!Array.isArray(list)) return []
      return list
        .filter((m) => m && typeof m.label === 'string' && m.label.trim() && Math.round(Number(m.spent) || 0) > 0)
        .map((m) => {
          const count = typeof m.count === 'number' && m.count > 0 ? `${creditCount(m.count)} ` : ''
          return `${creditCount(m.spent)} on ${count}${m.label.trim()}`
        })
    },
    /** One line for the header: the plan and what is left of the allowance. */
    planLine: (state) => {
      const s = state.status
      if (offOf(state)) return ''
      if (!s?.contacted) return 'Ask it anything about this instance'
      if (s.reachable === false) return "Can't reach Trinity right now"
      const a = s.allowance
      // ent#1876: an instance with no plan: the notice the status sends, as it came.
      if (a?.credits?.plan_needed === true) {
        const notice = typeof a.notice === 'string' ? a.notice.trim() : ''
        return notice || 'No plan yet'
      }
      const name = planName(s.plan)
      // The trial's other limit is its days (Abilityai/trinity-gateway#37); absent on an older gateway.
      // trinity-enterprise#1661: the date the trial ends, read live from the gateway; absent on an older one.
      const until = dayOf(a?.trial_ends_at)
      // ent#1697: ended on its days whatever its credits say, so this comes before the credits line.
      if (!name && a?.reached === 'days') return until ? `Free trial ended on ${until}` : 'Free trial ended'
      const credits = creditsLine(a, name)
      if (credits) return credits
      // ent#1876: on a plan without credits in the allowance, the plan's name; never "Free".
      if (name) return name
      if (!a) return 'Free'
      const days = typeof a.days_left === 'number'
        ? ` · ${a.days_left} ${a.days_left === 1 ? 'day' : 'days'} left${until ? `, until ${until}` : ''}` : ''
      const left = `Free · ${a.messages_left} ${a.messages_left === 1 ? 'message' : 'messages'} left`
      // trinity-enterprise#1645: the usage beside the true message count, never folded into it.
      const usage = usageWords(a)
      // Running low: say when more come back, before the limit says it for us.
      const back = a.messages_left <= LOW_MESSAGES || usage ? backIn(a.resets_at) : ''
      if (usage) return `${left} · ${usage}${back ? ` · more ${back}` : ''}${days}${agentUsed(a)}`
      if (back) return `${left} · more ${back}${days}${agentUsed(a)}`
      const period = a.period_hours === 24 ? 'today' : a.period_hours === 168 ? 'this week' : 'for now'
      return `${left} ${period}${days}${agentUsed(a)}`
    },
  },

  actions: {
    // One read at a time: App.vue's watch and the terms page's re-read after
    // acceptance (trinity-enterprise#1327) both ask, and must join one request.
    loadStatus() {
      if (!statusFlight) statusFlight = this._readStatus().finally(() => { statusFlight = null })
      return statusFlight
    },

    async _readStatus() {
      try {
        const { data } = await api.get(`${BASE}/status`)
        this.status = data
        this.statusError = ''
        this.checkedAt = Date.now()
        if (offOf(this)) {
          // ent#1320: off. Nothing is said or lit, and every follower stops at its next step.
          this.peek = false
          this.unread = 0
          return
        }
        this.greet(data?.nudge)
        this.dropStale()
        // trinity-enterprise#1645: a limit still in force is shown from the status too, so it and the
        // way to subscribe survive a reload. A turn's own answer stays authoritative while one is in hand.
        if (data?.allowance?.reached && !this.limit && !this.sending) this.limit = data.allowance
        if (reportPending(data) && !this.settling) this._settle()     // not awaited: the panel says it is finishing meanwhile
        // Nobody here has started with the assistant yet: it says hello once per
        // browser session until someone does, whatever this browser saw before.
        if (data?.available && !this.agreed && !this.panelOpen && !helloGiven()) {
          this.peek = true
          this.unread = Math.max(this.unread, 1)
        }
      } catch (error) {
        const code = error?.response?.status
        if (code === 404 || code === 403) {
          this.absent = true
          return
        }
        this.statusError = "Couldn't load the assistant. Check your connection and try again."
      }
    },

    /**
     * The account report was still pending when the status was read, so what it
     * says about the terms may be out of date. Read it again with backoff until
     * the marker is gone, or give up after the last wait and keep what was read.
     * A status without the marker never starts this (older backends included).
     */
    async _settle() {
      const run = ++settleRun
      this.settling = true
      try {
        for (const ms of SETTLE_DELAYS_MS) {
          await wait(ms)
          // Signed out, or the panel was torn down: no read without a credential.
          if (run !== settleRun || !useAuthStore().isAuthenticated) return
          await this.loadStatus()
          if (!reportPending(this.status)) return
        }
      } finally {
        if (run === settleRun) this.settling = false
      }
    },

    /** The panel is going away: the re-read loop, if one runs, stops before its next read. */
    stopSettling() {
      settleRun++
      this.settling = false
    },

    /**
     * The assistant speaks first: one line about the step worth taking next,
     * which Trinity gives once per stage. It shows as a message of its own and
     * lights the launcher; nothing is sent, and it costs the person nothing.
     */
    greet(nudge) {
      const text = typeof nudge?.text === 'string' ? nudge.text.trim().slice(0, 400) : ''
      if (!text || this.sending) return
      // ent#1355: the first session follows its own path; a stage line (connect a model in Settings) waits until it is over.
      if (inFirstSession(this.status, this.fleet, useFirstRunStore().seededAgents || [])) return
      const key = typeof nudge?.key === 'string' ? nudge.key : ''
      // Already on screen (a reload, a second sign-in, a re-read): said once, not again (trinity-enterprise#1356).
      if (this.messages.some((m) => m.opener && !m.local && ((key && m.key === key) || m.content === text))) return
      // Its own line takes the place of the page's hello; a local card message (ent#1616's open designs) stays.
      this.messages = this.messages.filter((m) => !(m.local && m.opener))
      this.messages.push({ id: newId(), role: 'assistant', content: text, opener: true, ...(key ? { key } : {}) })
      this.opening = text
      this.openingKey = key
      if (!this.panelOpen) this.unread += 1
      else this.sawOpening()
    },

    /**
     * A conversation this browser kept belongs to the Trinity record it was
     * had with. If Trinity has never heard from this instance, or first heard
     * from it at another time than the conversation was kept under, that
     * record is gone (a reset, another instance at the same address) and so is
     * everything the assistant knew: showing the old talk would be showing a
     * memory it does not have. Only ever judged on a real answer from Trinity.
     */
    dropStale() {
      const s = this.status
      if (!s?.available || this.keptSince === undefined) return
      // Kept without a time (it began before Trinity had said one): only "never heard of you" settles it.
      const gone = s.contacted === false || (s.reachable === true && s.since && this.keptSince && s.since !== this.keptSince)
      if (!gone) return
      this.keptSince = undefined
      if (this.sending) return
      this.newConversation()
      if (s.contacted === false) {
        try {
          sessionStorage.removeItem(HELLO_KEY)      // it is new here again: it may say hello again
        } catch { /* it simply stays quiet */ }
        if (!this.panelOpen) {
          this.peek = true
          this.unread = Math.max(this.unread, 1)
        }
      }
    },

    /**
     * The assistant starts the conversation with someone it does not know yet.
     * The page writes this line itself, so it needs nothing sent anywhere and
     * works before anyone has agreed to anything. The assistant is told it was
     * said, with the person's reply.
     */
    welcome(text) {
      if (this.messages.length || this.sending || !text || offOf(this)) return
      this.messages.push({ id: newId(), role: 'assistant', content: text, opener: true, local: true })
      this.opening = text
    },

    /**
     * trinity-enterprise#1416: the page's own hello, written again (the core
     * agents it names arrived after it was written). Only while it is still the
     * whole conversation: once anyone has said anything it is left as it was.
     */
    rewelcome(text) {
      const [m] = this.messages
      if (this.messages.length !== 1 || !m?.local || !m.opener || this.sending || !text || m.content === text) return
      m.content = text
      this.opening = text
    },

    /** The person waved the launcher's hello away without opening the panel. */
    dismissPeek() {
      this.peek = false
      markHelloGiven()
    },

    /**
     * Tell Trinity the person has seen the line it opened with, once. It stops
     * speaking first to someone who never looks, so it has to know who does.
     */
    sawOpening() {
      const key = this.openingKey
      if (!key || offOf(this)) return
      this.openingKey = ''
      api.post(`${BASE}/opened`, { key }).catch(() => { /* worth telling, never worth an error */ })
    },

    /** Read the status again when it has gone stale, so a next step can be said without a reload. */
    recheck() {
      if (this.absent || this.sending || this.panelOpen || !this.status?.contacted) return
      if (Date.now() - this.checkedAt < 10 * 60 * 1000) return
      this.checkedAt = Date.now()
      this.loadStatus()
    },

    /** The fleet as this person's session sees it. A failed read keeps the last one. */
    async refreshFleet() {
      const read = async (url, fallback) => {
        try {
          return (await api.get(url)).data ?? fallback
        } catch {
          return fallback
        }
      }
      const [agents, autonomy, schedules] = await Promise.all([
        read('/api/agents', null),
        read('/api/agents/autonomy-status', {}),
        read('/api/ops/schedules', {}),
      ])
      if (!Array.isArray(agents)) return this.fleet
      this.systemAgents = agents.filter((a) => a?.is_system && typeof a.name === 'string').map((a) => a.name)
      this.fleet = buildFleet(agents, autonomy, schedules?.schedules || [])
      // ent#1409: the names the Workspace shows (agentDisplayName), so the brain is called what the screen calls it.
      this.labels = Object.fromEntries(agents.filter((a) => typeof a?.display_label === 'string' && a.display_label.trim())
        .map((a) => [a.name, a.display_label.trim()]))
      return this.fleet
    },

    /**
     * trinity-enterprise#1390: the agents the person cannot see — the hidden
     * example agents and the system agents. Left out of every list the panel
     * shows them or tells the assistant.
     */
    outOfSight(fleet = this.fleet, { keepBrain = false } = {}) {
      const firstRun = useFirstRunStore()
      const examples = examplesOutOfSight(this.status, fleet, firstRun.seededAgents || [], examplesShownOnRequest(), firstRun.coreAgents || [])
      const kept = keepBrain ? this.coreIn(fleet) : []
      return new Set([...examples.filter((n) => !kept.includes(n)), ...this.systemAgents])
    },

    /**
     * trinity-enterprise#1416: the agents the install came with as the person's
     * team — the Chief of Staff, then the company brain — that are in `fleet`
     * and on the Grid. They go onto the Claude the person connects in the first
     * session, on the same card as their own agent (the ent#1408 rule,
     * extended to both). An instance that names no core agents falls back to
     * the brain alone, exactly as before.
     */
    coreIn(fleet = this.fleet) {
      const firstRun = useFirstRunStore()
      const named = [...(firstRun.coreAgents || []), firstRun.brainAgent].filter(Boolean)
      return [...new Set(named)].filter((n) => this._onGrid(n, fleet))
    },

    /** The Chief of Staff the install came with, when it is in `fleet` and on the Grid; else null. */
    chiefIn(fleet = this.fleet) {
      const brain = useFirstRunStore().brainAgent
      return this.coreIn(fleet).find((n) => n !== brain) || null
    },

    _onGrid(name, fleet) {
      const firstRun = useFirstRunStore()
      if (!name || !(fleet || []).some((a) => a?.name === name)) return false
      const seeded = firstRun.seededAgents || []
      const own = (fleet || []).filter((a) => a?.name && !seeded.includes(a.name)).length
      return !examplesToHide(this.status, seeded, own, examplesShownOnRequest(), firstRun.coreAgents || []).includes(name)
    },

    /**
     * trinity-enterprise#1408: the company brain the install seeded (Cornelius),
     * when it is in `fleet` and the Grid shows it; else null. It is part of the
     * product, not an example: it goes onto the Claude credential the person
     * connects, in the same card as their own agent. The other examples stay
     * out of sight. It is never named while the Grid keeps the examples off the
     * first screen (`examplesToHide`, before the person has an agent of their
     * own): the person would be told about an agent they cannot find.
     */
    brainIn(fleet = this.fleet) {
      const brain = useFirstRunStore().brainAgent
      return this._onGrid(brain, fleet) ? brain : null
    },

    /**
     * trinity-enterprise#1615: one step of a turn, sent and followed while Trinity still runs it. The
     * step is kept with the conversation until it ends, so a reload or a return picks its answer up.
     */
    async _step(path, body, at = Date.now(), endBy = Infinity) {
      // The progress made so far goes with it (operator ruling 2026-12-11): a reload shows it again.
      // ent#1415: so does the press it answers, so a step lost on the reload can be pressed again.
      const press = this.pressing ? { press: this.pressing } : {}
      this.pendingStep = { path, body, at, steps: this.steps.slice(-MAX_STEPS), saying: this.saying, ...press }
      this.lastStep = { path, body, at, ...press }
      // ent#1528: another tab pressing the same card goes on from the step this press waits on.
      if (this.pressing) this.shareStep(this.pressing, { path, body, at })
      this.keep()
      try {
        return await postStep(path, body, () => { this.activity = STILL_WORKING }, at, endBy)
      } finally {
        this.pendingStep = null
        this.keep()
      }
    },

    /** What follows a step's answer: the steps after it, then the reply and its cards, as after a send. */
    async _land(data, route, { shown = false, message = '', firstSession = false } = {}) {
      for (let step = 0; data.status === 'working' && step < MAX_STEPS; step++) {
        this.conversationId = data.conversation_id
        this.activity = (data.activity || []).join(' · ')
        this.steps.push(...(data.activity || []))
        if (data.text) this.saying = data.text
        ;({ data } = await this._step('/turn/continue', { conversation_id: data.conversation_id, turn_id: newTurnId() }))
      }
      this.conversationId = data.conversation_id || this.conversationId
      if (data.allowance && this.status) this.status = { ...this.status, contacted: true, reachable: true, allowance: data.allowance, plan: data.allowance.plan }

      if (data.status === 'limit') {
        this.limit = data.allowance || {}
        if (shown) this.held = message          // never reached the assistant: asked again once there is room
        return
      }
      this.held = ''
      if (data.status === 'working') {
        this.sendError = 'That took more steps than expected. Ask me to continue.'
        return
      }
      // It may have added a schedule: read again before checking cards
      // against the fleet, and let the page behind the panel catch up.
      const after = await this.refreshFleet()
      useAgentsStore().fetchAgents().catch(() => {})
      // ent#1390: a switch is never offered for an agent the person cannot see.
      // ent#1408: the company brain is not an example. In the first session it
      // goes on the same card as the person's own agent: `withBrain` adds it
      // (whether or not the assistant named it), and the kind check below drops
      // it again when it is already on that credential. Outside the first
      // session no example is out of sight unless the Grid hides them, and
      // then the brain is not named either (`brainIn`).
      const hidden = this.outOfSight(after)
      // ent#1416: the Chief of Staff goes on the same card as the brain.
      const core = firstSession ? this.coreIn(after) : []
      // ent#1663: an offer to subscribe is dropped while subscribing is not offered.
      const accepted = acceptCards(data.cards, after).filter((c) => c.action !== 'upgrade' || this.subscribing)
      // ent#1399: a switch names the kind the instance saved or holds, never the
      // assistant's guess, and only agents its confirm would be accepted for.
      const kinds = accepted.some((c) => c.action === 'use-claude') ? await this.claudeKinds() : {}
      const cards = accepted
        .map((c) => (c.action === 'use-claude' ? { ...c, agents: withBrain(c.agents.filter((n) => !hidden.has(n)), core) } : c))
        .map((c) => (c.action === 'use-claude' && c.agents.length > 0 ? claudeSwitchFor(c, kinds) : c))
        .filter((c) => c && (c.action !== 'use-claude' || c.agents.length > 0))
      const reply = {
        id: newId(),
        role: 'assistant',
        turn: this.lastStep?.body?.turn_id || null,      // ent#1528: what its cards are known by in every tab
        content: data.text || (cards.length ? '' : 'Done.'),
        cards: cards.map((card) => ({
          id: newId(), card, label: cardLabel(card, after, { firstSession }), note: cardNote(card, { firstSession, fleet: after, brain: this.brainIn(after), chief: this.chiefIn(after) }),
          button: cardButton(card, after, { firstSession }),
          state: FOLLOWED.includes(card.action) ? 'making' : 'open', reason: '', progress: '', picked: '',
          since: Date.now(), fraction: null,
          auto: false,       // a proposed build waits for the owner's click on Build; they can tick create-when-ready (ent#1343)
        })),
      }
      this.messages.push(reply)
      if (!this.panelOpen) this.unread += 1
      for (const entry of reply.cards) {
        if (entry.card.action === 'job') this.followJob(reply.id, entry.id, route)
        if (entry.card.action === 'run') this.followRun(reply.id, entry.id, route)
      }
    },

    /**
     * trinity-enterprise#1615: a step the page was following when it was reloaded or left. Asked
     * again with the same turn id, it starts nothing: its answer, or that it still runs, comes back.
     */
    async resume(step, route, { since = step?.at || Date.now(), endBy = Infinity } = {}) {
      if (this.sending || offOf(this) || !step?.path || !step?.body) return
      this.sending = true
      this.pressing = typeof step.press === 'string' ? step.press : null
      this.steps = Array.isArray(step.steps) ? step.steps.filter((x) => typeof x === 'string').slice(-MAX_STEPS) : []
      this.activity = this.steps.at(-1) || STILL_WORKING
      this.saying = typeof step.saying === 'string' ? step.saying : ''
      this.startedAt = since
      this.lastStep = null
      try {
        const { data } = await this._step(step.path, step.body, since, endBy)
        if (this.pressing) this.pressSettled(this.pressing)
        const fleet = await this.refreshFleet()
        const firstSession = inFirstSession(this.status, fleet, useFirstRunStore().seededAgents || [])
        await this._land(data, route, { firstSession })
      } catch (error) {
        if (error === TOO_LATE) return this.pressing && this.closePress(this.pressing)
        if (turnedOff(error)) return this.turnOff()
        this.sendError = turnWords(error, { offered: this.messages.some((m) => m.lost) })
        // ent#1415: a press whose step was lost again may be pressed again, as that step.
        if (this.pressing && answerLost(error)) this.pressLost(this.pressing, this.lastStep, error)
        else if (this.pressing) this.pressSettled(this.pressing)
      } finally {
        this.pressing = null
        this.sending = false
        this.activity = ''
        this.steps = []
        this.saying = ''
      }
    },

    /**
     * One turn. `shown` false sends a line the page wrote (a card's outcome):
     * it shows as a short note, not as something the person said, and it is
     * not counted against their messages. `press` (ent#1528): a choice press
     * another tab may share, whose first step goes under the press's own id
     * and with the message recorded for it. The person's own message is
     * recorded too (ent#1528), so a lost answer can be asked for again under
     * its step's id. Returns 'lost' when no answer came back and the turn may
     * have arrived.
     */
    async send(text, route, { shown = true, counted = shown, again = false, press = null } = {}) {
      const message = String(text || '').trim()
      if (!message || this.sending || offOf(this)) return
      // ent#1463: what the person sends replaces what is held. The pending retry is cancelled and
      // `waiting` cleared, so the same words never go twice and older words never go after newer ones.
      // `again` is the retry itself sending: it keeps its count of tries.
      if (shown && !again) {
        this.cancelHeld()
        this.waiting = ''
      }
      this.sendError = ''
      this.limit = null
      // ent#1528: the person moved on, so an earlier message whose answer was lost is not offered again.
      if (shown) this.closeLostMessages()
      // "yes, build it" said in words, with one design waiting: that is them pressing its button.
      const waitingBuild = shown && SAID_YES.test(message.trim()) ? this.openBuilds() : []
      if (waitingBuild.length === 1) {
        this.messages.push({ id: newId(), role: 'user', content: message })
        return this.answerCard(waitingBuild[0].messageId, waitingBuild[0].cardId, true, route)
      }
      // Answers already clicked on questions they then chose to write about go along
      // (a press carries them in its recorded message).
      const clicked = shown && !press ? this.clickedAnswers() : []
      if (shown) this.closeChoices()
      const sentId = newId()
      // ent#1528: the person's own message is recorded before it is sent, so a lost answer can be asked
      // for again under its step's id. A note and a press are not: a press is recorded on its cards.
      const record = shown && !press ? { id: newTurnId(), at: Date.now(), step: null, closed: false } : null
      this.messages.push({ id: sentId, role: shown ? 'user' : 'note', content: message, ...(record ? { record, lost: false } : {}) })
      if (record) {
        this.pressing = record.id
        this.lastStep = null
      }
      let offered = false
      const said = this.opening
      this.opening = ''
      this.sending = true
      this.activity = ''
      this.steps = []
      this.saying = ''
      this.startedAt = Date.now()
      let reached = false
      try {
        const fleet = await this.refreshFleet()
        const firstSession = inFirstSession(this.status, fleet, useFirstRunStore().seededAgents || [])
        // ent#1409: the assistant knows where the company brain stands, from the instance.
        // Never more than a short wait: a slow brain leaves the turn without it.
        const brainState = brainContext(await this.brainForTurn())
        // ent#1756: a turn never waits on the entitlements read. Known: the turn says workflow_cards
        // where the instance has workflows. Not known yet: the turn goes without it and the read is
        // started beside it (once per page load), so a slow or failed read never holds a message.
        const enterprise = useEnterpriseStore()
        if (!enterprise.featureFlagsLoaded) enterprise.loadFeatureFlags().catch(() => {})
        const { data } = await this._step('/turn', {
          turn_id: press?.id || newTurnId(),
          conversation_id: press ? press.conversationId : this.conversationId,
          message: press ? press.message : clicked.length ? `${clicked.join('\n')}\n${message}` : message,
          context: { ...buildContext(route, fleet.filter((a) => !this.outOfSight(fleet).has(a.name))), ...(said ? { said } : {}), ...setupSteps(),
            // trinity-enterprise#1355: the assistant leads this session and follows its script for it.
            ...(firstSession ? { first_session: true } : {}), ...(brainState ? { brain: brainState } : {}),
            // ent#1756: only where the instance has workflows; this page can draw their card.
            ...(enterprise.isEntitled(WORKFLOWS_FEATURE) ? { workflow_cards: true } : {}) },
          counted,
        })
        reached = true
        heldTry = 0
        if (record) this.pressSettled(record.id)
        // trinity-enterprise#1872: what the person sent arrived; a note the page sends on its own is not counted.
        if (shown) {
          track('assistant_message_sent')
          track('chat_sent', { surface: 'assistant' })
        }

        return await this._land(data, route, { shown, message, firstSession })
      } catch (error) {
        if (error === TOO_LATE) return 'late'
        const code = error?.response?.status
        if (detail(error)?.code === 'terms_required') {     // the terms changed, or were never agreed to here
          this.waiting = shown ? message : this.waiting
          this.messages = this.messages.filter((m) => !(m.role === 'user' && m.content === message))
          await this.loadStatus()
          // ent#1463: agreed here, so the terms box (the only place that showed `waiting`) stays
          // away. The panel shows it waiting and sends it again; while the status is being read
          // again, the settle watch sends it instead.
          if (shown && this.waiting && this.agreed && !this.settling) this._resendHeld(route)
          return
        }
        if (turnedOff(error)) {
          // ent#1320: the assistant was turned off after this page read the status.
          // The status says why; the panel is not hidden and no error is added to it.
          // A message refused before any step answered never reached the assistant:
          // it is taken out and the kept copy written once more, while that is still
          // allowed, so it does not come back unanswered if the switch is unset.
          if (!reached) {
            this.messages = this.messages.filter((m) => m.id !== sentId)
            this.keep()
          }
          await this.turnOff()
          return
        }
        if (code === 404 || code === 403) this.absent = true
        this.sendError = turnWords(error, { offered: this.messages.some((m) => m.lost) })
        // ent#1528: the person's own message is offered again only when its answer never reached the page;
        // a fault in this page had the answer.
        if (record && answerLost(error) && error?.isAxiosError && this.lastStep) {
          this.pressLost(record.id, this.lastStep, error)
          offered = true
        }
        if (answerLost(error)) return 'lost'
      } finally {
        if (record) {
          if (!offered) this.pressSettled(record.id)
          this.pressing = null
        }
        this.sending = false
        this.activity = ''
        this.steps = []
        this.saying = ''
        if (!this.status?.contacted && !offOf(this)) this.loadStatus()
      }
    },

    /**
     * ent#1320: a route answered that the assistant is off (the switch was set
     * after this page read the status). Read the status again, which says why.
     * Every follower stops at its next step; nothing more is sent.
     */
    turnOff() {
      return this.loadStatus()
    },

    /**
     * Follow a build in the making until it is a design or it has failed. When
     * it is done the card becomes the design's own Build card; either way the
     * assistant is told, once it is free to hear it.
     */
    async followJob(messageId, cardId, route) {
      const find = () => this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      const jobId = find()?.card.job_id
      const title = find()?.card.title
      let seen = null
      for (let i = 0; i < JOB_POLL_LIMIT; i++) {
        await wait(JOB_POLL_MS)
        const entry = find()
        if (!entry || entry.state !== 'making' || offOf(this)) return        // the conversation was cleared, or the assistant is off
        try {
          seen = (await api.get(`${BASE}/jobs/${encodeURIComponent(jobId)}`)).data
        } catch (error) {
          if (turnedOff(error)) return this.turnOff()
          continue                                            // a missed poll is not an outcome
        }
        if (offOf(this)) return
        entry.progress = seen.status === 'queued' ? 'Waiting for a builder'
          : `${seen.doing || 'Working'} (step ${Math.min(seen.steps_done + 1, seen.steps)} of ${seen.steps})`
        entry.fraction = seen.steps ? Math.min(1, (seen.steps_done || 0) / seen.steps) : null
        if (seen.discarded || seen.status === 'done' || seen.status === 'failed') break
      }
      const entry = find()
      if (!entry || entry.state !== 'making' || offOf(this)) return
      if (seen?.discarded) {
        // ent#1616: let go elsewhere (another tab, or the assistant). Not a failure, and nothing to tell the assistant.
        entry.state = 'discarded'
        entry.reason = 'It was discarded elsewhere. The build it held is free again.'
        this.keep()
        return
      }
      const made = seen?.status === 'done' ? validBuild(seen.card) : null
      // ent#1616: keep the job id, so the prepared design keeps its Discard however it got here.
      const design = made && jobId ? { ...made, job_id: jobId } : made
      let line
      if (design) {
        entry.card = design
        entry.label = cardLabel(design)
        entry.note = cardNote(design)
        entry.state = 'open'
        if (entry.auto) {
          // They ticked "create when ready" themselves: no second click.
          for (let i = 0; this.sending && i < 300; i++) await wait(1000)
          return this.answerCard(messageId, cardId, true, route)
        }
        line = `The design "${design.design.title}" is made and passed the standard's check. They now see it with a Build button; nothing is created until they click it, so it waits for their click.`
      } else {
        entry.state = 'refused'
        // trinity-enterprise#1860: the gateway's own sentence for why it failed, said for the owner; a gateway
        // without one gets a sentence that claims no check (a builder can stop before any check runs).
        entry.reason = seen?.status === 'failed' ? (seen.said || 'It could not be made.') : 'It took too long.'
        line = seen?.status === 'failed'
          ? `That didn't work: making "${title}". ${seen.reason}. ${seen.detail || ''}`.trim()
          : `Not sure it worked: making "${title}". It did not finish in time.`
      }
      await this.comeBack(line, route)
    },

    /**
     * Follow a run on an agent until it ends, then tell the assistant, which
     * reads the result and comes back to the person with it.
     */
    async followRun(messageId, cardId, route) {
      const find = () => this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      const { agent, execution_id: runId, title, fills } = find()?.card || {}
      let seen = null
      let firstResult = false
      let lost = false
      for (let i = 0; i < JOB_POLL_LIMIT; i++) {
        await wait(i < 5 ? RUN_FIRST_POLL_MS : JOB_POLL_MS)
        const entry = find()
        if (!entry || entry.state !== 'making' || offOf(this)) return
        try {
          seen = (await api.get(`${BASE}/runs/${encodeURIComponent(agent)}/${encodeURIComponent(runId)}`)).data
        } catch (error) {
          if (turnedOff(error)) return this.turnOff()      // ent#1320: off is not "no such run"
          // ent#1460: since when the instance has answered, in a row, that it has no such run.
          // Kept on the card, so a reload goes on with the same minute instead of starting a new one.
          if (error?.response?.status === 404) {
            if (!entry.missingSince) {
              entry.missingSince = Date.now()
              this.keep()
            }
            if (Date.now() - entry.missingSince >= RUN_LOST_MS) {
              lost = true
              break
            }
          } else if (entry.missingSince) {                   // any other answer breaks the row
            entry.missingSince = 0
            this.keep()
          }
          continue                                            // any other missed poll is not an outcome
        }
        if (entry.missingSince) {                             // found: the row is broken
          entry.missingSince = 0
          this.keep()
        }
        if (offOf(this)) return
        entry.progress = seen.status === 'queued' ? 'Waiting its turn' : 'Running'
        if (seen.ended) break
      }
      const entry = find()
      if (!entry || entry.state !== 'making' || offOf(this)) return
      if (lost) {
        // ent#1460: never "Starting…" without end. The card says so and offers to check again;
        // the assistant is told once, so it can read the run or its file itself and go on.
        entry.state = 'lost'
        entry.reason = "Trinity couldn't find this run for a minute, so this card can't tell whether it finished. The agent may still have done it."
        const told = entry.toldLost
        entry.toldLost = true
        this.keep()
        if (told) return
        return this.comeBack(`${shownRun("Couldn't follow", title, agentWords(agent, this.fleet))} I could not follow the run "${title}" on ${agent} (execution ${runId}): for a minute this instance answered that it has no such run. The person sees that the card could not follow it, with a button to check again. Look at the run or what it was to produce yourself and go on; do not wait for the card.`, route)
      }
      let line
      if (seen?.ended && seen.ok) {
        entry.state = 'done'
        entry.result = resultPath(agent, runId)
        // ent#1355: where the assistant leads, the first result opens in front of the person, once.
        // ent#1448: a knowledge file's write is not that result: the first task is still to come.
        if (this.status?.leads_setup && !fills && !firstResultSeen()) {
          markFirstResultSeen()
          this.openResult = entry.result
          firstResult = true
        }
        line = `${shownRun('Finished', title, agentWords(agent, this.fleet))} The run "${title}" on ${agent} finished (execution ${runId}). Read its result and tell the person what it produced.`
      } else if (seen?.ended) {
        entry.state = 'refused'
        entry.reason = seen.error || 'It failed.'
        line = `${shownRun("Didn't finish", title, agentWords(agent, this.fleet))} The run "${title}" on ${agent} failed (execution ${runId}). ${seen.error || ''} Say what went wrong and what would fix it.`.replace(/\s+/g, ' ')
      } else {
        entry.state = 'unsure'
        entry.reason = 'It is still going. Ask me about it later.'
        line = `${shownRun('Still going after half an hour', title, agentWords(agent, this.fleet))} The run "${title}" on ${agent} is still going after half an hour (execution ${runId}). I have stopped watching it.`
      }
      await this.comeBack(line, route)
      // ent#1409: the company brain is offered after the first result, never before it.
      if (firstResult) await this.offerBrain()
      // ent#1505: making the instance private is never offered here; the assistant shows it when the
      // person asks to connect their own agent (the gateway's private-access card), and Settings keeps it.
    },

    /** ent#1460: the person asked to check again on a run the card could not follow. */
    recheckRun(messageId, cardId, route) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      if (!entry || entry.state !== 'lost' || offOf(this)) return Promise.resolve()      // ent#1320: nothing followed while off
      Object.assign(entry, { state: 'making', reason: '', progress: '', since: Date.now(), missingSince: 0 })
      this.keep()
      return this.followRun(messageId, cardId, route)
    },

    /** ent#1420: the person said no to the offer. Kept; the public instance carries on as it is. */
    declinePrivate(messageId, cardId) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      markPrivateOffer('declined')
      if (entry) entry.state = 'declined'
      this.keep()
    },

    /** ent#1420: the person asked for private access; the assistant hears it, never the invitation. */
    async askedPrivate(route) {
      markPrivateOffer('accepted')
      const record = usePrivateAccessStore().record
      // ent#1510: the first sentence is the note the person sees; the rest is for the assistant. On the
      // own-tailnet method the person opens a Tailscale sign-in link, never an invitation.
      const opens = record?.method === 'own_tailnet' ? 'opening the Tailscale sign-in link' : 'opening the invitation'
      await this.comeBack(privateLine(record,
        `Asked: make this instance private. The person asked for it; the card walks them through installing Tailscale, ${opens}, checking the connection and closing the public door.`), route)
    },

    /** ent#1409: where the company brain stands, as the instance says it; null when it cannot be asked. */
    readBrain() {
      if (this.brainReading) return this.brainReading
      const reading = (async () => {
        try {
          // The instance bounds its own read at ~25 s; past that, nothing is coming.
          const { data } = await api.get('/api/onboarding/brain', { timeout: BRAIN_READ_TIMEOUT_MS })
          this.brain = data && typeof data.state === 'string' ? data : null
        } catch {
          this.brain = null
        }
        this.brainFresh = Boolean(this.brain)
        return this.brain
      })().finally(() => { if (this.brainReading === reading) this.brainReading = null })
      this.brainReading = reading
      return reading
    },

    /**
     * #4820: the brain's state for a turn, never holding the turn up. A state
     * still standing is used as it is; otherwise it is read, and a read not
     * back within BRAIN_TURN_BUDGET_MS leaves this turn without it (it lands
     * for the next one).
     */
    async brainForTurn() {
      if (this.brainFresh && this.brain) return this.brain
      let timer
      const late = new Promise((resolve) => { timer = setTimeout(() => resolve(null), BRAIN_TURN_BUDGET_MS) })
      try {
        return await Promise.race([this.readBrain(), late])
      } finally {
        clearTimeout(timer)
      }
    },

    /** The brain may have changed (a set-up run, or the person is back on the dashboard): read it again next time. */
    forgetBrain() {
      this.brainFresh = false
    },

    /** The brain's name as the screens show it. */
    brainName(agent) {
      return this.labels?.[agent] || agent
    },

    /**
     * ent#1409: one card that introduces the team the instance came with, once:
     * the company brain (drop a document) and the Chief of Staff (ent#1416: a
     * transcript or an email, and the person's name). Not when the person
     * already answered it (a "Not now" does not come back), and not when the
     * instance has neither (deleted, or never seeded).
     */
    async offerBrain() {
      if (brainOfferAnswered()) return
      const state = await this.readBrain()
      const chiefAgent = this.chiefIn()
      if (!offerable(state) && !chiefAgent) return
      const name = offerable(state) ? this.brainName(state.agent) : null
      const chief = chiefAgent ? this.brainName(chiefAgent) : null
      markBrainOffer('offered')
      const messageId = newId()
      const cardId = newId()
      // #4820: one set-up run per card, across reloads (Invariant #18).
      const card = { action: 'brain', agent: name ? state.agent : null, chief: chiefAgent, key: `brain-setup-${cardId}-${Date.now().toString(36)}` }
      this.messages.push({
        id: messageId,
        role: 'assistant',
        content: '',
        cards: [{
          id: cardId, card, label: brainLabel(name, chief), note: brainNote(name, state, chief), button: brainButton(state),
          state: 'open', reason: '', progress: '', picked: '', since: Date.now(), fraction: null,
        }],
      })
      if (!this.panelOpen) this.unread += 1
      this.keep()
    },

    /**
     * ent#1409: the person said yes. A brain that is ready only needs the way
     * in; otherwise its own setup runs (`/first-run`, unattended) and the card
     * follows it until the instance says it is ready.
     */
    async setUpBrain(messageId, cardId, route) {
      const find = () => this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      const entry = find()
      const agent = entry.card.agent
      const name = agent ? this.brainName(agent) : null
      const chief = entry.card.chief ? this.brainName(entry.card.chief) : null
      markBrainOffer('accepted')
      const state = agent ? await this.readBrain() : null
      if (agent && !offerable(state)) {
        entry.state = chief ? 'done' : 'refused'
        entry.reason = [`${name} is not on this instance any more.`, chief ? chiefWords(chief) : ''].filter(Boolean).join(' ')
        return this.keep()
      }
      if (!agent || state.state === 'ready') {
        entry.state = 'done'
        entry.reason = readyWords(name, state, chief)
        this.keep()
        return this.comeBack(brainLine(name, state, 'The person asked how to use the team the instance came with; the card told them.', chief), route)
      }
      let runId = null
      try {
        const key = entry.card.key || `brain-setup-${cardId}`
        const res = await api.post(`/api/agents/${encodeURIComponent(agent)}/task`, { message: BRAIN_SETUP_MESSAGE, async_mode: true },
          { headers: { 'Idempotency-Key': key } })
        runId = res?.status === 202 ? null : (res?.data?.execution_id ?? res?.data?.task_execution_id ?? null)
        if (!runId) {
          entry.state = 'refused'
          entry.reason = res?.status === 202 ? 'Starting it is waiting for an approval.' : 'It could not be started.'
          return this.keep()
        }
      } catch (e) {
        entry.state = 'refused'
        entry.reason = String(e?.response?.data?.detail || `${name} could not be started. Check that it is running on its page.`).slice(0, 300)
        return this.keep()
      }
      entry.card = { ...entry.card, execution_id: runId }
      entry.state = 'making'
      entry.progress = `Setting up ${name}`
      entry.since = Date.now()
      this.keep()
      return this.followBrain(messageId, cardId, route)
    },

    /** Follow the brain's setup run until it ends, then say what the instance says. */
    async followBrain(messageId, cardId, route) {
      const find = () => this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      const { agent, execution_id: runId, chief: chiefAgent } = find()?.card || {}
      const name = this.brainName(agent)
      const chief = chiefAgent ? this.brainName(chiefAgent) : null
      let seen = null
      for (let i = 0; i < JOB_POLL_LIMIT; i++) {
        await wait(i < 5 ? RUN_FIRST_POLL_MS : JOB_POLL_MS)
        const entry = find()
        if (!entry || entry.state !== 'making' || offOf(this)) return
        try {
          seen = (await api.get(`/api/agents/${encodeURIComponent(agent)}/executions/${encodeURIComponent(runId)}`)).data
        } catch {
          continue
        }
        // ent#1320: this polls the agent API, which never answers that the assistant is off: ask after every read.
        if (offOf(this)) return
        entry.progress = ['pending', 'queued'].includes(seen?.status) ? 'Waiting its turn' : `Setting up ${name}`
        if (BRAIN_ENDED.includes(seen?.status)) break
      }
      const entry = find()
      if (!entry || entry.state !== 'making' || offOf(this)) return
      const state = await this.readBrain()
      if (offOf(this)) return
      let line
      if (state?.state === 'ready') {
        entry.state = 'done'
        entry.reason = readyWords(name, state, chief)
        line = brainLine(name, state, `The person set up the company brain (execution ${runId}); the card told them it is ready and how to give it documents.`, chief)
      } else if (seen && BRAIN_ENDED.includes(seen.status)) {
        entry.state = 'refused'
        entry.reason = String(seen.error || `${name} finished without saying it is ready.`).slice(0, 300)
        line = brainLine(name, state, `Setting up the company brain did not finish (execution ${runId}). ${seen.error || ''} Say what went wrong and what would fix it.`)
      } else {
        entry.state = 'unsure'
        entry.reason = 'It is still going. Ask me about it later.'
        line = brainLine(name, state, `Setting up the company brain is still going (execution ${runId}). I have stopped watching it.`)
      }
      this.keep()
      await this.comeBack(line.replace(/\s+/g, ' '), route)
    },


    /** Something being followed ended: tell the assistant once it is free to hear it. */
    async comeBack(line, route) {
      if (offOf(this)) return      // ent#1320: nothing is told to an assistant that is off
      for (let i = 0; this.sending && i < 300; i++) await wait(1000)   // not in the middle of a turn
      if (offOf(this)) return
      await this.send(line, route, { shown: false })
    },

    /** The person asked to read the terms. Read once; a public page opens instead when there is one. */
    async readTerms() {
      if (this.termsText) return
      this.termsError = ''
      try {
        const { data } = await api.get(`${BASE}/terms/trial`)
        if (data?.url) this.status = { ...(this.status || {}), trial_terms: { ...(this.status?.trial_terms || {}), url: data.url } }
        this.termsText = data?.text || ''
        if (!this.termsText && !data?.url) this.termsError = "The terms couldn't be loaded. Try again in a moment."
      } catch (error) {
        this.termsError = words(error, "The terms couldn't be loaded. Check your connection and try again.")
      }
    },

    /** The terms accepted at sign-in, when the person asks to read them. */
    async readFullTerms() {
      if (this.fullTermsText) return
      this.termsError = ''
      try {
        const { data } = await api.get(`${BASE}/terms/subscription`)
        this.fullTermsText = data?.text || ''
        if (!this.fullTermsText) this.termsError = "The terms couldn't be loaded. Try again in a moment."
      } catch (error) {
        this.termsError = words(error, "The terms couldn't be loaded. Check your connection and try again.")
      }
    },

    /**
     * trinity-enterprise#1463: a message Trinity refused only because it has not received
     * this instance's registration yet. Sent again after a wait; after the last wait the
     * panel says so and the words stay on screen with a button to send them.
     */
    async _resendHeld(route) {
      const run = ++heldRun
      if (heldTry >= HELD_RETRY_MS.length) {
        heldTry = 0
        this.sendError = heldStuck(this.status)
        return
      }
      await wait(HELD_RETRY_MS[heldTry++])
      // Sent by hand meanwhile, a newer wait took over, or the terms box / settle watch has it now.
      if (run !== heldRun || !this.waiting || offOf(this) || !this.agreed || this.settling) return
      // Signed out meanwhile, as _settle checks: nothing goes without the session it was written in.
      if (!useAuthStore().isAuthenticated) return
      if (this.sending) return this._resendHeld(route)
      const message = this.waiting
      this.waiting = ''
      await this.send(message, route, { again: true })
    },

    /** ent#1463: the pending retry of a held message, if one waits, sends nothing more. */
    cancelHeld() {
      heldRun++
      heldTry = 0
    },

    /**
     * ent#1463: the panel is going away. Signed out, the held words go too: they are not left
     * on screen for whoever signs in next. Signed in, they stay with Send now, and the panel
     * no longer says they are sent by themselves.
     */
    stopHeld() {
      this.cancelHeld()
      if (!useAuthStore().isAuthenticated) this.waiting = ''
      else if (this.waiting && !this.sendError) this.sendError = HELD_STOPPED
    },

    /** What the person wrote before agreeing: kept, and sent the moment they agree. */
    hold(message) {
      if (offOf(this)) return
      this.waiting = message
    },

    /**
     * The person pressed Agree. Called from that button and nowhere else: the
     * page never agrees for them.
     */
    async agree(route) {
      this.agreeing = true
      this.agreeError = ''
      try {
        const { data } = await api.post(`${BASE}/terms/accept`, { accept: true })
        this.status = { ...(this.status || {}), available: true, contacted: true, reachable: true, ...data }
      } catch (error) {
        this.agreeError = words(error, "Couldn't reach Trinity. Check your connection and try again.")
        return
      } finally {
        this.agreeing = false
      }
      const waiting = this.waiting
      this.waiting = ''
      if (waiting && this.agreed) await this.send(waiting, route)
      else if (this.agreed) await this.loadStatus()      // nothing asked yet: let it say where to start
    },

    /**
     * ent#1399: which Claude credential a switch card may name, and which agents
     * its confirm would accept (the switch refuses any other agent, not_listed).
     * `saved` is the kind this conversation's Claude card saved last; it decides
     * the kind and nothing else. `held` is what the instance holds now (undefined
     * when it could not say), so a saved kind removed since shows no card. `off`
     * is, per kind the card may name, the agents off it, read from the instance
     * now (an agent switched or created since the save is counted as it is); the
     * save's own lists stand in only when that read fails. undefined when no list
     * could be read at all.
     */
    async claudeKinds() {
      const entries = this.messages.flatMap((m) => m.cards || [])
      const save = entries.filter((e) => claudeCard(e.card) && e.state === 'done' && Object.hasOwn(CLAUDE_KINDS, e.kind || '')).at(-1)
      const saved = save?.kind
      const fromSave = save && Array.isArray(save.notUsing) && Array.isArray(save.moving)
        ? { [saved]: [...save.notUsing.map((r) => r?.name), ...save.moving].filter((n) => typeof n === 'string') }
        : undefined
      const fallback = (held) => (saved ? { saved, held, off: fromSave } : { held })
      let held
      try {
        const { data } = await api.get(`${BASE}/credential`, { params: { name: 'CLAUDE_SUBSCRIPTION' } })
        held = typeof data?.current === 'string' || data?.current === null ? data.current : undefined
      } catch {
        held = undefined
      }
      if (held === undefined) return fallback(undefined)
      const holds = (kind) => held === kind || held === 'subscription_and_api_key'
      const kinds = saved
        ? (holds(saved) ? [saved] : [])
        : held === 'subscription_and_api_key' ? Object.keys(CLAUDE_KINDS) : Object.hasOwn(CLAUDE_KINDS, held || '') ? [held] : []
      if (!kinds.length) return { saved, held }
      try {
        const reports = await Promise.all(kinds.map((kind) =>
          api.get(`${BASE}/credential/agents`, { params: { kind } }).then(({ data }) => [kind, data])))
        const off = {}
        for (const [kind, data] of reports) {
          if (!Array.isArray(data?.not_using) || !Array.isArray(data?.moving)) return fallback(held)
          off[kind] = [...data.not_using.map((r) => r?.name), ...data.moving].filter((n) => typeof n === 'string')
        }
        return { saved, held, off }
      } catch {
        return fallback(held)
      }
    },

    /** Write the conversation down. Cheap, and called on every change. */
    keep() {
      if (offOf(this)) return      // ent#1320: neither written nor removed, so it is there if the assistant comes back
      try {
        if (!this.messages.some((m) => !m.local)) return localStorage.removeItem(KEEP_KEY)   // the page's own hello is not a conversation
        localStorage.setItem(KEEP_KEY, JSON.stringify({
          at: Date.now(), conversationId: this.conversationId, messages: this.messages.slice(-KEEP_MESSAGES),
          ...(this.pendingStep ? { pendingStep: this.pendingStep } : {}),
          since: this.status?.since || this.keptSince || null,
        }))
      } catch { /* storage full or refused: the conversation simply is not kept */ }
    },

    /**
     * Pick up where the person left off after a reload: the conversation as it
     * stood, and every build or run that was being followed is followed again.
     */
    restore(route) {
      tabOf(this)      // ent#1528: which tab this is, read before anything this tab presses
      if (this.messages.length || offOf(this)) return      // ent#1320: nothing restored, nothing followed
      let kept = null
      try {
        kept = JSON.parse(localStorage.getItem(KEEP_KEY) || 'null')
      } catch { /* unreadable: start fresh */ }
      if (!kept || !Array.isArray(kept.messages) || Date.now() - kept.at > KEEP_MS) return
      const messages = kept.messages.filter((m) => m && typeof m.id === 'string' && typeof m.content === 'string')
      let tooLate = false
      let messageTooLate = false
      for (const m of messages) {
        nextId = Math.max(nextId, (parseInt(m.id.slice(1), 10) || 0) + 1)
        // ent#1528: the person's message whose answer was lost may be sent again while the instance holds its step.
        if (m.lost && (m.record?.closed || !(m.record?.step?.path && m.record.step.body))) m.lost = false
        else if (m.lost && Date.now() >= pressEnds(m.record)) {
          Object.assign(m, { lost: false, record: { ...m.record, closed: true } })
          messageTooLate = true
        }
        for (const c of m.cards || []) {
          nextId = Math.max(nextId, (parseInt(String(c.id).slice(1), 10) || 0) + 1)
          if (c.checking) c.checking = false      // ent#1528: a check the reload cut short can be asked again
          if (c.checkNote) c.checkNote = ''        // ...and what that check said is no longer known
          // ent#1419: a switch the reload interrupted ran on the instance: followed, never offered again.
          if (c.state === 'running' && c.card?.action === 'use-claude') Object.assign(c, { state: 'making', since: c.since || Date.now() })
          // ent#1449: a build the reload interrupted carries on on the instance: read back, never offered again while it may be made.
          else if (c.state === 'running' && c.card?.action === 'build') Object.assign(c, { state: 'making', since: c.since || Date.now(), progress: 'Building', fraction: null })
          // ent#1415: a confirmed change or feedback the reload interrupted may have run, and nothing reads it back: never offered again.
          else if (c.state === 'running' && ['tool', 'feedback'].includes(c.card?.action)) Object.assign(c, { state: 'unsure', reason: RELOAD_MAY_HAVE_RUN })
          // A change the page can read back is asked about only if it did not take (recheckCard).
          else if (c.state === 'running' && !CARD_ACTIONS[c.card?.action]?.held) c.state = 'open'   // a click whose answer the reload lost: ask again
          // ent#1415: a lost press may be pressed again while the instance holds its step; past that it is closed.
          else if (c.state === 'lost' && c.card?.action === 'choice' && Date.now() >= pressEnds(c.press)) {
            Object.assign(c, { state: 'done', press: { ...c.press, closed: true } })
            tooLate = true
          }
        }
      }
      this.messages = messages
      this.conversationId = kept.conversationId || null
      this.keptSince = kept.since || null      // judged against Trinity's answer, now or when it comes
      if (tooLate) this.sendError = CHOICE_TOO_LATE
      if (messageTooLate) this.sendError = MESSAGE_TOO_LATE
      for (const m of this.messages) {
        if (m.lost) {
          this.armPress({ id: m.record.id, step: m.record.step })
          if (!this.sendError) this.sendError = MESSAGE_LOST
        }
        for (const c of m.cards || []) {
          if (c.state === 'lost' && c.card?.action === 'choice') {
            this.armPress(c.press)
            if (!this.sendError) this.sendError = CHOICE_LOST
          }
        }
      }
      this.dropStale()
      for (const m of this.messages) {
        for (const c of m.cards || []) {
          if (c.state !== 'making') continue
          if (c.card.action === 'job') this.followJob(m.id, c.id, route)
          if (c.card.action === 'run') this.followRun(m.id, c.id, route)
          if (c.card.action === 'brain') this.followBrain(m.id, c.id, route)
          if (c.card.action === 'use-claude') this.followClaude(m.id, c.id, route)
          if (c.card.action === 'build') this.followBuild(m.id, c.id, route)
        }
      }
      for (const m of this.messages) {
        for (const c of m.cards || []) if (c.state === 'running') this.recheckCard(m.id, c.id)
      }
      // ent#1615: a step still being followed when the page went away is followed again, by its turn id.
      const step = kept.pendingStep
      if (step && Date.now() - (step.at || 0) < HOLD_MS) this.resume(step, route)
    },

    /**
     * ent#1419: a switch onto the Claude credential whose answer the page did
     * not get (it came too late, or the page was reloaded): read where the
     * card's agents stand until none is still moving, then say that.
     */
    async followClaude(messageId, cardId, route) {
      const find = () => this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      if (!find()?.card?.agents?.length) return
      // The wait runs from the press, not from this page: a reload does not start it again.
      const deadline = (find().since || Date.now()) + CLAUDE_FOLLOW_MS
      let seen = null
      let still = null   // { off, at }: the set not yet on it, unchanged since `at`, with nothing restarting
      let over = false
      do {
        await wait(CLAUDE_POLL_MS)
        const entry = find()
        if (!entry || entry.state !== 'making' || offOf(this)) return
        const refused = {}
        seen = await claudeReadBack(noting(refused), entry.card)
        if (refused.off) return this.turnOff()
        if (offOf(this)) return
        if (!seen) continue
        if (!seen.moving.length && !seen.off.length) break
        const off = seen.off.join('\n')
        if (seen.moving.length || still?.off !== off) still = seen.moving.length ? null : { off, at: Date.now() }
        else if (Date.now() - still.at >= CLAUDE_STILL_MS) { over = true; break }
        entry.progress = seen.moving.length ? `Restarting ${seen.moving.join(', ')}` : switchingWords(entry.card)
      } while (Date.now() < deadline)
      const entry = find()
      if (!entry || entry.state !== 'making' || offOf(this)) return
      const outcome = over ? stalledOutcome(seen, entry.label, entry.failure) : readBackOutcome(seen, entry.label)
      entry.state = outcome.kind
      entry.reason = outcome.reason
      this.keep()
      useAgentsStore().fetchAgents().catch(() => {})
      await this.comeBack(toldAbout(entry, outcome.line), route)
    },

    /**
     * ent#1449: a build whose answer the reload lost. The instance goes on
     * making the agents, so read which of the design's agents it has until all
     * are there or the set stands still, then say what was created and what
     * was not, and tell the assistant. None there yet: "Building" for as long
     * as the build can run (BUILD_TIMEOUT_MS from the press, `since`), and only
     * then is Build offered again.
     */
    async followBuild(messageId, cardId, route) {
      const find = () => this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      const names = (find()?.card?.design?.agents || []).map((a) => a.name)
      if (!names.length) return
      // The wait runs from the press, not from this page: a reload does not start it again.
      const deadline = (find().since || Date.now()) + BUILD_TIMEOUT_MS
      let made = null
      let readable = false   // ent#1528: whether the latest read could be read
      let still = null   // { key, at }: the same agents there since `at`
      do {
        const entry = find()
        if (!entry || entry.state !== 'making' || offOf(this)) return
        const have = await this.designOnInstance(entry.card)    // a missed read is not an outcome
        // ent#1320: this reads the agent API, which never answers that the assistant is off: ask after every read.
        if (offOf(this)) return
        readable = Boolean(have)
        if (have) {
          made = have
          if (made.length === names.length) break
          // None there yet is not an outcome: a system build runs minutes before its first agent exists, so
          // it is "Building" until the build's own timeout from the press. Only a set that stopped growing ends early.
          const key = made.join('\n')
          if (!made.length) still = null
          else if (still?.key !== key) still = { key, at: Date.now() }
          else if (Date.now() - still.at >= BUILD_STILL_MS) break
          entry.progress = made.length ? `${made.length} of ${names.length} created` : 'Building'
          entry.fraction = made.length / names.length
        }
        await wait(BUILD_POLL_MS)
      } while (Date.now() < deadline)
      const entry = find()
      if (!entry || entry.state !== 'making' || offOf(this)) return
      entry.progress = ''
      entry.fraction = null
      if (!readable) {
        // ent#1528: the agents could not be read when the build's time ran out: the result is unknown, never "nothing happened".
        const seen = made?.length ? ` Last seen on this instance: ${made.join(', ')}.` : ''
        Object.assign(entry, { state: 'unsure', reason: `${BUILD_UNKNOWN}${seen}`, recheck: true })
        this.keep()
        return
      }
      if (!made.length) {
        // Read, and none of it here: offered again. A next press reads what is there before it builds (ent#1528).
        Object.assign(entry, { state: 'open', reoffered: true })
        this.keep()
        return
      }
      const outcome = builtBeforeReload(entry.card, made)
      countBuilt(entry, outcome)
      entry.state = outcome.kind
      entry.reason = outcome.reason
      this.keep()
      useAgentsStore().fetchAgents().catch(() => {})
      await this.comeBack(outcome.line, route)
    },

    /**
     * ent#1419: a change the reload caught mid-way that the page can read
     * back: done when it took, asked again only when it did not.
     */
    async recheckCard(messageId, cardId) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      const spec = CARD_ACTIONS[entry?.card?.action]
      if (!entry || !spec?.held) return
      let held = null
      try {
        held = await spec.held(api, entry.card)
      } catch { /* ent#1528: unreadable, which is not "it did not take" */ }
      if (entry.state !== 'running' || offOf(this)) return
      if (held === null) Object.assign(entry, { state: 'unsure', reason: RELOAD_UNREADABLE, recheck: true })
      else {
        entry.state = held ? 'done' : 'open'
        if (held) entry.reason = MADE_BEFORE_RELOAD
      }
      this.keep()
    },

    /**
     * ent#1528: the person asked to read again a card whose outcome the page
     * could not read (a change after a reload or confirmed in another tab, a
     * Build when its time ran out). Read once: taken is done, not taken is
     * asked again (Build offered again), still unreadable stays as it is.
     */
    async checkAgain(messageId, cardId, route) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      if (!entry?.recheck || entry.state !== 'unsure' || entry.checking || offOf(this)) return
      entry.checking = true
      entry.checkNote = ''
      let line = ''
      try {
        if (entry.card.action === 'build') {
          const made = await this.designOnInstance(entry.card)
          if (!made || offOf(this)) return
          if (!made.length) return Object.assign(entry, { state: 'open', reason: '', recheck: false, reoffered: true })
          const outcome = builtBeforeReload(entry.card, made)
          Object.assign(entry, { state: outcome.kind, reason: outcome.reason, recheck: false })
          line = outcome.line
          return
        }
        // Confirmed in another tab whose request is still running: nothing to read yet, so nothing is read and the card says why.
        const key = cardKey(this.messages.find((m) => m.id === messageId), entry)
        const shared = key ? readShared(key) : null
        if (runningElsewhere(shared, tabOf(this))) {
          entry.checkNote = OTHER_TAB_WAITING
          return
        }
        let held = null
        try {
          held = await CARD_ACTIONS[entry.card.action].held(api, entry.card)
        } catch { /* still unreadable */ }
        if (held === null || offOf(this)) return
        if (held) Object.assign(entry, { state: 'done', reason: entry.elsewhere ? MADE_IN_OTHER_TAB : MADE_BEFORE_RELOAD, recheck: false })
        else {
          Object.assign(entry, { state: 'open', reason: '', recheck: false })
          // That press ended (or ran out of time) without it taking: the next confirm here may run it.
          if (shared && shared.tab !== tabOf(this)) entry.cleared = shared.id
        }
      } finally {
        entry.checking = false
        this.keep()
        if (line) {
          useAgentsStore().fetchAgents().catch(() => {})
          this.comeBack(line, route)
        }
      }
    },

    /** ent#1528: which of a design's agents this instance has now; null when its agents cannot be read. */
    async designOnInstance(card) {
      const names = (card?.design?.agents || []).map((a) => a.name)
      try {
        const { data } = await api.get('/api/agents')
        if (!Array.isArray(data)) return null
        const have = new Set(data.map((a) => a?.name))
        return names.filter((n) => have.has(n))
      } catch {
        return null
      }
    },

    /**
     * ent#1449: while the switch request runs, read where its agents stand
     * and show the count on the card. Only the progress line: the outcome is
     * still the switch's own answer (or its read-back when that is lost).
     */
    async countSwitch(entry, live) {
      // Never longer than the switch request itself may take.
      const until = (entry.since || Date.now()) + USE_CLAUDE_TIMEOUT_MS
      while (live.on && entry.state === 'making' && Date.now() < until) {
        await wait(CLAUDE_POLL_MS)
        if (!live.on || entry.state !== 'making' || offOf(this)) return      // ent#1320: nothing followed while off
        const seen = await claudeReadBack(api, entry.card)
        if (!seen || !live.on || entry.state !== 'making') continue
        entry.progress = switchProgress(entry.card, seen)
        entry.fraction = entry.card.agents.length ? seen.onIt.length / entry.card.agents.length : null
      }
    },

    /** The panel was opened or closed. Opening it is reading it. */
    setOpen(open) {
      this.panelOpen = open
      if (!open) return
      this.unread = 0
      this.peek = false
      markHelloGiven()
      this.sawOpening()
      try {
        localStorage.setItem(SEEN_KEY, '1')
      } catch { /* the launcher simply says so again next time */ }
    },

    /**
     * The person clicked an answer to a question. With one question that is
     * their reply; with several, the reply goes once each has an answer. A
     * click is not counted against their messages: it answers what was asked.
     */
    async answerChoice(messageId, cardId, option, route) {
      const cards = this.messages.find((m) => m.id === messageId)?.cards || []
      const entry = cards.find((c) => c.id === cardId)
      if (!entry || entry.card.action !== 'choice' || this.sending) return
      if (!entry.card.options.includes(option)) return
      if (entry.state === 'lost') return this.pressAgain(entry, option, route)
      if (!['open', 'picked'].includes(entry.state)) return
      entry.picked = option
      entry.state = 'picked'
      const asked = cards.filter((c) => c.card.action === 'choice')
      if (asked.some((c) => c.state === 'open')) return
      const reply = asked.length === 1 ? option : asked.map((c) => `${c.card.question} ${c.picked}`).join('\n')
      for (const c of asked) c.state = 'done'
      // ent#1415: the press is recorded on its cards before it is sent, so a lost answer, or a reload
      // that loses it, leaves this press (and nothing else) to be pressed again. Its first step goes
      // under the press's own id, with the message as composed now.
      const clicked = this.clickedAnswers()
      const mine = {
        id: newTurnId(), shown: reply, message: clicked.length ? `${clicked.join('\n')}\n${reply}` : reply,
        conversationId: this.conversationId, at: Date.now(), step: null,
      }
      // ent#1528: another tab on this conversation may have pressed these questions already. Then this is
      // that press: the step it waits on is asked for again by its id, or, before its first step was
      // posted, its own first step goes under its id, so the instance holds the two as one.
      const message = this.messages.find((m) => m.id === messageId)
      const at = (c) => message.cards.indexOf(c)
      const keys = asked.map((c) => cardKey(message, c)).filter(Boolean)
      const record = await claim(keys, { ...mine, pressedAt: mine.at, kind: 'choice', closed: false, picks: Object.fromEntries(asked.map((c) => [at(c), c.picked])) })
      const press = { ...mine, id: record.id, shown: record.shown || reply, message: record.message || mine.message,
        conversationId: record.conversationId ?? mine.conversationId, at: record.at || record.pressedAt, step: record.step || null, keys }
      if (record.id !== mine.id) {
        for (const c of asked) if (typeof record.picks?.[at(c)] === 'string') c.picked = record.picks[at(c)]
        if (record.closed || Date.now() >= pressEnds(press)) {
          for (const c of asked) c.press = { ...press, closed: true }
          this.sendError = CHOICE_TOO_LATE
          this.keep()
          return
        }
      }
      for (const c of asked) c.press = { ...press }
      this.keep()
      if (press.step) {
        // Adopted with a step posted already: that step, as the first tab sent it.
        this.messages.push({ id: newId(), role: 'user', content: press.shown })
        return this.resume({ ...press.step, press: press.id }, route, { since: Date.now(), endBy: pressEnds(press) })
      }
      this.pressing = press.id
      this.lastStep = null
      let sent
      try {
        sent = await this.send(press.shown, route, { counted: false, press })
      } finally {
        this.pressing = null
      }
      if (sent === 'late') return this.closePress(press.id, { force: true })
      // Answered, or refused in Trinity's own words, it stays as it is: done, never offered again.
      if (sent === 'lost') this.pressLost(press.id, this.lastStep)
    },

    /** ent#1415: a lost press pressed again: only its own option, and only while the instance holds its step. */
    async pressAgain(entry, option, route) {
      const press = entry.press
      if (!press || entry.picked !== option || this.sending || offOf(this)) return
      if (Date.now() >= pressEnds(press)) return this.closePress(press.id)
      const timers = timersOf(this)
      clearTimeout(timers.get(press.id))
      timers.delete(press.id)
      for (const c of this.pressCards(press.id)) c.state = 'done'
      this.cancelHeld()
      this.waiting = ''
      this.sendError = ''
      this.limit = null
      this.messages.push({ id: newId(), role: 'user', content: press.shown })
      return this.resume({ ...press.step, press: press.id }, route, { since: Date.now(), endBy: pressEnds(press) })
    },

    /**
     * The answer of a press (or of the person's own message, ent#1528) was lost: only the press's own
     * option comes back, or Send again under the message, and either sends the step that was lost.
     */
    pressLost(pressId, step, error = null) {
      const m = this.recordedMessage(pressId)
      if (m && stillRunning(error)) {
        // A message still running when the panel stopped following it (sent first or sent again) is not
        // offered again: the panel says Trinity is still working on it, as for any step (ent#1615).
        this.pressSettled(pressId)
        this.sendError = turnWords(error, { offered: this.messages.some((x) => x.lost) })
        return
      }
      if (m) return this.messageLost(m, step, error)
      const cards = this.pressCards(pressId)
      if (!cards.length) return
      const shown = cards[0].press.shown
      const said = this.messages.findLastIndex((x) => x.role === 'user' && !x.record && x.content === shown)
      // What the page showed as said goes: pressing it again shows it once.
      if (said >= 0) this.messages.splice(said, 1)
      if (!step?.path || !step?.body) {
        // Nothing of it was sent (ent#1406): the answers stand as clicked, and one more click sends them.
        for (const c of cards) Object.assign(c, { state: 'picked', press: null })
        return this.keep()
      }
      const kept = keptStep(cards[0].press.step, step)
      for (const c of cards) Object.assign(c, { state: 'lost', press: { ...c.press, step: kept } })
      patchShared(cards[0].press.keys, pressId, { step: kept })
      this.sendError = CHOICE_LOST
      this.armPress(cards[0].press)
      this.keep()
    },

    /** ent#1528: the person's own message lost its answer: Send again sends the step that was lost. */
    messageLost(m, step, error) {
      if (!step?.path || !step?.body) return
      Object.assign(m, { lost: true, record: { ...m.record, step: keptStep(m.record.step, step) } })
      if (error) this.sendError = `${lostCause(error)} ${MESSAGE_LOST}`
      this.armPress({ id: m.record.id, step: m.record.step })
      this.keep()
    },

    /** A press or a message got its answer, or Trinity's own refusal: never offered again. */
    pressSettled(pressId) {
      const m = this.recordedMessage(pressId)
      if (m?.lost) {
        m.lost = false
        this.keep()
      }
    },

    /** ent#1528: the step a press is waiting on, written where another tab pressing the same card finds it. */
    shareStep(pressId, step) {
      const keys = this.pressCards(pressId)[0]?.press?.keys
      if (keys?.length) patchShared(keys, pressId, { step: keptStep(this.pressCards(pressId)[0].press.step, step) })
    },

    /** The person's own message recorded under this id, if it is one. */
    recordedMessage(id) {
      return this.messages.find((m) => m.record?.id === id) || null
    },

    /** The choice cards one press answered, in every message. */
    pressCards(pressId) {
      return this.messages.flatMap((m) => m.cards || []).filter((c) => c.card?.action === 'choice' && c.press?.id === pressId)
    },

    /** Close a lost press or message when the instance no longer holds its step. */
    armPress(press) {
      if (!press?.id) return
      const timers = timersOf(this)
      clearTimeout(timers.get(press.id))
      timers.set(press.id, setTimeout(() => this.closePress(press.id), Math.max(0, pressEnds(press) - Date.now())))
    },

    /** `force`: its offer ended before it could be posted, so nothing of it was sent. */
    closePress(pressId, { force = false } = {}) {
      const timers = timersOf(this)
      clearTimeout(timers.get(pressId))
      timers.delete(pressId)
      const m = this.recordedMessage(pressId)
      if (m) {
        if (!m.lost && !force) return
        Object.assign(m, { lost: false, record: { ...m.record, closed: true } })
        this.sendError = MESSAGE_TOO_LATE
        return this.keep()
      }
      const cards = this.pressCards(pressId)
      const lost = force ? cards : cards.filter((c) => c.state === 'lost')
      if (!lost.length) return
      for (const c of lost) Object.assign(c, { state: 'done', press: { ...c.press, closed: true } })
      patchShared(lost[0].press.keys, pressId, { closed: true })
      this.sendError = CHOICE_TOO_LATE
      this.keep()
    },

    /** ent#1528: the person pressed Send again under their message whose answer was lost. */
    resendMessage(messageId, route) {
      const m = this.messages.find((x) => x.id === messageId)
      if (!m?.lost || !m.record?.step || this.sending || offOf(this)) return Promise.resolve()
      if (Date.now() >= pressEnds(m.record)) return Promise.resolve(this.closePress(m.record.id))
      const timers = timersOf(this)
      clearTimeout(timers.get(m.record.id))
      timers.delete(m.record.id)
      this.cancelHeld()
      this.waiting = ''
      this.sendError = ''
      this.limit = null
      return this.resume({ ...m.record.step, press: m.record.id }, route, { since: Date.now(), endBy: pressEnds(m.record) })
    },

    /** The person sent something new: an earlier lost message is not offered again. */
    closeLostMessages() {
      const timers = timersOf(this)
      for (const m of this.messages) {
        if (!m.lost) continue
        clearTimeout(timers.get(m.record?.id))
        timers.delete(m.record?.id)
        Object.assign(m, { lost: false, record: { ...m.record, closed: true } })
      }
    },

    /** Answers clicked on questions still waiting for the rest of their set. */
    clickedAnswers() {
      return this.messages.flatMap((m) => (m.cards || [])
        .filter((c) => c.card.action === 'choice' && c.state === 'picked').map((c) => `${c.card.question} ${c.picked}`))
    },

    /**
     * The person wrote instead of clicking: questions still open are closed,
     * and any answer already clicked goes along with what they wrote.
     */
    closeChoices() {
      for (const m of this.messages) {
        for (const c of m.cards || []) {
          if (c.card.action !== 'choice') continue
          if (c.state === 'open') c.state = 'declined'
          if (c.state === 'picked') c.state = 'done'
          if (c.state === 'lost') {     // ent#1415: they moved on
            Object.assign(c, { state: 'done', press: { ...c.press, closed: true } })
            patchShared(c.press.keys, c.press.id, { closed: true })
          }
        }
      }
    },

    /** Designs waiting for their Build button. */
    openBuilds() {
      return this.messages.flatMap((m) => (m.cards || [])
        .filter((c) => c.card.action === 'build' && c.state === 'open')
        .map((c) => ({ messageId: m.id, cardId: c.id })))
    },

    /** The person answered a card. Confirm makes the change as them. */
    async answerCard(messageId, cardId, confirm, route) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      // ent#1320: no card is acted on while the assistant is off, including a build
      // ticked "create when ready" whose follower finishes during a refused turn.
      if (!entry || entry.state !== 'open' || offOf(this)) return
      if (entry.card.action === 'unshown') return   // ent#1756: a line, nothing to answer
      if (!confirm) {
        entry.state = 'declined'
        // ent#1409: a "Not now" to the company brain is kept, so it is not offered again.
        if (entry.card.action === 'brain') markBrainOffer('declined')
        return this.send(toldAbout(entry, outcomeLine('declined', entry.label)), route, { shown: false })
      }
      if (entry.card.action === 'brain') {
        entry.state = 'running'
        return this.setUpBrain(messageId, cardId, route)
      }
      if (entry.card.action === 'upgrade') {
        // Not a change the page can make by itself: the person signs in first.
        entry.state = 'declined'
        // ent#1663: a card kept from before subscribing was switched off opens nothing.
        if (!this.subscribing) {
          entry.reason = 'Subscribing is not offered right now.'
          return
        }
        entry.reason = 'Continue below.'
        this.openAccount(route?.name)
        return
      }
      entry.state = 'running'
      // ent#1528: a card already confirmed in another tab on this conversation is not sent again from this one.
      const elsewhere = await this.claimCard(messageId, entry)
      if (elsewhere && entry.card.action !== 'build') {
        Object.assign(entry, { state: 'unsure', reason: OTHER_TAB, elsewhere: true, recheck: Boolean(CARD_ACTIONS[entry.card.action]?.held) })
        this.keep()
        return
      }
      let outcome
      if (entry.card.action === 'build') {
        entry.since = Date.now()   // ent#1449: a reload reads it back for as long as the build may run
        this.keep()
        // ent#1528: pressed before (offered again at its deadline, or in another tab): what the instance has
        // decides. A press the other tab's build refused is not one: it builds, and gets the same refusal.
        const again = entry.reoffered || (elsewhere && elsewhere.outcome !== 'refused')
        outcome = again ? await this.buildAgain(entry.card) : await this.build(entry.card)
        if (outcome.building) {
          // ent#1415: the design is being built already (an earlier press, or the owner's agent): followed, never refused.
          Object.assign(entry, { state: 'making', since: Date.now(), progress: 'Building', fraction: null })
          this.keep()
          return this.followBuild(messageId, cardId, route)
        }
        if (countBuilt(entry, outcome)) this.keep()   // a reload from here on does not count it again
        // ent#1450: a build installs its agents' avatars after it creates them, and
        // nothing broadcasts an avatar, so the board read on `agent_created` has no
        // faces. Its answer is the moment they are in: the board reads its list again.
        useNetworkStore().fetchAgents().catch(() => {})
      } else if (entry.card.action === 'tool') {
        outcome = await this.confirmTool(entry.card, entry.label)
      } else if (entry.card.action === 'workflows') {
        outcome = await this.confirmWorkflows(entry)
      } else if (entry.card.action === 'feedback') {
        outcome = await this.sendFeedback(entry.card, entry.label, route)
      } else if (entry.card.action === 'use-claude') {
        // ent#1419: each agent restarts in turn; the card shows that, with nothing to press.
        entry.state = 'making'
        entry.progress = switchingWords(entry.card)
        entry.since = Date.now()
        this.keep()
        const live = { on: true }
        this.countSwitch(entry, live)   // ent#1449: how many are on it, as it goes
        outcome = await useClaude(api, entry.card, entry.label)
        live.on = false
        if (entry.state !== 'making') return
        if (outcome.lost) {
          entry.failure = outcome.reason   // said plainly if the read-back shows nothing changed
          this.keep()
          return this.followClaude(messageId, cardId, route)
        }
      } else {
        const result = await runCard(api, entry.card, this.fleet)
        outcome = { kind: result.kind, reason: result.reason || '', line: outcomeLine(result.kind, entry.label, result.reason) }
      }
      useAgentsStore().fetchAgents().catch(() => {})
      entry.state = outcome.kind
      entry.reason = outcome.reason
      // ent#1528: this press has its answer: another tab may now read the card back.
      if (entry.claim) patchShared([cardKey(this.messages.find((m) => m.id === messageId), entry)].filter(Boolean), entry.claim, { settled: true, outcome: outcome.kind })
      await this.send(toldAbout(entry, outcome.line), route, { shown: false })
    },

    /**
     * ent#1528: whether another tab of this browser confirmed this card first: that tab's record, or
     * false. A press is this card's own only when this tab wrote it and the card holds it (before a
     * reload too). Another tab's press stops this confirm until a Check again here has found, once
     * that press answered or ran out of time, that it did not take: then this tab's own press replaces
     * it, inside the same lock, and runs.
     */
    async claimCard(messageId, entry) {
      const action = entry.card.action
      if (!['build', 'tool', 'feedback'].includes(action) && !CARD_ACTIONS[action]) return false
      const key = cardKey(this.messages.find((m) => m.id === messageId), entry)
      if (!key) return false
      const tab = tabOf(this)
      const mine = { kind: action, id: newTurnId(), pressedAt: Date.now(), tab, settled: false }
      const cleared = entry.cleared
      const record = await claim([key], mine, (had) => Boolean(cleared) && had.id === cleared && !runningElsewhere(had, tab))
      // A duplicated tab carries this tab's id too (the browser copies sessionStorage), so the card must
      // also hold the claim: only a press this card made here, before a reload, is its own.
      if (record.id === mine.id || (record.tab === tab && record.id === entry.claim)) {
        Object.assign(entry, { claim: record.id, cleared: '' })
        return false
      }
      return record
    },

    /**
     * ent#1528: a Build pressed again. Every agent already there: built, and no build request (the
     * builder would only answer "already exists"). Otherwise it builds, and an outcome that is not
     * done is read back from the agents the instance has, keeping the problems the build reported.
     */
    async buildAgain(card) {
      const before = await this.designOnInstance(card)
      if (before && before.length === card.design.agents.length) return builtAgain(card, before, { already: true })
      const outcome = await this.build(card)
      if (outcome.building || outcome.kind === 'done') return outcome
      const after = await this.designOnInstance(card)
      return after?.length ? builtAgain(card, after, { report: outcome.report }) : outcome
    },

    /**
     * Whether the credential a field asks for is set already, so the field can
     * say that sending replaces it. `{ set: true | false | null }`,
     * never the value; null when it cannot be read. A 422 is the instance's
     * own policy refusing the name (or agent) outright: `{ refused: words }`,
     * so the field closes before anyone types a secret Save would refuse.
     */
    async credentialState(card) {
      try {
        const { data } = await api.get(`${BASE}/credential`, { params: { name: card.name, ...(card.agent ? { agent: card.agent } : {}) } })
        return data || null
      } catch (error) {
        if (error?.response?.status === 422) return { refused: words(error, "It can't be set from here.") }
        return null
      }
    },

    /**
     * Close a credential field the instance refused by name. No value was
     * typed and no turn is sent: the card says why, and nothing else changes.
     */
    refuseCredential(messageId, cardId, reason) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      if (!entry || entry.card.action !== 'credential' || entry.state !== 'open') return
      entry.state = 'refused'
      entry.reason = reason
    },

    /**
     * The person answered a credential field. `value` is what they
     * typed, or null for Cancel. The value is posted once, to this instance,
     * and is held nowhere here: not on the card, not in the conversation kept
     * in this browser, not in the line the assistant is sent, which says only
     * "Provided" or "Not provided". A refusal leaves the card open and sends
     * nothing: the person can fix the value or cancel.
     * Returns `{ ok }` or `{ ok: false, error, code }`.
     */
    async answerCredential(messageId, cardId, value, route) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      if (!entry || entry.card.action !== 'credential' || entry.state !== 'open' || this.sending) return { ok: false, error: '' }
      if (value === null) {
        entry.state = 'declined'
        await this.send(credentialLine(entry.card, false), route, { shown: false })
        return { ok: true }
      }
      entry.state = 'running'
      try {
        const { data } = await api.post(`${BASE}/credential`,
          { agent: entry.card.agent || null, name: entry.card.name, value }, { timeout: STEP_TIMEOUT_MS })
        entry.state = 'done'
        entry.reason = data?.replaced ? 'replaced' : ''
        // ent#1355: this instance's Claude key is checked after the save, on the
        // instance, and the save counts the agents it connected. Never the value.
        entry.connected = Number.isInteger(data?.connected_agents) ? data.connected_agents : null
        entry.working = typeof data?.working === 'boolean' ? data.working : null
        entry.problem = entry.working === false && typeof data?.problem === 'string' ? data.problem.slice(0, 300) : ''
        // ent#1354: the save switched no agent; which existing ones are not on it, by name.
        entry.kind = typeof data?.kind === 'string' ? data.kind : null
        entry.notUsing = Array.isArray(data?.not_using)
          ? data.not_using.filter((r) => typeof r?.name === 'string').map((r) => ({ name: r.name.slice(0, 81), model_access: typeof r.model_access === 'boolean' ? r.model_access : null }))
          : (data && 'not_using' in data ? null : undefined)
        entry.moving = Array.isArray(data?.moving) ? data.moving.filter((n) => typeof n === 'string').map((n) => n.slice(0, 81)) : []
        // ent#1390: only agents the person can see are named, on the card and to the assistant.
        // ent#1408: the company brain is named too: it goes onto this credential with their own agent.
        const hidden = this.outOfSight(this.fleet, { keepBrain: true })
        const before = (Array.isArray(entry.notUsing) ? entry.notUsing.length : 0) + entry.moving.length
        if (Array.isArray(entry.notUsing)) entry.notUsing = entry.notUsing.filter((r) => !hidden.has(r.name))
        entry.moving = entry.moving.filter((n) => !hidden.has(n))
        entry.hidden = before - ((Array.isArray(entry.notUsing) ? entry.notUsing.length : 0) + entry.moving.length)
      } catch (error) {
        entry.state = 'open'
        const code = error?.response?.status
        return {
          ok: false,
          code: detail(error)?.code || null,
          error: words(error, code ? `Trinity refused it (${code}). Nothing was stored.` : "Couldn't reach Trinity, so it may or may not have been stored."),
        }
      }
      await this.send(credentialLine(entry.card, true, { working: entry.working, kind: entry.kind, notUsing: entry.notUsing, moving: entry.moving, connected: entry.connected, hidden: entry.hidden }), route, { shown: false })
      return { ok: true }
    },

    /**
     * Whether a client outside this server may reach its MCP endpoint
     * (trinity-enterprise#1353: the first of the steps that bring local agents
     * in). true / false, or null when it cannot be read.
     */
    async externalMcpAccess() {
      try {
        const { data } = await api.get('/api/settings/mcp-external-access')
        return typeof data?.enabled === 'boolean' ? data.enabled : null
      } catch {
        return null
      }
    },

    /** Build an approved design. The instance creates the agents as this person. */
    async build(card) {
      try {
        const { data } = await api.post(`${BASE}/designs/${encodeURIComponent(card.design_id)}/build`, {},
          { timeout: BUILD_TIMEOUT_MS })
        return { ...buildOutcome(card, data), report: data }
      } catch (error) {
        const code = error?.response?.status
        if (code === 409 && detail(error)?.code === 'build_running') return { building: true }
        const reason = words(error, code ? `Trinity refused it (${code}).` : "Couldn't reach Trinity, so it may not have been built.")
        const kind = code && code < 500 ? 'refused' : 'unsure'
        return { kind, reason, line: outcomeLine(kind, cardLabel(card), reason) }
      }
    },

    /** The person read the note and pressed Send: it goes to the makers of Trinity as shown. */
    async sendFeedback(card, label, route) {
      try {
        await api.post(`${BASE}/feedback`, { kind: card.kind, summary: card.summary, details: card.details, page: describePage(route).label })
        return { kind: 'done', reason: '', line: outcomeLine('done', label) }
      } catch (error) {
        const code = error?.response?.status
        const reason = words(error, code ? `Trinity refused it (${code}).` : "Couldn't reach Trinity, so it may not have been sent.")
        const kind = code && code < 500 ? 'refused' : 'unsure'
        return { kind, reason, line: outcomeLine(kind, label, reason) }
      }
    },

    /**
     * ent#1756: one press on the workflows card. Every change is checked, then
     * saved in order through /tools/confirm, as the person; the first refusal
     * stops the rest. `entry.record` is kept with the conversation, so a reload
     * during a press never sends a save twice.
     */
    async confirmWorkflows(entry) {
      const call = async (tool, args) => {
        try {
          const { data } = await api.post(`${BASE}/tools/confirm`, { tool, args }, { timeout: STEP_TIMEOUT_MS })
          return { ok: Boolean(data?.ok), content: String(data?.content || '') }
        } catch (error) {
          const code = error?.response?.status
          if (code && code < 500) return { ok: false, content: words(error, `Trinity refused it (${code}).`) }
          return null   // no answer: not sure it ran
        }
      }
      entry.record = entry.record || {}
      const out = await pressWorkflows(entry.card.changes, {
        call,
        readForm: (id) => this.readWorkflowForm(id),
        check: (body, id) => this.checkWorkflow(body, id),
        record: entry.record,
        keep: () => this.keep(),
      })
      return { kind: out.kind, reason: out.line.replace(/^[^:]+: Workflows: /, ''), line: out.line }
    },

    /** ent#1756 Must 4: the workflows card's label, by the names the card read from the instance. */
    nameWorkflowsCard(messageId, cardId, read) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      if (!entry || entry.card?.action !== 'workflows') return
      const label = workflowsLabel(entry.card, read)
      if (label === entry.label) return
      entry.label = label
      this.keep()
    },

    /** ent#1756: a saved workflow's form, read as the person (the page's own read). */
    async readWorkflowForm(workflowId) {
      const { data } = await api.get(`/api/enterprise/workflows/${encodeURIComponent(workflowId)}/form`)
      return data
    },

    /** ent#1756: every refusal a save would meet and who is asked to agree, as the workflow form checks (writes nothing). */
    async checkWorkflow(body, workflowId) {
      const { data } = await api.post('/api/enterprise/workflows/check', body, { params: workflowId ? { workflow_id: workflowId } : {} })
      return data
    },

    /** ent#1756: the workflow catalog, for the instance's default limits. */
    async readWorkflowCatalog() {
      const { data } = await api.get('/api/enterprise/workflows/catalog')
      return data
    },

    /** Run a change that cannot be undone, now that the person pressed the button. */
    async confirmTool(card, label) {
      try {
        const { data } = await api.post(`${BASE}/tools/confirm`, { tool: card.tool, args: card.args }, { timeout: STEP_TIMEOUT_MS })
        const said = shortSaid(data?.content)
        if (data?.ok) return { kind: 'done', reason: '', line: `${outcomeLine('done', label)} ${said}`.trim() }
        // ent#1760: not known to have made the change (some of it landed, it may have run, or it waits
        // for an approval); the words say what is known. Never "Done".
        const kind = data?.unsure ? 'unsure' : 'refused'
        return { kind, reason: said, line: outcomeLine(kind, label, said) }
      } catch (error) {
        const code = error?.response?.status
        const reason = words(error, code ? `Trinity refused it (${code}).` : "Couldn't reach Trinity, so it may not have run.")
        const kind = code && code < 500 ? 'refused' : 'unsure'
        return { kind, reason, line: outcomeLine(kind, label, reason) }
      }
    },

    // -- signing in and subscribing ---------------------------------------
    /**
     * Subscribe was pressed. A module with the by-code routes (trinity-enterprise#1331)
     * shows the subscription terms first; one without them answers 404 and the
     * panel signs in by email exactly as before.
     */
    async openAccount(from) {
      if (!this.subscribing) return this.closeAccount()   // ent#1663: nothing is asked for
      track('subscription_page_opened', { from })  // trinity-enterprise#1872: the route name only
      if (this.byCode !== false) {
        this.account = byCodeAccount({ step: 'sub-terms', busy: true })
        try {
          const { data } = await api.get(`${BASE}/subscription/terms`)
          this.byCode = true
          this.account = byCodeAccount({ step: 'sub-terms', subTerms: data || null })
          return
        } catch (error) {
          if (error?.response?.status !== 404) {
            this.byCode = true
            // Refused outright (only the admin may subscribe): nothing to send from here.
            const stuck = detail(error)?.code === 'subscription_admin_only'
            this.account = byCodeAccount({ step: 'sub-terms', stuck, error: byCodeWords(error, TERMS_UNREAD) })
            return
          }
          this.byCode = false
        }
      }
      this.openSignIn()
    },

    /** Read the subscription terms again: the tick is the person's, for the version they now see. */
    async reloadSubscriptionTerms(notice = '') {
      if (!this.subscribing) return this.closeAccount()
      this.account = { ...this.account, step: 'sub-terms', ticked: false, sentTo: '', busy: true, error: '' }
      try {
        const { data } = await api.get(`${BASE}/subscription/terms`)
        this.account = { ...this.account, subTerms: data || null, stuck: false, blocked: false, error: notice }
      } catch (error) {
        this.account = { ...this.account, stuck: detail(error)?.code === 'subscription_admin_only', error: byCodeWords(error, TERMS_UNREAD) }
      } finally {
        this.account.busy = false
      }
    },

    /** Send the code to the registered admin, or a new one. No address goes with it. */
    async sendSubscriptionCode({ resend = false } = {}) {
      if (!this.subscribing) return this.closeAccount()
      if (!this.account.ticked) {
        this.account.error = BY_CODE_REFUSALS.terms_required
        return
      }
      this.account.busy = true
      this.account.error = ''
      try {
        const { data } = await api.post(`${BASE}/subscription/${resend ? 'code/resend' : 'code'}`, {})
        // The code is bound to the terms version it names: one the person did not
        // tick would only be refused at confirm, so show the current terms now.
        const sentVersion = data?.terms ? (data.terms.version || '') : null
        if (sentVersion !== null && sentVersion !== (this.account.subTerms?.version || '')) {
          this.account.busy = false
          return await this.reloadSubscriptionTerms(BY_CODE_REFUSALS.terms_changed)
        }
        this.account = { ...this.account, step: 'sub-code', sentTo: data?.email || '', expiresIn: data?.expires_in ?? null, resent: resend }
      } catch (error) {
        this.account.blocked = deadEnd(error)
        this.account.error = byCodeWords(error, "The code couldn't be sent. Try again in a moment.")
      } finally {
        this.account.busy = false
      }
    },

    /** The person typed the code, having ticked the terms themselves: start the subscription. */
    async confirmSubscription(code, route) {
      if (!this.subscribing) return this.closeAccount()
      const digits = String(code || '').trim()
      if (!digits) {
        this.account.error = BY_CODE_REFUSALS.code_required
        return
      }
      this.account.busy = true
      this.account.error = ''
      let data
      try {
        ({ data } = await api.post(`${BASE}/subscription/confirm`, {
          code: digits, accept: this.account.ticked === true, version: this.account.subTerms?.version || '',
          plan: this.offeredPlan,
        }))
      } catch (error) {
        if (detail(error)?.code === 'terms_changed') await this.reloadSubscriptionTerms(BY_CODE_REFUSALS.terms_changed)
        else {
          this.account.blocked = deadEnd(error)
          this.account.error = byCodeWords(error, "Couldn't start the subscription. Try again.")
        }
        return
      } finally {
        this.account.busy = false
      }
      await this.finishSubscribing(data, route)
    },

    /** The old sign-in-by-email path, for a module without the by-code routes. */
    openSignIn() {
      if (!this.subscribing) return this.closeAccount()
      const email = this.status?.email
      if (email && !this.termsCurrent) {
        // The current terms are accepted with a code, as at any sign-in.
        this.account = { ...closedAccount(), step: 'email', email, stale: true }
        return this.startAccount(email)
      }
      this.account = { ...closedAccount(), step: email ? 'subscribe' : 'email' }
    },

    closeAccount() {
      this.account = closedAccount()
    },

    /** ent#1698: the plan section, in the account area. It does not depend on being offered a plan. */
    openPlan() {
      if (!this.planSection) return
      this.account = { ...closedAccount(), step: 'plan', confirming: false, manageUrl: '', done: '' }
    },

    /**
     * ent#1698: the card and invoices page, in a new tab; a blocked pop-up leaves the address as a link.
     * Opened without the noopener feature, because with it the browser answers null even when the tab
     * opened; the new tab's opener is cut here instead.
     */
    async managePlan() {
      this.account = { ...this.account, busy: true, error: '', manageUrl: '' }
      try {
        const { data } = await api.post(`${BASE}/subscription/manage`)
        const url = webLink(data?.url)
        if (!url) {
          this.account.error = "The card and invoices page couldn't be opened. Try again in a moment."
          return
        }
        const tab = window.open(url, '_blank')
        if (tab) {
          try { tab.opener = null } catch { /* the tab is already elsewhere */ }
        } else {
          this.account.manageUrl = url
        }
      } catch (error) {
        this.account.error = planWords(error, "The card and invoices page couldn't be opened. Try again in a moment.")
      } finally {
        this.account.busy = false
      }
    },

    askCancelPlan(ask = true) {
      this.account = { ...this.account, confirming: ask, error: '' }
    },

    /** ent#1698: cancel at the end of the paid period. Trinity's words say when, shown as sent. */
    async cancelPlan() {
      this.account = { ...this.account, busy: true, error: '' }
      try {
        const { data } = await api.post(`${BASE}/subscription/cancel`)
        const { email, text, cancel_at: _at, gold_minimum: _gold, ...me } = data || {}
        if (me.subscription !== undefined) this.status = { ...this.status, ...me }
        this.account = { ...this.account, confirming: false, done: (typeof text === 'string' && text) || 'Cancelled.' }
        await this.loadStatus()
      } catch (error) {
        this.account.error = planWords(error, "Couldn't cancel the plan. Try again.")
      } finally {
        this.account.busy = false
      }
    },

    /** Step 1: Trinity sends a code to this email. */
    async startAccount(email) {
      const address = String(email || '').trim().toLowerCase()
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(address)) {
        this.account.error = 'Enter a full email address, like you@example.com.'
        return
      }
      this.account.busy = true
      this.account.error = ''
      try {
        const { data } = await api.post(`${BASE}/account/start`, { email: address })
        this.account = { ...this.account, step: 'code', email: data.email || address, devCode: data.dev_code || '', terms: data.terms || null }
      } catch (error) {
        this.account.error = words(error, "Couldn't send the code. Try again.")
      } finally {
        this.account.busy = false
      }
    },

    /**
     * Step 2: the code proves the email. `accepted` is the person's own tick
     * on the terms; it is passed on as given and never set here.
     */
    async verifyAccount(code, accepted) {
      const digits = String(code || '').trim()
      if (!digits) {
        this.account.error = 'Enter the code from the email.'
        return
      }
      if (!accepted) {
        this.account.error = 'Accept the terms to continue.'
        return
      }
      this.account.busy = true
      this.account.error = ''
      try {
        const { data } = await api.post(`${BASE}/account/verify`, {
          email: this.account.email, code: digits, accept_terms: true, terms_version: this.account.terms?.version || '',
        })
        this.status = { ...this.status, ...data }
        this.account.step = 'subscribe'
      } catch (error) {
        this.account.error = words(error, "That code didn't work. Check it and try again.")
      } finally {
        this.account.busy = false
      }
    },

    /** Step 3: start the subscription. A checkout address, when there is one, opens in a new tab. */
    async subscribe(route) {
      if (!this.subscribing) return this.closeAccount()
      this.account.busy = true
      this.account.error = ''
      try {
        // ent#1876: the plan the status offered; `subscribing` is false without one.
        const { data } = await api.post(`${BASE}/subscription/start`, { plan: this.offeredPlan })
        await this.finishSubscribing(data, route)
      } catch (error) {
        if (detail(error)?.code === 'sign_in_first') {   // the terms changed since the status was read
          await this.loadStatus()
          if (this.status?.email && !this.termsCurrent) return await this.openSignIn()
        }
        this.account.error = byCodeWords(error, "Couldn't start the subscription. Try again.")
      } finally {
        this.account.busy = false
      }
    },

    /** The subscription started, by either path: open the checkout, or say so and answer what was held. */
    async finishSubscribing(data, route) {
      track('subscription_started')  // trinity-enterprise#1872: started, by either path
      // The by-code confirm names the address masked or not at all: either would
      // replace the full one this instance holds, so only a plain address is kept.
      const offered = this.offeredPlanName
      const { email, ...rest } = data || {}
      // ent#1698: with a payment page open the plan starts only once paid, so the
      // start answer's plan is never taken as the instance's.
      if (webLink(data?.checkout_url)) delete rest.plan
      this.status = { ...this.status, ...rest }
      if (typeof email === 'string' && email.includes('@') && !email.includes('•')) this.status.email = email
      // ent#1698: a start answer never makes the instance subscribed while a
      // payment is open: its plan is the unchanged one, and the plan starts only
      // when a status read after the payment names it (checkoutReturned).
      const checkout = webLink(data?.checkout_url)
      if (checkout) {
        window.open(checkout, '_blank', 'noopener')
        this.account = { ...this.account, step: 'checkout', checkout, checking: false, waitingOn: false }
        return
      }
      await this.afterSubscribed(route, offered)
    },

    /**
     * ent#1698: the person came back from the payment tab. Read the status once
     * (a focus and a visibility change together are one read); on a plan, the
     * subscription is done; otherwise say plainly that it has not started yet.
     */
    async checkoutReturned(route) {
      if (this.account.step !== 'checkout' || this.account.checking) return
      const offered = this.offeredPlanName
      this.account = { ...this.account, checking: true }
      try {
        await this.loadStatus()
      } finally {
        this.account = { ...this.account, checking: false }
      }
      if (this.account.step !== 'checkout') return
      if (this.subscribed) return await this.afterSubscribed(route, offered)
      this.account = { ...this.account, waitingOn: true }
    },

    /** ent#1698: open the payment page kept from the start again. */
    reopenCheckout() {
      if (this.account.checkout) window.open(this.account.checkout, '_blank', 'noopener')
    },

    /** The subscription is on: close the account step and answer what was held. */
    async afterSubscribed(route, offered) {
      this.account = closedAccount()
      this.limit = null
      // What they asked when the allowance ran out was never answered: answer
      // it now, with the subscription said in the same breath.
      const held = this.held
      this.held = ''
      const done = outcomeLine('done', `Subscribe to ${planName(this.status?.plan) || offered || 'a plan'}`)
      if (held) await this.send(`${done} Now answer what they asked just before, which the limit stopped: "${held}"`, route, { shown: false })
      else if (this.conversationId) await this.send(done, route, { shown: false })
    },

    backToEmail() {
      this.account = { ...closedAccount(), step: 'email' }
    },

    newConversation(route) {
      if (this.sending) return
      this.messages = []
      this.conversationId = null
      this.sendError = ''
      this.limit = null
      this.held = ''
      this.opening = ''
      this.keep()
      return this.loadOpenDesigns(route)       // ent#1616: a design an earlier conversation left unbuilt
    },

    /**
     * trinity-enterprise#1616: a design made from nothing is the instance's, not
     * the conversation's. Read the ones the gateway still holds unbuilt (in the
     * making, or prepared) and show each this conversation does not show yet:
     * a prepared one with Build and Discard, one in the making followed to its end.
     * Shown as the page's own message, so it is never a conversation by itself.
     */
    async loadOpenDesigns(route) {
      if (offOf(this) || !this.status?.contacted) return
      let open
      try {
        open = (await api.get(`${BASE}/designs/open`)).data?.designs
      } catch {
        return                                  // not read: nothing is shown, nothing is lost
      }
      if (!Array.isArray(open) || !open.length) return
      const shown = new Set()
      for (const m of this.messages) {
        for (const c of m.cards || []) {
          if (c.card?.job_id) shown.add(c.card.job_id)
          if (c.card?.design_id) shown.add(c.card.design_id)
        }
      }
      const cards = []
      for (const d of open) {
        if (!d || typeof d.job_id !== 'string' || shown.has(d.job_id) || shown.has(d.card?.design_id)) continue
        const base = { id: newId(), state: 'open', reason: '', progress: '', picked: '', since: Date.now(), fraction: null, auto: false }
        if (d.status === 'done') {
          const design = validBuild(d.card)
          if (!design) continue
          const card = { ...design, job_id: d.job_id }
          cards.push({ ...base, card, label: cardLabel(card), note: cardNote(card), button: cardButton(card) })
        } else if (d.status === 'queued' || d.status === 'running') {
          const card = { action: 'job', job_id: d.job_id, title: String(d.title || 'a design').slice(0, 120) }
          cards.push({ ...base, card, label: cardLabel(card), note: cardNote(card), state: 'making',
            fraction: d.steps ? Math.min(1, (d.steps_done || 0) / d.steps) : null })
        }
        shown.add(d.job_id)
      }
      if (!cards.length) return
      const kept = { id: newId(), role: 'assistant', local: true,
        content: cards.length === 1 ? 'A design made earlier, not built yet:' : 'Designs made earlier, not built yet:', cards }
      this.messages.push(kept)
      for (const c of cards) if (c.card.action === 'job') this.followJob(kept.id, c.id, route)
    },

    /** ent#1616: the person lets a design from nothing go; the build it held is free at once. */
    async discardDesign(messageId, cardId) {
      const entry = this.messages.find((m) => m.id === messageId)?.cards?.find((c) => c.id === cardId)
      const jobId = entry?.card?.job_id
      if (!jobId || !['open', 'making'].includes(entry.state)) return
      if (entry.discarding) return
      entry.discarding = true
      try {
        await api.post(`${BASE}/jobs/${encodeURIComponent(jobId)}/discard`)
        entry.state = 'discarded'
        entry.reason = 'The build it held is free again.'
      } catch (error) {
        this.sendError = detail(error)?.message || 'That design could not be discarded. Try again in a moment.'
      } finally {
        entry.discarding = false
      }
      this.keep()
    },
  },
})
