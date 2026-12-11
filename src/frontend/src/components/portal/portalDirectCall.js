// The rules of a Workspace Direct call (trinity-enterprise#1046), pure so they can be
// tested without a microphone: what counts as a spoken yes, what is our own echo, what
// is an unfinished sentence, and which call modes this person is offered.

import { VOICE_UNAVAILABLE_FALLBACK } from './portalVoiceMode'

export const DIRECT_PREFIX = 'vd_'
export const HOLD_UNFINISHED_MS = 3000
// #4456: what the person says is collected and sent as ONE turn once they have been quiet
// for this long, measured from the end of their last utterance (transcription runs inside
// it). A pause mid-thought is then just a pause: without it every pause sent its own turn
// and the next phrase cancelled the turn the previous one had started. A sentence that
// looks unfinished waits the longer `HOLD_UNFINISHED_MS`. The price is this much before
// every spoken reply, less the time transcription takes anyway.
export const GRACE_MS = 1500
// A transcript that never arrives must not strand the words already collected.
export const HOLD_LOST_MS = 10000
// A yes that starts sooner than this after the prompt ended overlapped it.
export const APPROVAL_GAP_MS = 300

export function isDirectCallId(id) {
  return typeof id === 'string' && id.startsWith(DIRECT_PREFIX)
}

const YES = new Set(['yes', 'yeah', 'yep', 'yup', 'sure', 'approve', 'approved', 'go ahead', 'do it',
  'ok', 'okay', 'yes please', 'yes go ahead', 'yes do it'])
const NO = new Set(['no', 'nope', 'deny', 'denied', 'reject', 'rejected', 'dont', 'do not', 'stop',
  'cancel', 'no thanks', 'dont do it', 'no dont'])

const normalize = (text) => String(text || '').toLowerCase().replace(/[^\p{L}\p{N}\s]/gu, '')
  .replace(/\s+/g, ' ').trim()

// The WHOLE utterance has to be an answer. "Yes but change the subject first" is words
// for the agent, and the ask stays open.
export function classifyAnswer(text) {
  const t = normalize(text)
  return YES.has(t) ? 'yes' : NO.has(t) ? 'no' : 'other'
}

// trinity-enterprise#1437: an approval whose answer runs the proposed action with
// owner-level access is answered on its card, where that action is shown — never by a
// spoken yes, which hears only the title. Not offered on the call at all.
export function voiceMayAnswer(ask) {
  return ask?.approval_run?.code !== 'approver'
}

// Which offered option a spoken answer maps to, or null when the ask cannot be answered
// by yes or no. Only an approval is: an open question needs its real answer.
export function optionForAnswer(ask, answer) {
  if (!ask || ask.kind !== 'approval' || !Array.isArray(ask.options)) return null
  if (!voiceMayAnswer(ask)) return null
  const labels = ask.options.map((o) => (typeof o === 'string' ? o : o?.value ?? o?.label)).filter(Boolean)
  const want = answer === 'yes' ? /^(approve|approved|yes|allow)\b/i : answer === 'no' ? /^(reject|rejected|deny|denied|no)\b/i : null
  return want ? labels.find((l) => want.test(String(l))) ?? null : null
}

// How an ask answered on its card ended, for the spoken follow-up. Null when it ended
// some other way (expired, withdrawn): nothing should be said as though it was decided.
export function cardOutcome(ask) {
  const response = ask?.response
  if (!response) return null
  if (response === optionForAnswer(ask, 'yes')) return 'approved'
  if (response === optionForAnswer(ask, 'no')) return 'rejected'
  return null
}

// trinity-enterprise#1087: the WHOLE utterance has to be one of these, like a spoken yes.
// "Stop the build" is words for the agent. "stop" and "cancel" are also a no to a waiting
// approval, which is checked first: the person is saying don't.
const STOP = new Set(['stop', 'wait', 'hold on', 'hang on', 'ok stop', 'okay stop', 'stop please',
  'please stop', 'stop stop', 'stop talking', 'never mind', 'nevermind', 'shh', 'shush', 'be quiet',
  'quiet', 'pause', 'enough', 'thats enough', 'ok wait', 'wait wait', 'one sec', 'one second'])

export function isStopUtterance(text) {
  return STOP.has(normalize(text))
}

// #4456: said while words are collected and nothing is running. "Never mind" takes the
// sentence back; "hold on" asks for a moment, so the sentence waits longer and the filler
// is not sent as part of it. Anything else in STOP is about the agent's voice, and with
// nothing playing it is just words.
const TAKE_BACK = new Set(['never mind', 'nevermind', 'cancel', 'stop', 'ok stop', 'okay stop',
  'stop please', 'please stop', 'stop stop'])
const ONE_MOMENT = new Set(['wait', 'hold on', 'hang on', 'ok wait', 'wait wait', 'one sec',
  'one second', 'pause'])

export function heldWord(text) {
  const t = normalize(text)
  return TAKE_BACK.has(t) ? 'drop' : ONE_MOMENT.has(t) ? 'wait' : null
}

// Fragments in the order they were SPOKEN. Each utterance is transcribed on its own, so a
// short second fragment can come back before a long first one.
export function joinHeld(parts = []) {
  return [...parts].sort((a, b) => a.seq - b.seq).map((p) => String(p.text || '').trim())
    .filter(Boolean).join(' ')
}

export function holdDelay(text, { long = false } = {}) {
  return long || looksUnfinished(text) ? HOLD_UNFINISHED_MS : GRACE_MS
}

// A sentence the agent itself just said, heard back word for word.
export function isOwnSentence(heard, recentlySpoken = []) {
  const t = normalize(heard)
  return !!t && recentlySpoken.some((s) => normalize(s) === t)
}

const UNFINISHED_END = /\b(uh|um|er|erm|and|but|or|so|to|the|a|an|of|on|in|with|for|that|because|like)[.?!,]*$/i

export function looksUnfinished(text) {
  const t = String(text || '').trim()
  return !/[.?!…]$/.test(t) || UNFINISHED_END.test(t)
}

export function isEcho(heard, recentlySpoken = []) {
  const words = normalize(heard).split(' ').filter(Boolean)
  if (!words.length) return true
  if (words.length < 2) return false
  const said = new Set(normalize(recentlySpoken.join(' ')).split(' ').filter(Boolean))
  return words.filter((w) => said.has(w)).length / words.length >= 0.7
}

// Should this transcript answer the waiting ask? Not if it overlapped the prompt: the
// mic may have heard the prompt's own "yes or no".
export function answersAsk({ waiting, text, duringPlayback, startedAt, promptEndedAt }) {
  if (!waiting || duringPlayback) return null
  if (promptEndedAt === null || promptEndedAt === undefined) return null
  if (startedAt - promptEndedAt < APPROVAL_GAP_MS) return null
  const answer = classifyAnswer(text)
  return answer === 'other' ? null : answer
}

// The two call buttons, each with its own availability. A disabled button carries the
// reason (the "never a dead button" rule); while one call is on, the other button is
// off for the call's duration and says which call is on.
export function callButtons({ isPlatform = false, realtimeVoice = null, directVoice = null, liveActive = false, directActive = false } = {}) {
  if (!isPlatform) return { render: false, live: null, direct: null }
  // ent#1087: on a Direct call Escape first silences the agent while it speaks.
  const one = (voice, label, active, otherActive, endLabel = 'End the call (Esc)') => ({
    active,
    enabled: active || (voice?.available === true && !otherActive),
    label: active ? endLabel : otherActive ? 'Another call is on' : (voice?.available === true ? label : (voice?.reason || VOICE_UNAVAILABLE_FALLBACK)),
  })
  return {
    render: true,
    live: one(realtimeVoice, 'Start a voice call', liveActive, directActive),
    direct: one(directVoice, 'Start a Direct call', directActive, liveActive, 'End the call (Esc when it is quiet)'),
  }
}

// What the strip's bars show for each Direct status (`CallBars.vue`): green while it
// listens, amber while anything is being worked on — a transcript, the agent's turn, an
// open question — and blue while it speaks. Muted is flat gray dots, which the bars do
// themselves.
export function directBarsState(status) {
  switch (status) {
    case 'listening': return 'listening'
    case 'speaking': return 'speaking'
    case 'transcribing':
    case 'thinking':
    case 'awaiting_approval': return 'working'
    case 'connecting': return 'connecting'
    default: return 'idle'
  }
}

// One short word per state, beside the bars. The bars carry the state; the word only
// names it, so it never wraps and the strip never changes height.
export const DIRECT_STATE_TEXT = Object.freeze({
  connecting: 'Connecting',
  listening: 'Listening',
  transcribing: 'Got it',
  thinking: 'Thinking',
  speaking: 'Speaking',
  awaiting_approval: 'Yes or no?',
  ended: 'Ended',
})

export function directStateText({ status, muted = false }) {
  if (muted) return 'Muted'
  return DIRECT_STATE_TEXT[status] || ''
}

// The one detail line, one thing at a time: a notice, then what was heard, then the
// tool the agent is using, then the honest wait on a runtime whose speech can only
// start once the turn is over (Gemini CLI publishes no live stream today).
export function directDetail({ notice = '', heard = '', status = '', tool = '', runtime = '', earlySpeech = true } = {}) {
  if (notice) return notice
  if (heard) return `“${heard}”`
  if (status === 'thinking' && tool) return tool
  if (earlySpeech === false) {
    return runtime === 'gemini-cli' ? 'Replies take about 10 s' : 'Speaks when the reply is finished'
  }
  return ''
}
