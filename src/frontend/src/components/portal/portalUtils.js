// Shared helpers for the client-portal chat shell (#138).

// ent#784: the landing rule's drafts arm reads the drafts module's predicate
// rather than a second copy of it. `portalDrafts.js` imports nothing, so this
// edge adds no cycle — and it must stay that way: `portalInbox.js` already
// imports THIS file, so an import of `portalInbox` from either of these two
// would close one.
import { draftedLandingFor } from './portalDrafts'
import { capCount } from '@/utils/tabTitle'
import { describeSkill } from '@/utils/skillDescription'

// ent#621: the key map is the single declaration of every Workspace chord, so
// the two hotkey helpers below delegate to it rather than keeping a second
// definition of "⌘J". That closes a cycle with `portalKeymap.js` (which reuses
// `isMacLike` and `nextActiveIndex` from here) — benign, and it must STAY
// benign: neither module may touch an import of the other at module-evaluation
// time. Both init orders are exercised, by `workspaceKeymap.spec.js` (map
// first) and `portalChatTabsAndTitles.spec.js` (utils first).
import { resolveWorkspaceKey, findBinding, chordLabel } from './portalKeymap'

// Deterministic per-agent color — used for the avatar tint and the small thread
// color dots in the sidebar so a thread visually ties to its agent.
export function agentColor(name) {
  let h = 0
  for (let i = 0; i < (name || '').length; i++) h = (h * 31 + name.charCodeAt(i)) % 360
  return `hsl(${h}, 45%, 45%)`
}

// One user-perceived character at a time: a letter together with the marks
// that belong to it, and never half of a surrogate pair.
const graphemeSegmenter =
  typeof Intl !== 'undefined' && Intl.Segmenter ? new Intl.Segmenter(undefined, { granularity: 'grapheme' }) : null
function characters(word) {
  if (graphemeSegmenter) return Array.from(graphemeSegmenter.segment(word), (s) => s.segment)
  // Without Intl.Segmenter, an approximation: a character and the combining
  // marks that follow it (a joiner is never a character of its own).
  return word.match(/[^\p{M}\u200C\u200D]\p{M}*/gu) || []
}
// An initial stays one character: "ß" upper-cases to "SS", so it is kept as typed.
// A Georgian letter is kept as typed too: its upper case is Mtavruli, the
// all-caps title form, not how a word starts.
function upperInitial(ch) {
  if (/\p{Script=Georgian}/u.test(ch)) return ch
  const up = ch.toUpperCase()
  return characters(up).length === 1 ? up : ch
}

// Most vowel-killing signs are non-spacing marks; a few scripts (Tagalog,
// Hanunoo, Balinese, Sundanese, Batak, Rejang, Javanese, Sharada, Khojki,
// Grantha, Tulu-Tigalari, Takri, Dives Akuru, Kawi) use a spacing one. Any
// other non-spacing mark at the end gets the same invisible separator, which
// changes nothing on screen.
// The last code point is tested on its own: a character class that holds a
// code point above U+FFFF and is followed by "$" does not match in some engines.
const SPACING_KILLERS = new Set([
  0x1715, 0x1734, 0x1b44, 0x1baa, 0x1bf2, 0x1bf3, 0xa953, 0xa9c0,
  0x111c0, 0x11235, 0x1134d, 0x113cf, 0x116b6, 0x1193d, 0x11f41,
])
function endsInKiller(ch) {
  const last = Array.from(ch).pop() || ''
  return /\p{Mn}/u.test(last) || SPACING_KILLERS.has(last.codePointAt(0))
}

// The tile's initials come from the display label (#4569), and a label can be in
// any script (#5068): a word is a run of letters, digits and their combining
// marks in any alphabet, not only A-Z and 0-9.
export function initials(name) {
  // A mark with no letter before it belongs to nothing: it never starts a word.
  // The two joiners (U+200C, U+200D) sit inside a word in several scripts, so
  // they do not end one. Thai and Lao store a vowel that is written before its
  // consonant in front of it (เ ก for "เก"); an initial is the consonant, so
  // those vowels are left out wherever they stand in the word.
  // Emoji presentation and keycap marks are decoration, not part of a letter or
  // digit: they end a word like any other symbol ("2" + keycap reads 2, as it
  // always did). The Hangul fillers U+3164 and U+FFA0 are letters to Unicode
  // but draw nothing, so they are spaces here: a label of fillers alone reads "?".
  const words = String(name || '').normalize('NFC').replace(/[\uFE0E\uFE0F\p{Me}\u3164\uFFA0]/gu, ' ').split(/[^\p{L}\p{N}\p{M}\u200C\u200D]+/u)
    .map((w) => w.replace(/\p{Logical_Order_Exception}/gu, '').replace(/^[\p{M}\u200C\u200D]+/u, '')).filter(Boolean)
  const first = characters(words[0] || '')
  const second = words[1] ? characters(words[1])[0] : first[1]
  const picked = [first[0], second].filter(Boolean).map((ch) => upperInitial(ch.replace(/[\u200C\u200D]+$/u, '')))
  // An initial that ends in a vowel-killing sign is a bare consonant (Kannada
  // "ಪ್"), which would fuse with the next initial into a syllable the label does
  // not contain. A zero-width non-joiner keeps the two apart.
  return picked.join(picked.length === 2 && endsInKiller(picked[0]) ? '\u200C' : '') || '?'
}

// Group threads into Today / Yesterday / Previous 7 days / Older buckets, in a
// fixed display order, from an ISO last_message_at/created_at.
export function groupThreadsByDate(threads) {
  const now = new Date()
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const dayMs = 86400000
  const buckets = { Today: [], Yesterday: [], 'Previous 7 days': [], Older: [] }
  for (const t of threads) {
    const iso = t.last_message_at || t.created_at
    const ts = iso ? new Date(iso).getTime() : 0
    if (ts >= startOfToday) buckets.Today.push(t)
    else if (ts >= startOfToday - dayMs) buckets.Yesterday.push(t)
    else if (ts >= startOfToday - 7 * dayMs) buckets['Previous 7 days'].push(t)
    else buckets.Older.push(t)
  }
  return ['Today', 'Yesterday', 'Previous 7 days', 'Older']
    .map((label) => ({ label, threads: buckets[label] }))
    .filter((g) => g.threads.length)
}

// ent#359: starred chats are LIFTED OUT of the date groups, not merely copied
// above them. Showing a chat twice — once pinned, once in "Today" — makes the
// list lie about how many conversations there are, and clicking either row goes
// to the same place, so the duplicate carries no information.
export function partitionStarred(threads) {
  const list = Array.isArray(threads) ? threads : []
  return {
    starred: list.filter((t) => t && t.starred),
    rest: list.filter((t) => !(t && t.starred)),
  }
}

// ent#359: per-agent "waiting on you" counts for the agents block, summed from
// the unread counts already attached to each chat.
//
// A room contributes to every agent in it, because there is no single agent the
// conversation is "with" — if three agents are in a room you are behind on, all
// three rows should say so. Since trinity-enterprise#959 the backend counts a
// room's unread for its members (an agent's messages after the reader's room
// cursor), so a room's count arrives here like a chat's.
export function unreadByAgent(threads) {
  const out = {}
  for (const t of Array.isArray(threads) ? threads : []) {
    const n = Number(t?.unread) || 0
    if (n <= 0) continue
    const names = Array.isArray(t.agent_names) && t.agent_names.length
      ? t.agent_names
      : (t.agent_name ? [t.agent_name] : [])
    for (const name of names) out[name] = (out[name] || 0) + n
  }
  return out
}

// ent#364 / #2424: asks per agent — the ask twin of `unreadByAgent`.
//
// Deliberately a SEPARATE map, never summed into the unread count. The two are
// different facts about different obligations: an ask is waiting on you to
// DECIDE, an unread reply on you to READ. PortalSidebar has said so since
// ent#364; what it lacked was this half.
export function asksByAgent(asks) {
  const out = {}
  for (const a of Array.isArray(asks) ? asks : []) {
    const name = a?.agent_name
    if (!name) continue
    out[name] = (out[name] || 0) + 1
  }
  return out
}

// The aggregate badge's accessible name.
//
// #2424: it counted ASKS and said "agents" — two asks raised by one agent read
// as "2 agents are waiting on your answer". The number was right and the noun
// was wrong, and the two only diverge when a single agent raises more than one
// ask, which is why nobody caught it.
//
// Resolved toward asks rather than agents, because the row badges added
// alongside this now answer "which agent" — so the header's job is "how many
// decisions", and that is a count of asks.
export function askBadgeTitle(count) {
  const n = Number(count) || 0
  if (n <= 0) return ''
  return `${n} ${n === 1 ? 'ask is' : 'asks are'} waiting on your answer`
}

// trinity-enterprise#610 (D3/D13): the unread badge's accessible name. The
// count is arrivals (agent messages AND deliverables addressed to you), so the
// noun is "new" — "replies" was true only while messages were the one arm.
export function unreadBadgeTitle(count) {
  const n = Number(count) || 0
  if (n <= 0) return ''
  return `${n} new you haven't read`
}

// The agent row's accessible name.
//
// #2424: this composed unread replies and the availability chip and never
// mentioned asks, so a blocked agent's title was the bare "Open ws-sage" — the
// pending decision was unreachable for a screen-reader user as well as
// invisible. Asks lead: a decision outranks unread chatter.
export function agentRowTitle({ label, name, unread = 0, askCount = 0, chipTitle = '', hasDraft = false } = {}) {
  const who = label && label !== name ? `${label} (${name})` : (label || name || '')
  const asks = Number(askCount) || 0
  const reads = Number(unread) || 0

  const parts = []
  if (asks > 0) parts.push(`${asks} ${asks === 1 ? 'ask' : 'asks'} waiting on you`)
  // trinity-enterprise#610 (D3): the count is ARRIVALS — agent messages and
  // deliverables addressed to you — so it says "new", not "replies".
  if (reads > 0) parts.push(`${reads} new`)
  // trinity-enterprise#657: the Draft mark beside the name, in words too.
  if (hasDraft) parts.push('an unsent draft')

  const base = parts.length ? `${who} — ${parts.join(', ')}` : `Open ${who}`
  return chipTitle ? `${base} — ${chipTitle}` : base
}

// #2159 capped the roster at five so a long fleet could not push chats below
// the fold. #2424: the cap is a plain roster-order slice, so on any fleet larger
// than five the agent WAITING ON YOU is as likely as not to be behind the
// toggle — observed with an agent 11th of 12 while the header advertised its
// two asks.
//
// Ask-bearing agents are appended, not floated to the top: re-sorting on a
// transient count moves rows under the cursor between refreshes, which is the
// same reason the roster is not re-sorted by availability. So the first N stay
// exactly where they were and the visible list simply grows.
export const AGENT_COLLAPSE_LIMIT = 5

//
// trinity-enterprise#657: an agent holding an UNSENT DRAFT is lifted the same
// way — "a Draft mark visible without opening the chat" is false for a row
// hidden under "N more". Same append-not-float rule, same reason.
//
// ent#621: `keep` is one more member of the same family — the agent you are
// LOOKING AT is never collapsed out. It is the belt rather than the braces: the
// sidebar auto-expands when a key walk lands beyond the fold (Decision 27/37),
// and this is what holds the active row visible in a list the person collapsed
// by hand.
export function visibleAgentRows(roster, {
  expanded = false, askCounts = {}, draftAgents = null, limit = AGENT_COLLAPSE_LIMIT, keep = null,
} = {}) {
  const list = Array.isArray(roster) ? roster : []
  if (expanded) return list

  const head = list.slice(0, limit)
  const shown = new Set(head.map((a) => a?.name))
  const counts = askCounts || {}
  const drafted = draftAgents instanceof Set ? draftAgents : new Set()
  const waiting = list.filter((a) => a?.name && !shown.has(a.name)
    && ((Number(counts[a.name]) || 0) > 0 || drafted.has(a.name) || a.name === keep))
  return waiting.length ? [...head, ...waiting] : head
}

export function totalUnread(threads) {
  return (Array.isArray(threads) ? threads : [])
    .reduce((sum, t) => sum + (Number(t?.unread) || 0), 0)
}

// ent#359: whether a turn that just finished should clear its unread badge.
//
// Only when the user is still looking at that thread. The conversation's send
// is an async closure that outlives its component, so the "turn done" event
// fires even after the user navigated away mid-turn — which is the main way a
// reply legitimately arrives unseen. Marking read unconditionally cleared
// exactly the badge the feature exists to show, making it near-unreachable in
// normal use (open a chat, and it is marked read; stay, and it is marked read;
// leave, and it was marked read anyway).
export function shouldMarkTurnRead(completedSessionId, openSessionId) {
  return !!completedSessionId && completedSessionId === openSessionId
}

// #2133/#2214: how long the client may wait for a reply before concluding it
// has lost track of the turn. The server owns the turn timeout and sends the
// budget with every dispatch (`wait_budget_seconds` on the 202) and every
// reattach (`in_flight_wait_budget_seconds` on the history response), so a
// current backend never forces the client to guess.
//
// This literal is therefore DELIBERATELY FROZEN at the pre-#2214 server bound
// — `(2 × (300 + 10 + 300) + 60)s` — because its only remaining audience is a
// backend that predates the per-agent bound, whose real ceiling WAS exactly
// this number. Do NOT "sync" it with the new server arithmetic: the server
// bound is per-agent now (there is no one number to mirror), and re-sizing this
// to, say, the 3600-default arithmetic would make a client of an OLD backend
// wait ~2h for a turn that server killed at ~21min. When the budget field is
// unreadable on a NEW backend, under-waiting degrades to the honest
// "lost track — check shortly" message with no Retry — never a double-bill.
export const REPLY_MAX_WAIT_MS_FALLBACK = (2 * (300 + 10 + 300) + 60) * 1000

// #2214: the budget pick, extracted from the component so it is testable
// without a mount harness (the ent#392 rule — decidable logic lives here).
// A positive server budget wins; anything else (absent field from an old
// backend, 0, NaN, negative) falls back to the frozen literal above.
export function resolveWaitBudgetMs(budgetSeconds) {
  const s = Number(budgetSeconds)
  return s > 0 ? s * 1000 : REPLY_MAX_WAIT_MS_FALLBACK
}

// ent#361: @mentioning another agent from a 1:1 turns it into a group chat.
//
// The pattern MIRRORS the rooms engine's `_MENTION_RE`
// (`@([A-Za-z0-9][A-Za-z0-9_-]{0,99})`) so that what looks like a mention here
// is what the engine will treat as one there. If the two drift, a user gets a
// room built around a handle the engine then renders as plain text.
//
// Resolution is against the CALLER'S ROSTER, and that is the whole safety
// story: an @name that is not an agent shared with this user stays plain text,
// exactly as it does in a room. It is not an error and must never be reported
// as one — telling someone "no such agent" would answer, for any string they
// care to type, whether an agent by that name exists on the instance.
const MENTION_RE = /@([A-Za-z0-9][A-Za-z0-9_-]{0,99})/g

export function mentionedAgents(content, roster, { exclude = [] } = {}) {
  const names = new Set(
    (Array.isArray(roster) ? roster : []).map((a) => a && a.name).filter(Boolean),
  )
  const skip = new Set(exclude.filter(Boolean))
  const out = []
  const seen = new Set()
  for (const m of String(content || '').matchAll(MENTION_RE)) {
    const name = m[1]
    if (!names.has(name) || skip.has(name) || seen.has(name)) continue
    seen.add(name)
    out.push(name)
  }
  return out
}

// Normalise a room onto the thread shape the sidebar renders, so one list
// component handles both kinds.
//
// The `agents` / `participants` split is the interesting part, and it shipped
// wrong once: the rooms LIST returns `agents` (identities of the agent
// participants still in the room), while `participants` — objects with
// `kind`/`identity` — is the DETAIL shape. Reading only the detail shape here
// produced an empty list for EVERY room, so a room row drew no avatars at all,
// and the unit test did not catch it because it mocked the response with the
// field production does not send. Both shapes are accepted, and both are
// pinned in portalSidebarIA.spec.js.
export function normalizeRoomRow(r) {
  const fromList = Array.isArray(r?.agents) ? r.agents : null
  const fromDetail = (r?.participants || [])
    .filter((p) => p && p.kind === 'agent')
    .map((p) => p.identity)
  return {
    ...r,
    title: r?.name,
    last_message_at: r?.last_message_at || r?.created_at,
    agent_names: fromList && fromList.length ? fromList : fromDetail,
  }
}

// The avatars to show on one chat row: every participant for a room, the single
// agent for a thread. Capped — a room with eight agents must not push the title
// out of the row.
export const ROW_AVATAR_LIMIT = 3

export function rowAgents(t, limit = ROW_AVATAR_LIMIT) {
  const names = Array.isArray(t?.agent_names) && t.agent_names.length
    ? t.agent_names
    : (t?.agent_name ? [t.agent_name] : [])
  return { shown: names.slice(0, limit), overflow: Math.max(0, names.length - limit) }
}

export function shortDate(iso) {
  try { return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) }
  catch { return '' }
}

export function threadTitle(t) {
  return (t.title || '').trim() || 'New chat'
}

// A chat's name in a chat list. Main is named by its role (ent#523), as its tab,
// the header and the Inbox name it; its stored title is whatever the generator
// made of its first message.
export function chatRowTitle(t) {
  return t?.is_main ? MAIN_TAB_LABEL : threadTitle(t)
}

// --- Chat titles (ent#473) --------------------------------------------------
// The client-side mirror of `services/chat_title.py::normalize_chat_title`,
// so a person is told BEFORE the request; the server stays the authority and
// its named 400 (`invalid_title`) is rendered verbatim when the two disagree.
export const CHAT_TITLE_MAX_CHARS = 100
export const TITLE_EXAMPLE = 'Q3 invoice discrepancy'

// Control characters other than \t/\n/\r are dropped as whitespace; a line
// break INSIDE the trimmed text is a refusal rather than a silent join.
// eslint-disable-next-line no-control-regex
const CONTROL_RE = /[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]/g

export function normalizeChatTitle(raw) {
  if (typeof raw !== 'string') return { ok: false, reason: 'empty', message: chatTitleProblem('empty') }
  const s0 = raw.trim()
  if (/[\n\r]/.test(s0)) return { ok: false, reason: 'multiline', message: chatTitleProblem('multiline') }
  const s = s0.replace(CONTROL_RE, ' ').split(/\s+/).filter(Boolean).join(' ')
  if (!s) return { ok: false, reason: 'empty', message: chatTitleProblem('empty') }
  if (s.length > CHAT_TITLE_MAX_CHARS) {
    return { ok: false, reason: 'too_long', message: chatTitleProblem('too_long', s.length) }
  }
  return { ok: true, title: s }
}

export function chatTitleProblem(reason, have = 0) {
  if (reason === 'multiline') return `A title is one line — remove the line breaks. Example: ${TITLE_EXAMPLE}`
  if (reason === 'too_long') {
    return `Keep the title to ${CHAT_TITLE_MAX_CHARS} characters or fewer (this one is ${have}). Example: ${TITLE_EXAMPLE}`
  }
  return `A title can't be empty. Example: ${TITLE_EXAMPLE}`
}

// The sentence for a rename the SERVER refused. A named 400 carries the
// rule's own sentence; anything else degrades to one that still names the
// next action, never a bare status.
export function renameFailureMessage(err) {
  const detail = err?.response?.data?.detail
  if (detail && typeof detail === 'object' && detail.code === 'invalid_title' && detail.message) {
    return String(detail.message)
  }
  if (err?.response?.status === 404) return "This chat isn't yours to rename any more — reload to see the current list."
  return "Couldn't save the new title. Check your connection and try again."
}

// --- The agent's chats as tabs (ent#451, #2579) -----------------------------
// This user's threads with the active agent, most recent first, as the tab
// strip above the thread. Rooms are not an agent's tabs (a room has no single
// agent subject), and another agent's threads are not this agent's.
//
// #2579 REVERSES one half of the 2026-09-06 ruling, deliberately. The ruling —
// "a new chat exists (tab and sidebar row) once its first message is sent" —
// stays true for the THREAD: nothing is created before the first message, and
// this function still never invents a row. What changed is the STRIP: pressing
// New chat and seeing nothing at all change is the defect the operator
// reported, so an unsaved ACTIVE chat is drawn as a provisional tab labelled
// "New chat" with `thread: null` behind it.
//
// The provisional tab is keyed ONLY off the caller's explicit `draft` intent,
// never off "the active id is not in the list". That distinction is the whole
// safety of it: a cold deep link to a thread the cross-agent batch has not
// listed yet would otherwise wear a "New chat" label over a real conversation.
// It carries no special styling either — the label IS the mark, and a second
// visual language for a tab that lives for one round trip is noise.
//
// It is inserted directly AFTER Main, which is the slot the real row takes
// once the list carries it (the sort below falls back to `created_at`), so
// adoption swaps the tab in place instead of making it jump.
export const NEW_CHAT_TAB_ID = '__new_chat__'
export const NEW_CHAT_TAB_LABEL = 'New chat'

// ent#523: the pinned Main chat's tab label. A constant because three places
// have to agree on it — the strip, the details list, and the test — and a chat
// whose title is literally "Main" would otherwise be indistinguishable from it.
export const MAIN_TAB_LABEL = 'Main'

// trinity-enterprise#657: `draftKeys` is the drafts store's key set. A tab
// whose thread holds unsent text carries `hasDraft` (keyed on the TAB id, not
// the thread row — the born-here provisional tab has no row yet), and an
// unsaved chat with a `new:<agent>` draft is listed as the provisional tab
// even while another chat is open, so the place the person left their words
// stays reachable: the agent row lands on Main, and this tab is the only door.
// The unread fields one chat tab carries (see `agentChatTabs`).
function tabUnread(t, activeId) {
  const id = t.id || t.session_id
  const n = id === activeId ? 0 : Number(t.unread) || 0
  return {
    badge: n > 0 ? capCount(n) : null,
    badgeVariant: 'primary',
    badgeLabel: n > 0 ? `${t.is_main ? MAIN_TAB_LABEL : threadTitle(t)}${t.starred ? ', starred' : ''}, ${n} unread` : '',
  }
}

// trinity-enterprise#856: the arrival sort, as one comparator — Main first, then
// recency (`last_message_at`, else `created_at`), ties in list order (a stable
// sort, as before). Used
// both to take the arrival snapshot (`tabOrderFrom`) and, with no snapshot, to
// draw the strip, so there is one rule for "the order you arrived to".
function threadTs(t, field = null) {
  const iso = field ? t[field] : (t.last_message_at || t.created_at)
  const n = iso ? new Date(iso).getTime() : 0
  return Number.isNaN(n) ? 0 : n
}
const tabKey = (t) => t.id || t.session_id
const idDesc = (a, b) => (tabKey(a) < tabKey(b) ? 1 : tabKey(a) > tabKey(b) ? -1 : 0)
function arrivalCompare(a, b) {
  return (b.is_main ? 1 : 0) - (a.is_main ? 1 : 0) || threadTs(b) - threadTs(a)
}

/**
 * trinity-enterprise#856 — the arrival snapshot of one agent's strip: the ids
 * of EVERY non-room row of the agent, archived ones included, in the arrival
 * sort. Archived rows are ranked rather than pruned so a deep-linked archived
 * chat is drawn at its arrival slot and an Undo-close returns a tab to its own
 * place; `agentChatTabs` filters them at compute time.
 */
export function tabOrderFrom(threads, agentName) {
  if (!agentName) return []
  return (Array.isArray(threads) ? threads : [])
    .filter((t) => t && !t.is_room && t.agent_name === agentName)
    .slice()
    .sort(arrivalCompare)
    .map(tabKey)
}

// trinity-enterprise#856: `order` is the shell's arrival snapshot,
// `{ agent, ids }`. While it names THIS agent and has been taken (`ids` not
// null), the strip is drawn in that frozen order: a reply, a send, or a poll
// that re-sorts the thread list changes a badge and never a position. Ids the
// snapshot does not know (a chat born mid-visit) sit directly after Main —
// the provisional tab's slot — among themselves by `created_at`, never by
// recency, or two born chats would swap on a reply. Absent, untaken, or for
// another agent (the `convKey` fallback), the strip is the arrival sort.
export function agentChatTabs(threads, agentName, { activeId = null, draft = false, draftKeys = null, order = null } = {}) {
  if (!agentName) return []
  const holds = (key) => !!(key && draftKeys && typeof draftKeys.has === 'function' && draftKeys.has(key))
  const mine = (Array.isArray(threads) ? threads : [])
    .filter((t) => t && !t.is_room && t.agent_name === agentName)
    // ent#841 (operator ruling 2026-10-08): an archived chat is NOT a tab. Closing
    // a chat with its × archives it, and a tab that came straight back would be
    // a close that did nothing. One rule covers both ways a chat gets archived:
    // Reset's retired Main leaves the strip too (this reverses the ent#523
    // 2026-09-06 ruling that it "becomes the newest tab"), and is found, with
    // every other closed chat, in the sidebar's Archived group.
    //
    // The one exception is the chat ON SCREEN: a deep link to an archived chat
    // still draws its tab, so the strip never has a selection it cannot show.
    .filter((t) => !t.archived_at || (activeId && (t.id || t.session_id) === activeId))
  const frozen = order && order.agent === agentName && Array.isArray(order.ids) ? order.ids : null
  const rank = frozen ? new Map(frozen.map((id, i) => [id, i])) : null
  // Born mid-visit: after Main (-1 ranks before every snapshot id), newest first.
  const rankOf = (t) => (rank.has(tabKey(t)) ? rank.get(tabKey(t)) : -1)
  const tabs = mine
    .slice()
    // Main first, then recency (or the frozen rank). Sorted rather than spliced
    // so there is one comparator to reason about, and so a payload that
    // (wrongly) carries two Mains still produces a stable order instead of a
    // random one.
    .sort(rank
      ? (a, b) => (b.is_main ? 1 : 0) - (a.is_main ? 1 : 0) || rankOf(a) - rankOf(b)
        || threadTs(b, 'created_at') - threadTs(a, 'created_at') || idDesc(a, b)
      : arrivalCompare)
    .map((t) => ({
      id: t.id || t.session_id,
      // Main is named by its ROLE, never by its title: it is the same thread
      // for the life of the pair, and a derived title from whatever was said
      // in it first would make the pinned tab wander.
      label: t.is_main ? MAIN_TAB_LABEL : threadTitle(t),
      // The bookmark the approved design (board A3) draws on Main. It is the
      // one tab that is pinned rather than ordered, so it is the one that says
      // so in the strip rather than only in its position.
      pinned: !!t.is_main,
      thread: t,
      hasDraft: holds(`thread:${t.id || t.session_id}`),
      // ent#841: every chat but Main closes from its tab (Reset is Main's
      // retire action), and so does nothing already archived.
      closable: !t.is_main && !t.archived_at,
      // The star, on the tab: the same per-viewer state the sidebar row and the
      // header draw, so the strip says which of these chats you pinned.
      starred: !!t.starred,
      // Unread replies in a chat that is not on screen — the sidebar row's own
      // count, in the same solid blue (`primary`), so the tab says WHERE the
      // new message is. The strip is `fixed-width`, so the count appearing
      // shortens this tab's label and moves nothing beside it — no reserved
      // slot needed, which would cost every label its room. The open chat is
      // read by definition and never carries one.
      ...tabUnread(t, activeId),
    }))
  // #2579: the provisional tab. Only on an explicit draft, and only while no
  // real row already carries the active id — once the list catches up with the
  // adopted thread the real tab takes over in the same slot.
  //
  // trinity-enterprise#657: ALSO listed, inactive, while a `new:<agent>` draft
  // exists. Decided up front and inserted once — both cases share the slot.
  const activeIsProvisional = draft && !tabs.some((t) => t.id === activeId)
  const newChatDraft = holds(`new:${agentName}`)
  if (activeIsProvisional || newChatDraft) {
    const after = tabs.length && tabs[0].pinned ? 1 : 0
    tabs.splice(after, 0, {
      // Keyed to the adopted id when there is one, so the tab the person is
      // looking at keeps its identity across the gap between "the thread now
      // exists" and "the list says so".
      id: activeIsProvisional ? (activeId || NEW_CHAT_TAB_ID) : NEW_CHAT_TAB_ID,
      label: NEW_CHAT_TAB_LABEL,
      provisional: true,
      pinned: false,
      thread: null,
      hasDraft: activeIsProvisional && activeId ? holds(`thread:${activeId}`) : newChatDraft,
    })
  }
  return tabs
}

// The one exception to the ent#856 hold: a chat that goes from read to unread
// while you are on the agent comes to the front, right after Main. Without it a
// reply in a chat parked under "N more" lights a badge inside a closed menu —
// the notification says there is a new message and the strip shows nowhere.
//
// The chat you have OPEN keeps its exact slot: the strip is `fixed-width`, so
// the same index is the same place on screen, and a promotion can never push
// the open chat into the overflow (or out from under the pointer). Only the
// read→unread transition promotes; a second reply to an already-unread chat
// moves nothing. The result is a new snapshot, so the hold continues from it.
//
// Rows the strip does not draw (archived ones) stay right after the tab they
// followed, so an Undo-close still returns a chat beside its old neighbour.
export function promoteChatInOrder(order, threads, id, activeId = null) {
  if (!order || !Array.isArray(order.ids) || !id || id === activeId) return order
  const seq = agentChatTabs(threads, order.agent, { activeId, order })
    .filter((t) => t.thread && !t.pinned)
    .map((t) => t.id)
  if (!seq.includes(id)) return order
  const at = activeId ? seq.indexOf(activeId) : -1
  const drawn = seq.filter((x) => x !== id && x !== activeId)
  drawn.unshift(id)
  if (at >= 0) drawn.splice(at, 0, activeId)
  const visible = new Set(seq)
  const head = []
  const after = new Map()
  let anchor = null
  for (const x of order.ids) {
    if (visible.has(x)) { anchor = x; continue }
    if (anchor === null) head.push(x)
    else after.set(anchor, [...(after.get(anchor) || []), x])
  }
  const ids = [...head]
  for (const x of drawn) ids.push(x, ...(after.get(x) || []))
  // Nothing moved (the chat was already in front): keep the snapshot object, so
  // "held" stays checkable by identity and no watcher re-fires for nothing.
  if (ids.length === order.ids.length && ids.every((x, i) => x === order.ids[i])) return order
  return { agent: order.agent, ids }
}

// Per-chat unread counts of one agent's non-room rows — what `newlyUnreadIds`
// compares against to find the read→unread transition.
export function unreadSnapshot(threads, agentName) {
  const seen = new Map()
  if (!agentName) return seen
  for (const t of Array.isArray(threads) ? threads : []) {
    if (t && !t.is_room && t.agent_name === agentName) seen.set(tabKey(t), Number(t.unread) || 0)
  }
  return seen
}

// The chats that went from read to unread since `seen`. A chat `seen` has never
// counted (the list was still loading, or it was born this visit) is not a
// transition: arriving already sorted it by recency, and a born chat already
// sits beside Main. The open chat is read by definition and never promotes.
export function newlyUnreadIds(seen, threads, agentName, activeId = null) {
  if (!agentName || !seen) return []
  return (Array.isArray(threads) ? threads : [])
    .filter((t) => t && !t.is_room && t.agent_name === agentName)
    .filter((t) => {
      const id = tabKey(t)
      return id !== activeId && seen.get(id) === 0 && (Number(t.unread) || 0) > 0
    })
    .map(tabKey)
}

// #2579: does this agent already have a Main chat on screen? The shell asks
// before spending a per-agent round trip to mint one (the batch deliberately
// never mints, so a pair whose chats predate ent#523 has no Main in the list).
export function agentHasMain(threads, agentName) {
  if (!agentName) return false
  return (Array.isArray(threads) ? threads : [])
    .some((t) => t && !t.is_room && t.agent_name === agentName && !!t.is_main)
}

/**
 * ent#784 arm 4 — has this agent an EMPTY chat already? Its id, or null.
 *
 * The operator's 2026-10-05 ruling: opening an agent must not create a new
 * chat every time, so an empty one is REUSED and at most one exists per agent
 * at any moment. "Empty" is the same "unused" test ent#523 applied to an
 * unused Main, widened to any row that fits it: an unarchived, non-room thread
 * of this agent with no message sent — no `last_message_at`, and
 * `message_count` 0 or absent. Both halves are required, because the two
 * fields come from different reads: the cross-agent batch omits
 * `message_count` entirely, so counting an absent count as "used" would make
 * every row non-empty there, and treating a present count of 2 as empty
 * because `last_message_at` is missing would land the person in a used chat.
 *
 * Deterministic when legacy data holds several: **Main first**, then the newest
 * `created_at`, then the id — so the answer never depends on list order. Main
 * first is not a tiebreak detail: it is the row the tab strip pins and the one
 * every post-ent#523 pair already has, so reusing anything else would leave an
 * unused Main sitting beside the chat being typed in.
 *
 * Pure, like the rest of the rule: it reads the list it is handed and mints
 * nothing. The matching promise on the WRITE side is `Portal.vue`'s
 * `ensureMainListed`, which must not add a Main to an agent that already has
 * an empty chat.
 */
export function agentEmptyChat(threads, agentName) {
  if (!agentName) return null
  const empty = (Array.isArray(threads) ? threads : []).filter((t) => t
    && !t.is_room && t.agent_name === agentName && !t.archived_at
    && !t.last_message_at && !Number(t.message_count || 0))
  if (!empty.length) return null
  const ts = (t) => {
    const n = Date.parse(t.created_at || '')
    return Number.isFinite(n) ? n : 0
  }
  const id = (t) => t.id || t.session_id || ''
  empty.sort((a, b) => (b.is_main ? 1 : 0) - (a.is_main ? 1 : 0)
    || ts(b) - ts(a)
    || String(id(a)).localeCompare(String(id(b))))
  return id(empty[0]) || null
}

/**
 * #3795: does this transcript still read as a NEW chat?
 *
 * True when nothing in it is a turn — only `system` lines, the platform speaking
 * about the thread. Reset (ent#523) leaves exactly one such line in the Main it
 * mints, and the backend already counts that row as empty (`message_count` is
 * not bumped, so `agentEmptyChat` lands on it). The renderer must agree, or the
 * signpost hides the briefing it was meant to sit above.
 */
export function isNewChatTranscript(messages) {
  return !(Array.isArray(messages) ? messages : []).some((m) => m && m.role !== 'system')
}

// #2579: is this thread inside the window where a generated title may still
// land? Two `touch_portal_session(added=1)` calls happen per exchange (the
// user's message and the reply), and `_title_plan` gates on the PRE-turn
// `message_count <= 2` — so a post-turn count of 2..4 is exactly the `first`
// plus one `retry` window, and nothing wider.
//
// The `>= 2` floor is required, not defensive: `sessions-changed` fires from
// four sites in the conversation, one of them right after the voice path's
// `createSession` on a ZERO-message thread, and arming a settle cycle there
// would poll for a title nothing is generating.
//
// Main is NOT excluded. Its tab is labelled by role, but its sidebar row
// renders `threadTitle`, and post-ent#523 Main is the default landing thread —
// so excluding it left the single most common conversation showing its first
// message as its name.
export function titleSettling(t) {
  const n = Number(t?.message_count ?? 0)
  return n >= 2 && n <= 4
}

// #2579: the re-read schedule after a turn, in ms since turn-done.
//
// A best-effort refresh WINDOW, and deliberately NOT a mirror of the server's
// `PORTAL_TITLE_TIMEOUT_SECONDS` — that is operator-tunable, and a client that
// invents its own ceiling for a server budget is the #2133 class. Exhausting
// this schedule is therefore a trigger to ASK the authority (the health
// record), never a verdict that generation is broken.
export const TITLE_SETTLE_DELAYS_MS = [2000, 6000, 16000]

// #2579: who may fetch the admin-only title-health endpoint. Request
// avoidance, not a security gate — `assert_admin` on the endpoint is the
// authority — but it matters that a portal client never asks: the endpoint is
// dead for that audience (the #2128 lesson), so the notice must be too.
export function shouldFetchTitleHealth(isPlatformSession, role) {
  return !!isPlatformSession && role === 'admin'
}

// The overflow trigger's label: counted, as the contract asks ("N more").
export function moreTabsLabel(n) {
  return `${n} more`
}

// --- New chat hotkey (ent#451, now one entry in the ent#621 map) ------------
// ⌘J on Mac, Ctrl+J elsewhere — ruled 2026-09-06 (⌘N is the browser's, ⌘⇧O
// declined). Plain modifier only: Shift/Alt variants are someone else's.
//
// The predicate is kept (its callers and its truth table are the contract) but
// the RULE now lives in `portalKeymap.js` with the other eight chords, so
// "what ⌘J means" has one answer. The map adds the physical `KeyJ` arm, which
// only widens the set: a layout whose `key` is not `j` now works too.
export function isNewChatHotkey(e) {
  return resolveWorkspaceKey(e) === 'new-chat'
}

export function isMacLike(platform) {
  return /mac|iphone|ipad|ipod/i.test(String(platform || ''))
}

// --- Generated-title health → an operator notice (ent#473) -------------------
// The settings panel renders what `GET /api/settings/portal-session-policy`
// reports under `title_generation`. Only a BAD state earns a notice: "ok" and
// "unknown" (no attempt yet this process) say nothing, because a panel that
// reassures on every load trains people to skip it.
export function titleGenerationNotice(health) {
  if (!health || typeof health !== 'object') return null
  const when = health.last_failure_at ? ` Last attempt: ${health.last_failure_at}.` : ''
  if (health.state === 'no_credential') {
    // The health record quotes the model gateway's reason (an unreadable
    // subscription token, no platform key the agent may use…), so the remedy
    // is named by the cause rather than always "add a key".
    const why = health.last_failure ? ` (${health.last_failure})` : ''
    return {
      level: 'warning',
      title: "Workspace chat titles aren't being generated",
      body: `No credential could answer for the agent${why}, so new chats keep a title taken from their first message. Assign the agent a Claude subscription the platform can read, or let it use the platform API key under Credentials.${when}`,
    }
  }
  if (health.state === 'failing') {
    const n = Number(health.consecutive_failures) || 0
    const why = health.last_failure ? ` (${health.last_failure})` : ''
    return {
      level: 'warning',
      title: 'Workspace chat titles are failing to generate',
      body: `${n} attempt${n === 1 ? '' : 's'} in a row failed${why}; new chats keep a title taken from their first message until the model call succeeds again.${when}`,
    }
  }
  return null
}

export function newChatHotkeyLabel(platform) {
  return chordLabel(findBinding('new-chat').chord, platform)
}

// #2101: bounded briefing hint grid. Order deterministically — a card with a
// real frontmatter description is a useful hint, a bare humanized slug is
// noise, so described cards come first (stable within each group; the backend
// list order is a directory walk, i.e. arbitrary). Collapsed, only the first
// HINT_COLLAPSE_LIMIT render; a counted toggle expands the rest in place.
export const HINT_COLLAPSE_LIMIT = 6

export function planHintDisplay(hints, expanded, limit = HINT_COLLAPSE_LIMIT) {
  const list = Array.isArray(hints) ? hints : []
  // String(): the backend types description as str|null, but a render error is
  // the wrong failure mode for a briefing card, so coerce defensively.
  const hasDesc = (h) => String((h && h.description) || '').trim()
  const described = list.filter((h) => hasDesc(h))
  const bare = list.filter((h) => !hasDesc(h))
  const ordered = described.concat(bare)
  const collapsible = ordered.length > limit
  return {
    visible: expanded || !collapsible ? ordered : ordered.slice(0, limit),
    total: ordered.length,
    collapsible,
  }
}

// ent#358: resolve a `/workspace?agent=<name>` landing.
//
// This is where anything that used to point at the Agent Detail Session surface
// arrives after the redirect. Such a link names an AGENT, never a thread, so
// "which conversation" has to be decided here: the caller's most recent thread
// with that agent, or a fresh one when there is none. `?new=1` forces fresh.
//
// Returns null when the query names no agent, or one the caller cannot reach.
// Not an error: the roster is the authority, and a stale or hand-edited link
// should land in the Workspace rather than in a dead end.
//
// `threads` is expected most-recent-first (as `fetchAllSessions` returns it),
// so the first match is the latest.
// An axios failure (`isAxiosError`, or a request that never got an answer) is
// the transport's story to tell. Anything else carrying a message is an Error
// we threw ourselves, and its text is more useful than a guess about the
// network.
function isTransportError(err) {
  const code = err?.code || ''
  return err?.isAxiosError === true
    || err?.request !== undefined
    || code === 'ECONNABORTED' || code === 'ERR_NETWORK' || code === 'ETIMEDOUT'
}

export function resolveAgentLanding({ agent, forceNew = false, agents = [], threads = [], drafts = null } = {}) {
  if (!agent || typeof agent !== 'string') return null
  if (!Array.isArray(agents) || !agents.some((a) => a && a.name === agent)) return null
  // ent#784: the same rule the sidebar's agent row uses (`agentLanding`), not a
  // second one — a deep link and a sidebar click must land in the same place.
  // `forceNew` is the one way past the whole precedence: `?new=1` says "a fresh
  // chat" in so many words, so it outranks a waiting draft and an empty chat
  // alike. Without it this door passes no `lastOpenSessionId` (a deep link
  // carries no session memory) but DOES pass the drafts map, so a deep link and
  // a sidebar click land on the same words.
  if (forceNew) return { agentName: agent, sessionId: null }
  return agentLanding({ agentName: agent, threads, drafts })
}

// ent#358: the Workspace is now the ONLY continuous-conversation surface, so a
// send failure it cannot explain is a dead end — there is nowhere else for the
// user to go and find out why. The backend already answers with a specific,
// user-facing reason ("The agent is busy", "The request timed out", "This
// conversation is already handling a message", "The agent couldn't respond (it
// may be offline)"); the UI was discarding it and rendering a bare
// "Not delivered · Retry", which reads the same whether the agent is stopped,
// busy, or the turn simply timed out.
export function deliveryFailureReason(err) {
  const detail = err?.response?.data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail.trim()
  // An Error we threw ourselves carries its own explanation and no `.response`.
  // Falling through to the network branch told the user their CONNECTION had
  // failed when in fact the request succeeded and the turn was still running —
  // which pushed them toward a Retry that re-ran and re-billed it.
  if (!err?.response && err?.message && !isTransportError(err)) return err.message
  // A ClientPortalError always sends a string. Anything else is a framework
  // shape (a 422 validation list, {msg: ...}) — say something true rather than
  // rendering "[object Object]" at the user.
  if (!err?.response) return "Couldn't reach Trinity — check your connection and try again."
  if (err.response.status === 413) return 'That message or attachment is too large.'
  if (err.response.status === 429) return 'Too many messages just now — wait a moment and retry.'
  return `The message wasn't delivered (error ${err.response.status}).`
}

// #2128 — one place decides what a click does to the selection, so single- and
// multi-select cannot drift, and the collapse case is testable with no harness.
//
// `multi: false` is the fail-safe shape: on a build with no rooms substrate a
// chat can only ever hold one agent, so clicking another REPLACES the pick
// rather than adding to it. Clicking the selected one clears it (the picker's
// Start button is disabled on an empty selection, so "none" is a reachable and
// harmless state — and a control you cannot un-press is worse).
//
// Always returns a NEW array; the caller's ref is never mutated in place.
export function applyAgentSelection(selected, name, { multi = false } = {}) {
  const list = Array.isArray(selected) ? selected : []
  const has = list.includes(name)
  if (!multi) return has ? [] : [name]
  return has ? list.filter((n) => n !== name) : list.concat(name)
}

// Collapse an existing selection when the capability turns out to be absent —
// a late roster, or the store's self-heal firing while the dialog is open.
// Keeps the MOST RECENT pick: in single-select, the last thing you clicked is
// what you chose. Identity when multi-select is live, or when there is nothing
// to collapse.
export function collapseSelection(selected, { multi = false } = {}) {
  const list = Array.isArray(selected) ? selected : []
  if (multi || list.length <= 1) return list
  return [list[list.length - 1]]
}

// #2161 — the stage escape, as a shape test rather than a param enumeration.
//
// `Portal.vue` renders ONE thing on its main stage, chosen by which route param
// is present: an agent page (`/workspace/a/:agentName`), a room
// (`/workspace/r/:roomId`), or a conversation (`/workspace/c/:sessionId`). Every
// handler that wants to hand the stage back to a fresh chat has to leave the
// current route first, and each one used to ask that question by listing the
// params it knew about.
//
// That list went stale three times. #2128 found `roomId` missing from guards
// written when `sessionId` was the only stage route; ent#360 then added
// `/workspace/a/:agentName` and did not revisit them, which is why "Start a
// chat" on the agent page did nothing at all — the chat was prepared behind a
// page that never yielded the stage.
//
// So the question is inverted, and it fails CLOSED: anything that is not the
// bare workspace root is a stage that must be left. A fourth stage route needs
// no edit here, and cannot silently re-break the button.
// A stage can also be named by the QUERY, not just the path. `?agent=` is the
// ent#358 landing spot and `?new=` forces a fresh thread; both are read at
// `bootstrap()`, which runs again after a sign-in. So a lingering `?agent=X`
// is not cosmetic: signing out at `/workspace?agent=X` and handing the browser
// to the next person makes THEIR first screen "You don't have access to X" —
// the previous session's agent name, surfaced to someone who never asked for
// it. That is the same class the path guard exists to close, so it belongs in
// the same predicate rather than in a second one somebody has to remember.
export const STAGE_QUERY_KEYS = ['agent', 'new', 'voice']

// The Workspace root. Two consumers: the stage guard below, and the brand
// mark's link target (ent#556, `PortalBrand`). It is the only route the mark
// may point at — a client session holds no `users` row, so a platform route
// would be a door that 404s or bounces to `/login` for exactly the audience
// this surface exists for, and a dead affordance is one of the two failures
// the brand corner must not have (the other being an unlabelled one).
export const WORKSPACE_ROOT = '/workspace'

// trinity-enterprise#610 (D9): the Inbox — the Workspace's landing and the brand
// mark's target. A NEW constant on purpose: `WORKSPACE_ROOT` is also
// `shouldEscapeStage`'s root and the sign-out destination, and bare `/workspace`
// keeps its meaning (the new-chat stage). Being a path that is not the root, the
// Inbox is a stage `shouldEscapeStage` leaves — the fail-closed rule holds.
export const WORKSPACE_INBOX = '/workspace/inbox'

// trinity-enterprise#610 (the 09-30 ruling, item 2): an agent's asks home, on
// every door and for platform users and clients alike — the Inbox's Action tab
// narrowed to that agent (§3g C2 `?from=`), or the whole tab when no one agent.
export function asksHomeRoute(agentName = null) {
  const query = { tab: 'action' }
  if (agentName) query.from = agentName
  return { path: WORKSPACE_INBOX, query }
}
// The "Open in Inbox" link, wherever a surface draws one (the asks-waiting line
// on Work and Info; a project's Needs you row, #3574): a 44px target on a touch
// screen and the design-system ring (A2 round 1's rule; round 2: keyed on the
// pointer, not the width — a tablet is touch too).
export const INBOX_LINK_CLASS = 'inline-flex items-center max-sm:min-h-11 [@media(pointer:coarse)]:min-h-11 text-action-primary-600 dark:text-action-primary-400 hover:underline rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40'

export function asksWaitingLabel(n) {
  const k = Number(n) || 0
  return k > 0 ? `${k} ${k === 1 ? 'ask' : 'asks'} waiting on you` : ''
}

export function shouldEscapeStage(path, query) {
  if (path && path.replace(/\/+$/, '') !== WORKSPACE_ROOT) return true
  if (!query) return false
  return STAGE_QUERY_KEYS.some((k) => query[k] !== undefined && query[k] !== null && query[k] !== '')
}

// #2258 — the accessible name of the sidebar's sign-out button, per principal.
//
// A platform user's workspace session IS their platform session (ent#357), so
// for them the button ends the platform session and must SAY so: "Sign out"
// promised less than it did, and "Leave workspace" (the alternative the issue
// weighed) would promise navigation while leaving a live credential in a
// browser the person just asked to leave — the reported bug with an honest
// sign on it. A client's button ends only their portal session, and says so.
// Pure so the label the view renders is the one the test pins.
// #3672 — the sidebar's ONE load verdict. The roster, the chat list and the
// asks feed land at different times, and each used to re-lay the list as it
// arrived (rows re-ordered and grew a subtitle when chats landed; an asked
// agent was appended past the collapse limit when asks landed). So the list
// shows skeleton rows until all three have a verdict, then renders in one
// pass. `resolved` is the shell's "bootstrap placed the caller" bit — roster
// and chats read, success OR failure (both catch). The asks feed counts as
// settled on a 404/403 (`asksAbsent`) or a failed read (`asksFailed`) too, so
// the list can never wait forever. Keyed on state, never a timer (§6). Strict
// booleans: a truthy stand-in is not a verdict.
export function sidebarSettled({ resolved = false, asksLoaded = false, asksAbsent = false, asksFailed = false } = {}) {
  return resolved === true && (asksLoaded === true || asksAbsent === true || asksFailed === true)
}

export const SIGN_OUT_LABEL_PLATFORM = 'Sign out of Trinity'
export const SIGN_OUT_LABEL_CLIENT = 'Sign out'

export function signOutLabelFor(isPlatformSession) {
  return isPlatformSession ? SIGN_OUT_LABEL_PLATFORM : SIGN_OUT_LABEL_CLIENT
}

// #2161 — client-facing names for the activity chart's trigger buckets.
//
// The bucket names are the backend's internal vocabulary (`_BUCKET_ORDER`), and
// the agent page already translates that vocabulary everywhere else it shows it
// (`triggerLabel`: `mcp` → "Tool call"). A legend reading "MCP" beside a row
// reading "Tool call" is the same fact in two languages on a page an external
// client may be reading.
//
// Presentation ONLY. These are never substituted into the `buckets` array the
// chart stacks by — those entries are the keys it indexes `by_type` with, so a
// translated array would find nothing and draw an empty chart.
export const PORTAL_BUCKET_LABELS = {
  'Chat/Tasks': 'Chat',
  'MCP': 'Tool call',
  'Channels': 'Messaging',
  'Public': 'Public link',
}

// ---------------------------------------------------------------------------
// ent#392 — composer typeahead: `/` for the agent's playbooks, `@` for agents.
//
// Both invocation syntaxes already worked and neither was discoverable: a
// client had to know the exact slug, and a near-miss parses as plain text with
// no feedback. Everything below is PURE and exported, because this project has
// no component-mount harness (`vitest` runs `environment: 'node'`) — so any
// decision left inside the component is a decision no test can reach. The
// components are dispatchers over these functions.
//
// OSS-core by decision (ent#392): deliberately ungated — no
// `requires_entitlement`, logic stays in the OSS tree. Recorded explicitly
// because CLAUDE.md's default for an enterprise-tracker feature is gated unless
// ruled otherwise, so the ruling must never be inferred later from the mere
// fact that it merged (the ent#326 / ent#384 discipline).
// ---------------------------------------------------------------------------

// The longest token the typeahead will look back over. This FLOORS the backward
// scan rather than merely capping the result: an unfloored scan walks the whole
// composer on every keystroke, and a pasted 100 KB blob then costs O(n) per key.
export const MAX_TYPEAHEAD_QUERY = 64

// Rows drawn at once. The `/` source is already belted to 24 server-side
// (`_bound_briefing_hints`, #2101), so this is layout, not safety.
export const TYPEAHEAD_LIMIT = 8

// "Preceded by a non-WORD char" — deliberately NOT "preceded by whitespace".
// A whitespace-only rule cannot fire in CJK (你好@rec), after an emoji, or after
// punctuation ((@bob, "@bob), while the non-word rule still closes every AC#6
// case: `50/50` (prev '0'), `and/or` (prev 'd'), `user@example.com` (prev 'r').
const WORD_CHAR_RE = /[A-Za-z0-9_]/
const WS_RE = /\s/

// Keys that move the caret without producing an input event. While the popup is
// open they close it and pass through: the alternative is accepting against
// bounds computed for a caret that has since moved.
const CARET_KEYS = new Set(['ArrowLeft', 'ArrowRight', 'Home', 'End', 'PageUp', 'PageDown'])

/**
 * Find the trigger token the caret is sitting in.
 *
 * → `null` | `{ kind: '/' | '@', start, end, query }`, where `[start, end)` is
 * the whole token — `start` from a backward scan, `end` from a FORWARD one.
 *
 * The forward scan is load-bearing. Without it the splice ends at the caret, so
 * accepting *alice* with the caret parked at `@bo|b` leaves `@alice b` — a
 * dangling tail that turns a correct mention into two wrong words.
 *
 * The trigger rule is deliberately STRICTER than `MENTION_RE`, which is
 * unanchored and therefore parses `user@example.com` as `@example`. Being
 * stricter is safe in the only direction that matters: the popup can never open
 * on something the parser would not see, so it can never offer a token that
 * silently degrades to plain text.
 *
 * `caretEnd` defaults to `caret`; a non-collapsed selection yields no trigger
 * (the user is selecting, not composing a token).
 */
export function detectTypeaheadTrigger(text, caret, caretEnd) {
  const s = String(text ?? '')
  const clamp = (n, fallback) => {
    const v = Number.isFinite(n) ? Math.trunc(n) : fallback
    return Math.min(Math.max(v, 0), s.length)
  }
  const c = clamp(caret, s.length)
  if (caretEnd !== undefined && caretEnd !== null && clamp(caretEnd, c) !== c) return null

  const floor = Math.max(0, c - MAX_TYPEAHEAD_QUERY - 1)
  let start = -1
  let kind = null
  for (let i = c - 1; i >= floor; i--) {
    const ch = s[i]
    if (WS_RE.test(ch)) return null                       // token boundary crossed
    if (ch !== '/' && ch !== '@') continue
    if (i === 0 || !WORD_CHAR_RE.test(s[i - 1])) { start = i; kind = ch; break }
    // A trigger char mid-word is not a trigger, but the scan CONTINUES past it:
    // that is what turns `see /etc/hosts` into a query of `etc/hosts`, which the
    // next rule then rejects. Returning null here instead would leave the same
    // input matching prose playbook titles through a shorter query.
  }
  if (start < 0) return null

  const query = s.slice(start + 1, c)
  // A query carrying a second trigger char is not a token anyone is naming.
  // (`@@bo` and `/@rec` do NOT hit this: the backward scan finds the INNERMOST
  // trigger, so their query is clean.)
  if (query.includes('/') || query.includes('@')) return null

  let end = c
  while (end < s.length && !WS_RE.test(s[end])) end++
  return { kind, start, end, query }
}

/**
 * Splice a chosen insert over the whole trigger token.
 *
 * Pure, DOM-free, and it takes no live caret — the trigger already carries its
 * own bounds, so this cannot splice against a caret that moved.
 *
 * The separator is decided HERE, never baked into the token. Baking a trailing
 * space into `@name` produced `Hello @alice  there` and turned `@| x` into
 * `@recon  x`; dropping it produced `@reconx`, which resolves to nothing and
 * degrades to plain text — the exact AC#4 failure this feature exists to close.
 */
export function applyTypeaheadInsert(text, trigger, insert, { separator = ' ' } = {}) {
  const s = String(text ?? '')
  if (!trigger || !Number.isInteger(trigger.start) || !Number.isInteger(trigger.end)) {
    return { value: s, caret: s.length }
  }
  const start = Math.min(Math.max(trigger.start, 0), s.length)
  const end = Math.min(Math.max(trigger.end, start), s.length)
  const body = String(insert ?? '')
  const nextChar = s.slice(end, end + 1)
  const spliced = body + (separator && !(nextChar && WS_RE.test(nextChar)) ? separator : '')
  return { value: s.slice(0, start) + spliced + s.slice(end), caret: start + spliced.length }
}

// The mention token, and ONLY the token — see the separator rule above.
export function buildMentionToken(name) { return `@${name}` }

/**
 * Can this agent be reached by an @mention at all?
 *
 * DERIVED from the real parser, never re-typed. Agent slugs are minted by
 * `sanitize_agent_name`, whose alphabet is `[a-zA-Z0-9_.-]` with NO length cap,
 * while the mention grammar allows no dot and stops at 100 characters. So
 * `data.scout` is a perfectly ordinary agent that `MENTION_RE` reads as `@data`
 * — a token that resolves to nothing and stays plain text. Nothing offers those
 * names today, so the failure is invisible; a typeahead that listed them would
 * MANUFACTURE it and make it look like a product bug.
 *
 * Asking `mentionedAgents` itself (rather than writing a second regex twelve
 * lines from the first) is the point: this file's own header says drift in this
 * grammar is its own bug class, and a hand-copied predicate is drift waiting to
 * happen. It also rejects names containing `@` or whitespace, which a
 * hand-written copy would have handled only by luck.
 *
 * (`MENTION_RE` carries /g. `matchAll` clones the regex, so `lastIndex` is never
 * advanced — but never call `.test()`/`.exec()` on it from new code.)
 */
export function isMentionable(name) {
  const n = String(name ?? '')
  if (!n) return false
  return mentionedAgents(buildMentionToken(n), [{ name: n }]).length === 1
}

// The `/` fallback rule, lifted out of PortalBriefing.vue so the card and the
// typeahead cannot diverge on what a hint inserts. Null-safe: the typeahead can
// reach it with a row from a roster that refreshed underneath it.
export function starterFor(p) {
  return String(p?.starter_prompt ?? '').trim() || String(p?.title ?? '')
}

// ---------------------------------------------------------------------------
// trinity-enterprise#584 — what an agent can do, and what you can ask it
// ---------------------------------------------------------------------------
//
// The briefing's hints are one of two things, and say which (`kind`): a
// `playbook` is a capability, described by its SKILL.md `description:`, and
// shows "No description yet" without one; a `use_case` is a prompt from the
// agent's template, shown under "What you can ask" and never as a capability
// with a missing description. A payload from before `kind` reads as playbooks.

const isUseCase = (h) => h?.kind === 'use_case'

// The Workspace rail's Info tab. The ladder never mixes tiers (an exposed
// playbook set wins outright), so one item decides the heading.
export function capabilitySection(capabilities) {
  const list = Array.isArray(capabilities) ? capabilities.filter(Boolean) : []
  const tier = list.length && list.every(isUseCase) ? 'use_cases' : 'playbooks'
  return {
    tier,
    items: list.map((c) => {
      const line = tier === 'use_cases' ? null : describeSkill(c.description)
      return {
        title: c.title,
        line: line ? line.text : null,
        missing: line ? line.missing : false,
        starter: c.starter_prompt,
      }
    }),
  }
}

// A new-chat hint card's second line: `{ text, missing }`, or null for a use case.
export function hintLine(h) {
  return isUseCase(h) ? null : describeSkill(h?.description)
}

// Empty-state copy. Exported so a test pins WHICH condition selects which line,
// and phrased so it never claims what the client cannot observe: `_agent_briefing`
// returns `[]` for a stopped or slow agent exactly as it does for one with no
// playbooks, and the roster is fetched once at mount. "This agent has no
// playbooks exposed" would therefore be a false claim about operator
// configuration for the ordinary state of an idle fleet.
// ---------------------------------------------------------------------------
// #2196 — the availability chip
// ---------------------------------------------------------------------------
//
// ONE rule, here, consumed by every surface that renders it (sidebar row today;
// picker, @-typeahead and briefing line next). Four inline `v-if`s across four
// components is how four surfaces end up disagreeing about the same agent — and
// there is no component-mount harness in this project (`package.json` carries no
// @vue/test-utils, jsdom or happy-dom), so a rule expressed in a template can
// only be guarded by regexing source, which catches deletion but never a wrong
// rule. A pure function is genuinely unit-tested.

export const AVAILABILITY_READY = 'ready'
export const AVAILABILITY_STOPPED = 'stopped'
export const AVAILABILITY_UNAVAILABLE = 'unavailable'
export const AVAILABILITY_UNKNOWN = 'unknown'

// ent#1201 — the member tier. A person on an agent shared to them as a member
// (`is_member_agent && !owned`, the same reading `PortalBriefing` uses) is
// keyed on the CARD, not on the session kind, so a platform login and a portal
// token get the same copy.
export const MEMBER_RESTARTING_NOTICE = 'Your assistant is restarting.'

export function viewerIsMemberTier(agent) {
  return !!agent?.is_member_agent && !agent?.owned
}

// True while the member's assistant is being started: its progress record's
// `assistant_ready` step is `in_progress`. `done`, `failed`, no step and no
// record are all "not starting" — a missing card must never hide a real stop.
export function assistantStarting(progress) {
  const steps = Array.isArray(progress?.steps) ? progress.steps : []
  return steps.some((s) => s?.key === 'assistant_ready' && s.state === 'in_progress')
}

// The set-up landing's one line, said the same way on the stage and in the
// sidebar; past the ceiling both say it is taking longer.
export const SETUP_PENDING_LINE = 'Your assistant is being set up'
export const SETUP_OVERDUE_LINE = 'This is taking longer than usual.'
// trinity-enterprise#1226: said only when the roster says the set-up failed
// and the team has been told. The overdue line above promises nothing, so it
// stays true when no one was told.
export const SETUP_STALLED_LINE = "We couldn't set up your assistant yet — the team has been told."

// The one place that picks the line, for the stage and the sidebar alike.
// Stalled wins at once, without waiting for the ceiling; overdue comes next.
export function setupLine({ stalled, overdue } = {}) {
  if (stalled === true) return SETUP_STALLED_LINE
  return overdue ? SETUP_OVERDUE_LINE : SETUP_PENDING_LINE
}

// The set-up landing's poll (ent#1201). While the roster says the viewer's
// agent is being set up, the shell re-reads it every few seconds, for at most
// three minutes; past that it says it is taking longer. trinity-enterprise#1226:
// it then keeps a slow phase, one read a minute up to thirty minutes, so a
// failure filed after the fast phase still reaches the page, and stops for good
// after that rather than polling forever.
// 'poll' | 'slow' | 'overdue' | 'idle' — idle once the flag clears, whatever
// the clock; the overdue line shows during 'slow' and 'overdue'.
export const SETUP_POLL_CEILING_MS = 3 * 60 * 1000
export const SETUP_SLOW_POLL_MS = 60 * 1000
export const SETUP_SLOW_POLL_CEILING_MS = 30 * 60 * 1000

export function setupPollVerdict({
  pending, elapsedMs, ceilingMs = SETUP_POLL_CEILING_MS, slowCeilingMs = SETUP_SLOW_POLL_CEILING_MS,
} = {}) {
  if (!pending) return 'idle'
  if (elapsedMs < ceilingMs) return 'poll'
  return elapsedMs < slowCeilingMs ? 'slow' : 'overdue'
}

// A turn refused because the agent is not running (the server's 502 whose copy
// ends "…its owner needs to start it."), re-said for a member-tier viewer in
// words that name no one. Null for any other viewer or any other refusal, so
// the caller keeps the server's own words.
export function memberTierRefusal(err, agent) {
  if (!viewerIsMemberTier(agent)) return null
  if (err?.response?.status !== 502) return null
  const detail = err.response.data?.detail
  return typeof detail === 'string' && /needs to start it/i.test(detail) ? MEMBER_RESTARTING_NOTICE : null
}

/**
 * The chip for one roster card, or `null` when nothing should be rendered.
 *
 * Null for `ready` AND for `unknown`: `unknown` means Trinity could not read
 * container state at all (an unreadable Docker socket marks every card at once),
 * so labelling it would put a warning on the whole roster over an infrastructure
 * fault the viewer can neither see nor act on. Fail-open — render as before.
 *
 * `detailed` distinguishes STOPPED from NO-CONTAINER, and defaults to false.
 * That is a disclosure decision, not a formatting one: to an external client the
 * two states differ only in whether the operator deleted or lost the agent, and
 * neither is actionable for them (starting an agent is an operator action, and
 * the Workspace deliberately has no start control). A platform session — an
 * operator looking at their own fleet — sees the distinction, because for them
 * it is the difference between "start it" and "find out what happened to it".
 *
 * Nothing here is derived from a Docker string: `availability` is one of four
 * server-chosen constants, and an unrecognised value renders nothing.
 */
export function availabilityChip(agent, { detailed = false, memberTier = viewerIsMemberTier(agent), starting = false } = {}) {
  const state = String(agent?.availability ?? '')
  // ent#1201: while a member's assistant is being started the progress card
  // speaks ("Your assistant is starting") and the row reads like a ready agent.
  if (memberTier && starting) return null
  if (state !== AVAILABILITY_STOPPED && state !== AVAILABILITY_UNAVAILABLE) return null

  // ent#1201: a member-tier viewer cannot start the agent and has nobody to
  // ask — the card's owner is a platform account they have never heard of — so
  // the copy names no one, and `detailed` does not apply.
  if (memberTier) {
    return { state, label: 'Restarting', variant: 'warning', title: MEMBER_RESTARTING_NOTICE }
  }

  const owner = String(agent?.owner ?? '').trim()
  // The card already carries the owner, so naming them costs nothing and is far
  // more actionable than "its owner".
  const who = owner ? owner : 'its owner'

  if (!detailed) {
    return {
      state,
      label: 'Unavailable',
      variant: 'warning',
      title: `This agent can't take a message right now — ask ${who} to start it.`,
    }
  }
  return state === AVAILABILITY_STOPPED
    ? {
      state,
      label: 'Stopped',
      variant: 'warning',
      title: `This agent is stopped — ask ${who} to start it.`,
    }
    : {
      state,
      label: 'Unavailable',
      variant: 'danger',
      title: `This agent has no running container — ask ${who} to start it.`,
    }
}

export const EMPTY_REASON_NO_PLAYBOOKS = 'No skills are available for this agent right now.'
export const EMPTY_REASON_NO_PEERS = 'No other agents are shared with you.'
export const EMPTY_REASON_NO_MENTIONABLE_PEERS =
  "The other agents shared with you can't be @mentioned — their names aren't valid mention handles."
export const EMPTY_REASON_NO_ROOM_PEERS = 'No other agents are in this conversation yet.'

function rank(haystack, query) {
  const h = String(haystack ?? '').toLowerCase()
  const q = String(query ?? '').toLowerCase()
  if (!q) return 0
  if (!h) return -1
  if (h.startsWith(q)) return 0
  // Word-start prefix: hint titles are PROSE up to 200 chars, not slugs, so a
  // bare substring rule makes a one-character query match nearly everything.
  for (let i = 1; i < h.length; i++) {
    if (!WORD_CHAR_RE.test(h[i - 1]) && h.startsWith(q, i)) return 1
  }
  return -1
}

// Stable rank-then-original-order. `Array.prototype.sort` is stable in every
// engine we target, but the index tiebreak makes that explicit rather than
// assumed.
function rankedBy(list, score) {
  return list
    .map((item, i) => ({ item, i, r: score(item) }))
    .filter((e) => e.r >= 0)
    .sort((a, b) => (a.r - b.r) || (a.i - b.i))
    .map((e) => e.item)
}

/**
 * `/` candidates.
 *
 * Returns a RECORD, not a bare array, because the popup has two different empty
 * states and the component must not re-derive which one it is: a source with no
 * playbooks shows one honest line, a query that matches nothing CLOSES the popup
 * (AC#6 — the user is writing "50/50", not picking).
 */
export function filterPlaybookCandidates(playbooks, query) {
  const source = (Array.isArray(playbooks) ? playbooks : [])
    .filter((p) => p && String(p.title ?? '').trim())
  const q = String(query ?? '')
  return {
    items: q ? rankedBy(source, (p) => rank(p.title, q)) : source.slice(),
    sourceCount: source.length,
  }
}

/**
 * `@` candidates.
 *
 * `enabled` is the #2128 capability gate, and it lives HERE rather than in the
 * component so it is tested rather than grepped: without a rooms substrate an
 * @mention is deliberately ordinary text, so offering a picker for it is a
 * dead-end affordance.
 *
 * Matching is case-insensitive on the slug AND the display label (AC#3 — the
 * roster shows labels, the parser keys on slugs), and unlike the playbook rule
 * it accepts a plain SUBSTRING. That divergence is deliberate: agent names are
 * short identifiers, frequently sharing a deployment prefix (`acme-scout`,
 * `acme-scribe`), so a strict prefix rule would fail the obvious query.
 */
export function filterAgentCandidates(roster, query, {
  exclude = [],
  requireMentionable = true,
  enabled = true,
} = {}) {
  if (!enabled) return { items: [], enabled: false, peerCount: 0, mentionableCount: 0 }
  const skip = new Set((Array.isArray(exclude) ? exclude : []).filter(Boolean))
  const peers = (Array.isArray(roster) ? roster : [])
    .filter((a) => a && a.name && !skip.has(a.name))
  const reachable = requireMentionable ? peers.filter((a) => isMentionable(a.name)) : peers
  const q = String(query ?? '').toLowerCase()
  const items = q
    ? rankedBy(reachable, (a) => {
      const slug = String(a.name).toLowerCase()
      const label = String(a.display_label || a.name).toLowerCase()
      const r = Math.min(...[rank(slug, q), rank(label, q)].map((n) => (n < 0 ? 99 : n)))
      if (r < 99) return r
      return (slug.includes(q) || label.includes(q)) ? 2 : -1
    })
    : reachable.slice()
  return { items, enabled: true, peerCount: peers.length, mentionableCount: reachable.length }
}

/**
 * Which honest line the popup shows when the source itself is empty.
 *
 * "No peers" and "peers exist but none is mentionable" are DIFFERENT statements
 * and neither may be told in place of the other — the second one is the P-3
 * class made visible instead of silent.
 */
export function typeaheadEmptyMessage(kind, result, { scope = 'roster' } = {}) {
  if (kind === '/') return EMPTY_REASON_NO_PLAYBOOKS
  if (!result || result.enabled === false) return null
  if (result.peerCount > 0 && result.mentionableCount === 0) return EMPTY_REASON_NO_MENTIONABLE_PEERS
  return scope === 'room' ? EMPTY_REASON_NO_ROOM_PEERS : EMPTY_REASON_NO_PEERS
}

// Bounded window + honest overflow count — the `planHintDisplay` house pattern
// (principle 28: unbounded data is contained, and the total is stated).
export function boundCandidates(list, limit = TYPEAHEAD_LIMIT) {
  const all = Array.isArray(list) ? list : []
  const n = Number.isInteger(limit) && limit > 0 ? limit : TYPEAHEAD_LIMIT
  return { visible: all.slice(0, n), overflow: Math.max(0, all.length - n) }
}

// ---------------------------------------------------------------------------
// ent#402 — sidebar search filters the AGENT roster too, not only the chats.
//
// Everything decidable lives here rather than in PortalSidebar.vue, because
// vitest runs `environment: 'node'` with no component-mount harness: a rule
// written inside the SFC is a rule no test can reach (the ent#392 precedent).
// ---------------------------------------------------------------------------

// Its own constant, deliberately not TYPEAHEAD_LIMIT: a sidebar row is taller
// than a typeahead row (avatar + label + slug + chips), so the two windows are
// answering different questions about the same list.
export const SIDEBAR_AGENT_RESULT_LIMIT = 8

export const SEARCH_PLACEHOLDER = 'Search agents and chats…'

/**
 * Agent matches for the sidebar search.
 *
 * Two properties are load-bearing and both live HERE rather than at the call
 * site, so a caller cannot get them wrong:
 *
 *  1. `requireMentionable: false`. `filterAgentCandidates` defaults it TRUE for
 *     the composer, where an un-mentionable slug is a dead-end pick. A sidebar
 *     row is not a mention — a dotted slug like `data.scout` opens perfectly
 *     well — so filtering by mentionability here would hide a real agent from a
 *     search for its own name.
 *  2. The window is `visibleAgentRows`, the #2424 rule the steady state already
 *     uses, NOT a plain `boundCandidates` slice. A slice is rank-ordered, so an
 *     agent with an open ask can fall past the window and be hidden from the
 *     result set — the exact failure #2424 fixed for the collapsed list, which a
 *     second bounding rule would quietly reintroduce for search.
 *
 * Returns a RECORD, because the section header, the toggle and the empty line
 * each need a different fact about the same result and must not re-derive it.
 */
export function searchAgents(roster, query, {
  askCounts = {},
  draftAgents = null,
  expanded = false,
  limit = SIDEBAR_AGENT_RESULT_LIMIT,
  // ent#621: the active agent is held in its own result list for the same
  // reason #2424 holds an asked one — see `visibleAgentRows`.
  keep = null,
} = {}) {
  const { items } = filterAgentCandidates(roster, query, { requireMentionable: false })
  const visible = visibleAgentRows(items, { expanded, askCounts, draftAgents, limit, keep })
  return {
    items,
    visible,
    total: items.length,
    hidden: Math.max(0, items.length - visible.length),
  }
}

/**
 * Which shape the search region is in.
 *
 * `roster-loading` wins outright: a two-character query typed while the roster
 * is still in flight must not read "No agents match." over a roster that has
 * not arrived — loading is not empty (design-system p15). `searching` describes
 * the CHAT request only; agents are filtered client-side over a roster already
 * in hand, so they render regardless of what the chat request is doing.
 */
export function sidebarSearchState({
  agentTotal = 0,
  chatCount = 0,
  chatsSearching = false,
  rosterLoading = false,
} = {}) {
  if (rosterLoading) return 'roster-loading'
  if (chatsSearching) return 'searching'
  if (agentTotal > 0 && chatCount > 0) return 'both'
  if (agentTotal > 0) return 'agents-only'
  if (chatCount > 0) return 'chats-only'
  return 'none'
}

/**
 * The honest lines, PER SECTION — never one combined sentence.
 *
 * A combined "Nothing matches" over-claims: the chat half is a server request
 * whose failure the view currently swallows into `[]`, so "nothing matches"
 * would assert something about chats that was never actually answered. Two
 * lines each state only what their own section knows, and neither can stand in
 * for the other: "nothing matched at all" is BOTH lines plus the hint, while
 * "agents matched, no chats" is the chats line alone.
 *
 * `agentsEmpty` exists because the STATE cannot express one real case. The chat
 * request's own flag is set on every keystroke and stays set until the request
 * settles, so `searching` covers the whole time someone is typing — and the
 * agent half is a client-side filter that already knows its answer. Reading the
 * agents line off the state alone left an agents section with a header, no rows
 * and no sentence for the entire typing session, which is the dead state this
 * function exists to prevent. `chats-only`/`none` already MEAN no agent matched,
 * so the flag only adds the arm the state cannot reach; loading still outranks
 * both (loading is not empty).
 */
export function searchEmptyLines(state, query = '', { agentsEmpty = false } = {}) {
  const q = String(query ?? '')
  const noAgents = agentsEmpty || state === 'chats-only' || state === 'none'
  const agents = (state !== 'roster-loading' && noAgents) ? 'No agents match.' : null
  let chats = null
  if (state === 'searching') chats = 'Searching chats…'
  else if (state === 'agents-only' || state === 'none') chats = 'No chats match.'
  const hint = state === 'none'
    ? (q ? 'Try another word, or clear the search.' : null)
    : null
  return { agents, chats, hint }
}

// The count, not the overflow — the toggle beside it already states how many
// are hidden, and a header that repeats it says the same thing twice.
export function agentResultsLabel(total) {
  const n = Number(total) || 0
  return n > 0 ? `Agents · ${n}` : 'Agents'
}

/**
 * The label on the ONE persistent toggle (#2159 — two v-if-alternated buttons
 * drop keyboard focus on collapse). Its count changes with the mode because it
 * expands a different list: the whole roster in the steady state, the match set
 * while searching.
 */
export function agentToggleLabel({
  searching = false,
  expanded = false,
  rosterCount = 0,
  matchCount = 0,
} = {}) {
  if (expanded) return 'Show fewer'
  return searching
    ? `Show all (${Number(matchCount) || 0} matches)`
    : `Show all (${Number(rosterCount) || 0})`
}

// While searching the toggle is only meaningful when it has something to do:
// something is hidden, or the list is expanded and can be collapsed back.
export function showAgentToggle({ searching = false, hidden = 0, expanded = false } = {}) {
  if (!searching) return true
  return expanded || (Number(hidden) || 0) > 0
}

/**
 * The room's `@` wake-set.
 *
 * Established by OBSERVING the running server, not by reading the engine: the
 * rooms module is a private submodule that is not even checked out here, so the
 * only trustworthy evidence is what `POST /api/rooms/{id}/messages` answers.
 * Posting `@<participant>` returned `{"mentions":["acme-scout"],"woke":["acme-scout"]}`;
 * posting `@<non-participant>` returned `{"mentions":[],"woke":[]}`.
 *
 * So a participant mention demonstrably wakes, and a non-participant mention
 * demonstrably wakes nobody on that turn — which is all this list needs, and
 * exactly why it is the participants. Offering the roster would put names in
 * front of the user with no evidence that choosing one does anything, the same
 * class of silent no-op as listing an un-mentionable slug.
 *
 * What is deliberately NOT claimed: that a non-participant mention has no effect
 * at all. requirements §5.12 records an engine-side newcomer-join path from
 * ent#361, and two empty response fields do not disprove it — a join would show
 * up as a participant change, which was not observed either way. If that path is
 * live, this list is narrower than the engine allows; recruiting then stays with
 * the explicit "+ Add agent" control, which is the honest home for an action
 * that spends money on another agent.
 *
 * Participants arrive as bare identities; the roster is joined in only to
 * recover display labels, so a participant the caller cannot see in their
 * roster still appears (it is in the room, so it is wakeable).
 */
export function roomMentionSource(participantNames, roster) {
  const byName = new Map(
    (Array.isArray(roster) ? roster : []).filter((a) => a && a.name).map((a) => [a.name, a]),
  )
  return (Array.isArray(participantNames) ? participantNames : [])
    .filter(Boolean)
    .map((n) => byName.get(n) || { name: n })
}

/**
 * The composer keymap, as data.
 *
 * A truth table rather than a substring assertion, and it fixes one thing the
 * current binding gets wrong: `@keydown.enter.exact` has no IME guard, so an IME
 * user's candidate-commit Enter sends the message mid-word.
 *
 * NO IMPLICIT SELECTION. `activeIndex` starts at -1 and a plain Enter accepts
 * ONLY with an explicit selection; otherwise it sends. The harm is asymmetric:
 * an accidental accept destroys typed work (a popup that merely happens to be
 * open — a paste, or prose like "check /status of the deploy" — would splice up
 * to 500 characters over the message), while an accidental send is the thing the
 * user was reaching for anyway. Tab still accepts the top row, and nobody
 * presses Tab to send.
 *
 * trinity-enterprise#738: Escape drops a "replying to" chip — innermost first.
 * An open popup takes the first Escape (`dismiss`), the chip the next one, and
 * only then does Escape reach the turn (the caller `preventDefault`s
 * `drop-reply`, which is what makes the turn-cancel listener yield).
 */
export function resolveComposerKey({
  key, shiftKey = false, ctrlKey = false, metaKey = false, altKey = false,
  isComposing = false, keyCode = 0,
  open = false, hasActive = false, hasCandidates = false, hasReply = false,
} = {}) {
  if (isComposing || keyCode === 229) return 'pass'
  // A faithful reproduction of Vue's `.exact`: any modifier falls through
  // unprevented and inserts a newline, exactly as today.
  const plainEnter = key === 'Enter' && !shiftKey && !ctrlKey && !metaKey && !altKey
  // ent#621 (Decision 36): the popup owns BARE arrows only. Claiming `⌥↓` —
  // and `preventDefault`ing it, which is what the caller does with `move-down`
  // — was a handler claiming a chord it never declared, so the Workspace's
  // switch-chat key died over an open @-popup. A modified arrow now falls
  // through to `pass`, where the shell's declared binding can have it.
  const bareArrow = !shiftKey && !ctrlKey && !metaKey && !altKey

  if (open) {
    if (key === 'Escape') return 'dismiss'
    if (key === 'ArrowDown' && bareArrow) return hasCandidates ? 'move-down' : 'close'
    if (key === 'ArrowUp' && bareArrow) return hasCandidates ? 'move-up' : 'close'
    if (key === 'Tab' && !shiftKey) return hasCandidates ? 'accept' : 'pass'
    if (plainEnter && hasCandidates && hasActive) return 'accept'
    if (CARET_KEYS.has(key)) return 'close'
  }
  if (key === 'Escape' && hasReply) return 'drop-reply'
  if (plainEnter) return 'send'
  return 'pass'
}

/**
 * Esc dismissal, as state rather than a boolean.
 *
 * ONLY Esc arms it. A click-outside, a capability change or an agent switch
 * closes WITHOUT arming — otherwise "type `@`, click away to read a message,
 * click back, type `b`" stays suppressed until the user deletes the `@`.
 *
 * Suppression then holds while the user is still editing the token they
 * dismissed: same kind, same start, and a query that EXTENDS the dismissed one.
 * Strict query equality was rejected because it un-dismisses on the very next
 * keystroke (Esc has to mean "stop offering this"); keying on `start` alone was
 * rejected because it is wrong in both directions — text inserted before the
 * token shifts `start` and re-opens, while a full retype at the same offset
 * stays suppressed forever.
 */
export function nextDismissState(trigger) {
  if (!trigger) return null
  return { kind: trigger.kind, start: trigger.start, query: trigger.query }
}

export function isSuppressed(dismissed, trigger) {
  if (!dismissed || !trigger) return false
  if (dismissed.kind !== trigger.kind || dismissed.start !== trigger.start) return false
  return String(trigger.query ?? '').startsWith(String(dismissed.query ?? ''))
}

/**
 * The sentinel an ACCEPT has to arm — and why accepting needs one at all.
 *
 * The splice only appends its separator when the character after the replaced
 * token is not already whitespace, so accepting mid-sentence leaves the caret
 * INSIDE the token that was just inserted: `Hello @bo| there` becomes
 * `Hello @alice| there`. Any recompute at that caret therefore re-detects the
 * very token the user just finished choosing — and one is guaranteed to happen,
 * because `setSelectionRange()` fires a `select` event whenever it moves the
 * caret, which is exactly what the accept does on `nextTick`. The popup would
 * reopen by itself, listing the agent that was just picked.
 *
 * Nothing is destroyed by that (the roving index is cleared, so Enter still
 * sends) but the panel visibly comes back over the composer having been
 * dismissed by a successful choice, which is the one outcome a pick must not
 * produce. Suppressing the resulting token is the honest statement: it has been
 * chosen, so stop offering it. Editing it back re-arms, exactly as after Esc,
 * because `isSuppressed` only holds while the query still EXTENDS the sentinel.
 *
 * Returns `null` when the caret landed past a separator (the common
 * end-of-message case), where nothing needs suppressing.
 */
export function dismissAfterInsert(value, caret) {
  return nextDismissState(detectTypeaheadTrigger(value, caret))
}

// Roving selection. `-1` means "nothing chosen", which is the state Enter reads
// (see resolveComposerKey), so it must survive an empty list.
export function nextActiveIndex(current, delta, length) {
  const n = Number.isInteger(length) ? length : 0
  if (n <= 0) return -1
  const cur = Number.isInteger(current) ? current : -1
  if (cur < 0) return delta > 0 ? 0 : n - 1
  return ((cur + delta) % n + n) % n
}

// A stale index is dropped, not clamped to a neighbour: after a roster refresh
// under an open popup, "the row that is now at index 5" is not the row the user
// chose, and inserting it is how `@undefined` (or the wrong agent) ships.
export function clampActiveIndex(current, length) {
  const n = Number.isInteger(length) ? length : 0
  if (n <= 0) return -1
  return Number.isInteger(current) && current >= 0 && current < n ? current : -1
}

// ---------------------------------------------------------------------------
// #2212 — dictation: which mic path to take, and what to SAY when it fails.
//
// Measured in Playwright's Chromium (secure context, mic permission granted,
// fake audio device): `webkitSpeechRecognition` exists, `start()` does not
// throw, and then NOTHING happens — no `start`, no `audiostart`, no `result`,
// no `error`, no `end` inside 15s. `continuous` also defaults to `false`, so
// even on a build where the service does answer, recognition ends at the first
// pause. That API is a browser-hosted, Google-backed service: we cannot fix it,
// cannot see into it, and it is the branch the component preferred whenever the
// object merely EXISTED.
//
// So the preference inverts: when the platform can transcribe server-side, we
// record locally and upload, because that path is ours end to end (a real HTTP
// status, a real error string, a real transcript). Web Speech stays as the
// no-key fallback — free and often fine in official Chrome — rather than the
// default.
// ---------------------------------------------------------------------------

// Below this, a "recording" is a click-through, not speech (~0.12s of Opus;
// a 2s clip measures ~24 KB). Kept as a named constant because it is also the
// threshold the "too short" message describes.
export const MIN_RECORDING_BYTES = 1500

// A speech attempt that produced no result and no error still failed, and the
// user needs to hear that rather than watch the mic quietly switch itself off.
export const SPEECH_NO_RESULT_MESSAGE =
  "Didn't catch anything — try again and speak once the mic turns red."

// The measured Chromium case: `start()` returns and the engine never reports
// anything at all. Without a watchdog the button stays lit forever, which is
// the one state that cannot be recovered from by waiting.
export const SPEECH_UNRESPONSIVE_MESSAGE =
  "Your browser's dictation service didn't respond — type your message instead."

export const RECORDING_TOO_SHORT_MESSAGE =
  'That recording was too short — hold the mic on while you speak.'

export const TRANSCRIPT_EMPTY_MESSAGE =
  "Didn't catch that — try again, or type your message instead."

export const TTS_FAILED_MESSAGE =
  "Couldn't play that reply aloud — the text is above."

// How long to wait for the browser's speech engine to say ANYTHING before
// declaring it unresponsive. Long enough not to trip a slow-but-working start,
// short enough that a dead engine does not look like a hung UI.
export const SPEECH_START_TIMEOUT_MS = 4000

// `serverStt` is the platform's honest answer ("an ElevenLabs key resolves"),
// NOT a browser capability — the previous gate mixed the two, so an instance
// with no provider still rendered a mic that could not work.
//
//   record  → MediaRecorder + POST /stt   (ours: real errors, real transcript)
//   speech  → browser Web Speech API      (no key needed; unfixable when broken)
//   null    → no mic control at all       (rather than a dead affordance)
export function resolveMicMode({ speechApi = false, canRecord = false, serverStt = false } = {}) {
  if (canRecord && serverStt) return 'record'
  if (speechApi) return 'speech'
  return null
}

// SpeechRecognitionErrorEvent.error codes. `aborted` returns null: it is what
// the user's own Stop click raises, and an "error" notice for a deliberate stop
// teaches people the feature is broken when it just obeyed them.
const SPEECH_ERROR_MESSAGES = {
  'not-allowed':
    'Microphone access is blocked — allow it for this site in your browser, then try again.',
  'service-not-allowed':
    "Your browser wouldn't let its dictation service run — type your message instead.",
  network:
    "Your browser's dictation service is unreachable — type your message instead.",
  'audio-capture': 'No microphone was found — check your input device.',
  'no-speech': "Didn't hear anything — try again and speak once the mic turns red.",
  'language-not-supported': 'Your browser cannot dictate in this language.',
  'bad-grammar': 'Your browser rejected the dictation request — type your message instead.',
}

export function speechErrorMessage(code) {
  if (code === 'aborted') return null
  if (code && SPEECH_ERROR_MESSAGES[code]) return SPEECH_ERROR_MESSAGES[code]
  // An unknown code is still a code: naming it beats "something went wrong",
  // and it is the string a support conversation actually needs.
  return code
    ? `Dictation stopped (${code}) — type your message instead.`
    : 'Dictation stopped unexpectedly — type your message instead.'
}

// getUserMedia / MediaRecorder rejections are DOMExceptions distinguished only
// by `name`. A denied permission previously returned from `catch {}` with no
// state change at all, which is indistinguishable from "started, then stopped".
export function recorderErrorMessage(err) {
  switch (err?.name) {
    case 'NotAllowedError':
    case 'SecurityError':
      return 'Microphone access is blocked — allow it for this site in your browser, then try again.'
    case 'NotFoundError':
    case 'OverconstrainedError':
      return 'No microphone was found — check your input device.'
    case 'NotReadableError':
      return 'Your microphone is in use by another app — close it and try again.'
    default:
      return "Couldn't start the microphone — type your message instead."
  }
}

// The /stt endpoint already answers with user-facing strings ("Voice input is
// not available", "Recording is too long", "Didn't catch that — please try
// again"); the component was throwing them away in a bare `catch {}`.
export function transcriptionErrorMessage(err) {
  const detail = err?.response?.data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail.trim()
  if (!err?.response) return "Couldn't reach Trinity to transcribe that — type your message instead."
  if (err.response.status === 429) return 'Too many voice messages just now — wait a moment and try again.'
  if (err.response.status === 413) return 'That recording is too long.'
  if (err.response.status === 404) return 'Voice input is not set up on this workspace — type your message instead.'
  return `Transcription failed (error ${err.response.status}) — type your message instead.`
}

// One verdict for a finished dictation attempt, so "what do we tell the user"
// is decided in exactly one place instead of across three event handlers that
// each fire in a different order per engine.
//
// Precedence is deliberate: an unresponsive engine outranks everything (it is
// the state the user cannot escape by waiting), then an explicit error code,
// then "we got words" (say nothing — the transcript IS the feedback), and the
// remaining case — ended, no words, no reason — is the silent failure this
// issue was filed for.
export function speechAttemptOutcome({ gotText = false, errorCode = null, timedOut = false } = {}) {
  if (timedOut) return SPEECH_UNRESPONSIVE_MESSAGE
  if (errorCode) return speechErrorMessage(errorCode)   // null when the user stopped it
  if (gotText) return null
  return SPEECH_NO_RESULT_MESSAGE
}

// What the recorded clip actually IS. Measured (Playwright, fake mic):
//
//   Chromium  rec.mimeType = "audio/webm;codecs=opus", chunk.type = same
//   Firefox   rec.mimeType = ""                      , chunk.type = "audio/ogg; codecs=opus"
//
// The component read `rec.mimeType || 'audio/webm'`, so every Firefox clip — the
// engine that has no Web Speech API and therefore ALWAYS records — was uploaded
// as `voice.webm` with `content-type: audio/webm` while containing Ogg. The
// chunks carry the truth when the recorder does not, so they are the fallback
// ahead of the constant.
export function resolveRecordingMimeType(recorderMimeType, chunks = []) {
  const fromRecorder = (recorderMimeType || '').trim()
  if (fromRecorder) return fromRecorder
  const fromChunk = (Array.isArray(chunks) ? chunks : []).find((c) => (c?.type || '').trim())
  return (fromChunk?.type || '').trim() || 'audio/webm'
}

// ---------------------------------------------------------------------------
// #2213 — the `/` typeahead must search every skill the agent offers
// ---------------------------------------------------------------------------
//
// `playbooks[]` is bounded for the hint-card grid (24 server-side, #2101), and
// the composer's `/` popup searched that same array — so on an agent with 33
// client-visible skills the tail was unreachable. Measured on a live instance:
// `GET /api/skills` in the container returned 33, the roster payload carried 24,
// and typing "probe 27" matched 0 rows with nothing on screen saying why.
//
// The roster now also ships `searchable_playbooks` (the same client-visible set,
// search-bounded, no descriptions) and `playbooks_total`. Search reads the former;
// `hiddenPlaybookCount` turns the latter into the honest "N not shown".

export function playbookSearchSource(agent) {
  const searchable = agent?.searchable_playbooks
  // Fall back to the card list when the field is absent, so a client talking to
  // an older backend keeps working exactly as before rather than losing `/`.
  if (!Array.isArray(searchable) || !searchable.length) {
    return Array.isArray(agent?.playbooks) ? agent.playbooks : []
  }
  // Review finding: `searchable_playbooks` deliberately ships without descriptions
  // (that is what keeps 200 entries cheap), and the popup renders
  // `secondary: c.description || ''` — so EVERY row lost its subtitle, including on
  // agents with fewer than 24 skills whose descriptions did ship on the card list.
  // Merge them back by title: the cards are a prefix of the same set, so this
  // restores the subtitle wherever one exists and leaves it blank only for the tail
  // that genuinely has none.
  const described = new Map(
    (Array.isArray(agent?.playbooks) ? agent.playbooks : [])
      .filter((p) => p && p.description)
      .map((p) => [p.title, p.description]),
  )
  if (!described.size) return searchable
  return searchable.map((p) => (
    p && !p.description && described.has(p.title)
      ? { ...p, description: described.get(p.title) }
      : p
  ))
}

// How many client-visible skills exist that the popup cannot even search. This is
// the difference between a bounded list and a dishonest one: `boundCandidates`
// already reports the rows it did not RENDER, but a payload-level truncation is
// invisible to it — the rows never arrived.
export function hiddenPlaybookCount(agent, searchableLength) {
  const total = Number(agent?.playbooks_total)
  if (!Number.isFinite(total) || total <= 0) return 0
  const have = Number.isInteger(searchableLength)
    ? searchableLength
    : playbookSearchSource(agent).length
  return Math.max(0, total - have)
}

// #2211 — composer auto-grow, without the scrollbar in an empty field
// ---------------------------------------------------------------------------
//
// `scrollHeight` EXCLUDES the border under `box-sizing: border-box`, and the
// composer has a 1px border per side. Assigning `height = scrollHeight` therefore
// left the field 2px shorter than the single line it must hold, so the browser
// showed a vertical scrollbar at ZERO characters. `overflow-y` was also never
// toggled, so the scrollbar stayed available below the ceiling.
//
// Pure so it can be tested without a DOM: the caller reads the three measurements
// and applies the result. It also lives here because BOTH composers
// (PortalConversation, PortalRoom) need it — two copies of this arithmetic is how
// one of them silently keeps the bug.
export function resolveComposerGrowth(metrics, max) {
  const { scrollHeight = 0, offsetHeight = 0, clientHeight = 0 } = metrics || {}
  const ceiling = Number.isFinite(max) && max > 0 ? max : 160
  // Measured, not hardcoded as 2: a future `border-2` must not reintroduce this.
  const borderY = Math.max(0, offsetHeight - clientHeight)
  const wanted = Math.max(0, scrollHeight) + borderY
  return {
    height: Math.min(wanted, ceiling),
    // Below the ceiling there is nothing to scroll, so the scrollbar must be gone
    // rather than merely unused.
    overflowY: wanted > ceiling ? 'auto' : 'hidden',
  }
}

/**
 * How an expired ask describes itself (ent#429).
 *
 * "Visibly expired" is not enough on its own: the #1142 sweep DELETES terminal
 * rows, so between lapsing and being swept an ask is the only evidence that a
 * question was ever asked — and "this expired" without a WHEN leaves the reader
 * unable to tell a question that lapsed an hour ago from one that lapsed in
 * March. The first is worth chasing; the second is history.
 *
 * Pure, and `now` is injected, because a component that formats its own dates is
 * a component whose wording no test can reach (the ent#392 rule for this file).
 *
 * Degrades to the bare sentence on anything it cannot read — a missing, garbled
 * or future `expires_at`. A wrong time is worse than no time here: the reader
 * would act on it.
 */
export function expiredLabel(expiresAt, now = Date.now()) {
  const bare = 'This expired before it was answered.'
  if (!expiresAt) return bare

  const at = Date.parse(expiresAt)
  if (Number.isNaN(at)) return bare

  const ms = now - at
  // A future timestamp means the row is not actually expired and something
  // upstream disagrees with us; say less rather than something false.
  if (ms < 0) return bare

  const mins = Math.floor(ms / 60000)
  if (mins < 1) return 'This expired moments ago, before it was answered.'
  if (mins < 60) return `This expired ${mins}m ago, before it was answered.`

  const hours = Math.floor(mins / 60)
  if (hours < 24) return `This expired ${hours}h ago, before it was answered.`

  const days = Math.floor(hours / 24)
  if (days < 30) return `This expired ${days}d ago, before it was answered.`

  // Past a month, "43d ago" stops meaning anything — a date does.
  return `This expired on ${new Date(at).toLocaleDateString()}, before it was answered.`
}

/**
 * Should this ask offer "open the conversation it belongs to"? (ent#429)
 *
 * `chat_id` is written at RAISE time so the ask is never homeless — but a link
 * is only useful when it goes somewhere the reader is not. Offered when the ask
 * names a thread AND that is not the thread already on screen; the agent page
 * and the sidebar pass no current thread, so there it is always offered.
 *
 * Additive by design: it never HIDES an ask from a thread it was not raised
 * against. The attachment exists so a scheduled run's question is durable and
 * findable, not to restrict where it may be answered — and an ask the reader
 * can see but not reach is the failure this closes, not one it should create.
 */
//
// trinity-enterprise#610 (the 09-30 ruling, amended): only for an ask a chat
// TURN raised (ent#734's `raised_in_turn`, the literal true). A background
// ask's `chat_id` is Main only as the reply target — it is not drawn there, so
// a link would send the reader to a chat where the ask is not. Its home is the
// Inbox.
export function askThreadLink(ask, currentSessionId = null) {
  if (ask?.raised_in_turn !== true) return null
  const target = ask?.chat_id
  if (!target) return null
  if (currentSessionId && target === currentSessionId) return null
  return target
}

// ---- ent#365: deliverables ------------------------------------------------

// The badge on a deliverable card. Keyed off the report's `display_hint`, which
// is the same enum the renderer dispatches on — so a hint the renderer knows
// always has a label, and one it does not degrades to the same honest word the
// fallback renderer is showing.
export const DELIVERABLE_KIND_LABELS = {
  table: 'Table',
  kpi: 'Metrics',
  markdown: 'Document',
  timeline: 'Timeline',
  json: 'Data',
}

export function deliverableKindLabel(displayHint) {
  return DELIVERABLE_KIND_LABELS[displayHint] || 'Report'
}

// Relative for recency, absolute for anything older than a week (principle 22).
// Locale-free by construction so it is testable: the absolute form is the ISO
// date, not a formatted one.
export function relativeTime(iso, now = Date.now()) {
  if (!iso) return ''
  const then = new Date(iso).getTime()
  if (!Number.isFinite(then)) return ''
  const diff = Math.max(0, now - then)
  if (diff < 60_000) return 'just now'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)}m ago`
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)}h ago`
  if (diff < 7 * 86_400_000) return `${Math.floor(diff / 86_400_000)}d ago`
  return new Date(then).toISOString().slice(0, 10)
}


// ---- ent#366: ratings ------------------------------------------------------

// The words differ by what is being rated, and the difference is deliberate: a
// message is judged as an answer ("did this help?"), a deliverable as a piece of
// work ("was this what you needed?"). Same underlying up/down.
export const RATING_LABELS = {
  message: { up: 'Helpful', down: 'Not helpful' },
  deliverable: { up: 'Useful', down: 'Not what I needed' },
}

export function ratingLabels(targetKind) {
  return RATING_LABELS[targetKind] || RATING_LABELS.message
}

// Clicking the rating you already gave is a no-op, not an un-rate: there is no
// retract endpoint, and silently clearing a score locally would show the person
// a state the server does not have.
export function nextRating(current, clicked) {
  return current === clicked ? null : clicked
}

// A negative rating is the one that opens the comment box (ent#366): the free
// text was always the valuable part, and asking a happy person to explain
// themselves is how you stop getting either.
export function shouldPromptForComment(rating) {
  return rating === 'down'
}

// The tally, as words. RAW COUNTS, never a percentage — one thumbs-down out of
// one rating is "100% negative", a number that looks like evidence and is not.
export const RATINGS_UNAVAILABLE_TEXT = 'Ratings unavailable right now.'
export const RATINGS_EMPTY_TEXT = 'No ratings yet.'

export function ratingTallyText(tally, targetKind = 'message') {
  if (!tally || tally.unavailable) return RATINGS_UNAVAILABLE_TEXT
  const up = Number(tally.up) || 0
  const down = Number(tally.down) || 0
  if (up + down === 0) return RATINGS_EMPTY_TEXT
  const labels = ratingLabels(targetKind)
  return `${up} ${labels.up.toLowerCase()} · ${down} ${labels.down.toLowerCase()}`
}

// What to tell someone after their words are saved. Both branches are honest:
// "passed to the agent" only when it was, and otherwise the comment is still
// recorded — never a promise of a follow-up that will not happen (AC #6).
export const FEEDBACK_SENT_TEXT = 'Thanks — passed on to the agent.'
export const FEEDBACK_RECORDED_TEXT = 'Thanks — recorded for the team.'

// `already_dispatched` (ent#366 review) reads as SENT, not merely recorded: the
// agent was handed this target's feedback on the first down-rating and one turn
// per person per target is the rule, so "passed on to the agent" is the true
// sentence. Only the no-skill and unknown cases fall back to "recorded".
const FEEDBACK_REACHED_AGENT = new Set(['dispatched', 'already_dispatched'])

export function feedbackAcknowledgement(captureFeedback) {
  return FEEDBACK_REACHED_AGENT.has(captureFeedback) ? FEEDBACK_SENT_TEXT : FEEDBACK_RECORDED_TEXT
}

// --- Agents at the centre (ent#523, landing rule replaced by ent#784) --------

// Where opening an agent lands you. ONE rule, called by every door that has to
// RESOLVE a landing: the sidebar/rail row via `landOnAgent`, the `?agent=` deep
// link via `resolveAgentLanding`, and — since ent#621 — the switch-agent KEYS,
// which call `landOnAgent` with the `lastOpenSessionId` arm 2 reads. The gesture
// doors still do not call this, because they already mean "fresh": New chat, the
// agent picker, and ⌘J.
//
// ent#784 reverses ent#523's rule: the default is a NEW, empty chat
// (`sessionId: null`), because most visits to an agent start new work and
// resuming cost two actions every time.
//
// The operator's 2026-10-05 ruling on ent#784 settles the precedence, and
// these are the arms, in order:
//
//   1. a link that names a CHAT opens that chat — not this function's job, and
//      unchanged (the `/workspace/c/:id` route never reaches here);
//   0. trinity-enterprise#856 (operator ruling 2026-10-13): the agent's most
//      recent chat with an UNREAD answer (`agentUnreadLanding`). A failed
//      chat-state read leaves every `unread` at 0, so this arm then yields
//      nothing and the next arm decides — the strip's badges are blank too;
//   2. `lastOpenSessionId`, the seam ent#621's agent-switch keys pass. Honoured
//      only when it still names a live, unarchived chat of THIS agent in
//      `threads` — the principal's own list — so a stale or forged id falls
//      through rather than landing somewhere it should not (the #3140 class);
//   3. the agent's chat holding an unsent DRAFT, newest edit first
//      (`draftedLandingFor`). A draft mark on the agent's row has to mean
//      "click here to continue", so this and the mark share one predicate
//      rather than two rules that agree today;
//   4. the agent's existing EMPTY chat, reused rather than adding another one;
//   5. a new chat.
//
// Arms 3 and 5 mint nothing server-side: a drafted `new:` chat and a fresh one
// are both `sessionId: null`, and the row is born on the first send
// (`newThread`, ent#451). Arm 4 opens a row that already exists. So landing
// repeatedly, however often, accumulates no empty chats.
//
// `drafts` is the drafts store's map (`{ key: { text, updatedAt } }`) passed in
// by the caller, never read from the store here: this stays a pure function
// every door can test without mounting the shell. Omitting it simply disables
// arm 3 — the old behaviour — rather than throwing.
export function agentLanding({ agentName, threads = [], lastOpenSessionId = null, drafts = null } = {}) {
  if (!agentName || typeof agentName !== 'string') return null
  const unread = agentUnreadLanding(threads, agentName)
  if (unread) return { agentName, sessionId: unread }
  if (lastOpenSessionId) {
    const row = (Array.isArray(threads) ? threads : []).find((t) => t && !t.is_room
      && t.agent_name === agentName && !t.archived_at
      && (t.id || t.session_id) === lastOpenSessionId)
    if (row) return { agentName, sessionId: lastOpenSessionId }
  }
  const drafted = draftedLandingFor({ agentName, threads, drafts })
  if (drafted) return { agentName, sessionId: drafted.sessionId }
  const empty = agentEmptyChat(threads, agentName)
  if (empty) return { agentName, sessionId: empty }
  return { agentName, sessionId: null }
}

// trinity-enterprise#856 landing arm 0: this agent's unarchived, non-room chat
// with `unread > 0` and the latest `last_message_at` (ties: id descending),
// Main included. Its id, or null.
export function agentUnreadLanding(threads, agentName) {
  if (!agentName) return null
  const hit = (Array.isArray(threads) ? threads : [])
    .filter((t) => t && !t.is_room && t.agent_name === agentName && !t.archived_at && (Number(t.unread) || 0) > 0)
    .sort((a, b) => threadTs(b, 'last_message_at') - threadTs(a, 'last_message_at') || idDesc(a, b))[0]
  return hit ? tabKey(hit) : null
}

// The sidebar's agent order (ent#523 AC 6).
//
// ent#491 owns "order by most recent collaboration" and is status-INCUBATING,
// so this deliberately does NOT implement it. What ships is the deterministic
// order the AC itself states — the primary companion first, then recency, then
// name — with `primaryName` as the seam ent#491 will fill. Alphabetical-by-slug
// was the alternative and is worse for exactly the reason ent#523 exists: it
// sorts by a handle nobody thinks in.
export function orderRosterAgents(agents, threads, primaryName = null, pinned = null) {
  const list = Array.isArray(agents) ? agents.slice() : []
  const lastSeen = collaborationRecency(threads)
  // ent#491: a session-stable snapshot may override the derived recency, so a
  // reply arriving does not re-sort the list under the cursor. Absent (the
  // default) the derived values are used, which is what every existing caller
  // and test expects.
  const at = (name) => {
    if (!name) return 0
    const p = pinned && Object.prototype.hasOwnProperty.call(pinned, name)
      ? Number(pinned[name]) : NaN
    return Number.isFinite(p) ? p : (lastSeen.get(name) || 0)
  }
  const rank = (a) => (a?.name && a.name === primaryName ? 1 : 0)
  return list.sort((a, b) =>
    rank(b) - rank(a)
    || at(b?.name) - at(a?.name)
    || String(a?.name || '').localeCompare(String(b?.name || ''))
  )
}

/**
 * Per-agent "when did I last collaborate with this agent", in ms (ent#491).
 *
 * A ROOM counts for every agent in it — the `unreadByAgent` rule, for the same
 * reason: there is no single agent a multi-agent conversation is "with", so
 * working in a room with three agents is recent collaboration with all three.
 * Before this, `orderRosterAgents` skipped rooms outright (`t.is_room`), so an
 * agent you only ever work with in a room ranked as never-used and sat at the
 * bottom under the alphabetical tiebreak.
 *
 * A room's `last_message_at` is real since ent#491's backend half; for an empty
 * room it is absent and `created_at` is the honest fallback, which is what
 * `normalizeRoomRow` already supplies.
 *
 * Exported so the store can seed its session snapshot from exactly this rule
 * rather than a second copy of it.
 */
export function collaborationRecency(threads) {
  const lastSeen = new Map()
  const bump = (name, n) => {
    if (!name) return
    if (n > (lastSeen.get(name) || 0)) lastSeen.set(name, n)
  }
  for (const t of Array.isArray(threads) ? threads : []) {
    if (!t) continue
    const iso = t.last_message_at || t.created_at
    const n = iso ? new Date(iso).getTime() : 0
    if (!Number.isFinite(n) || n === 0) continue
    const names = Array.isArray(t.agent_names) && t.agent_names.length
      ? t.agent_names
      : (t.agent_name ? [t.agent_name] : [])
    for (const name of names) bump(name, n)
  }
  return lastSeen
}

// The one-line preview under an agent's name: the last thing said in any of
// your chats with it (AC 6). Returns null with nothing to show, so the row
// keeps its two-line footprint instead of reserving space for an empty string.
export function agentPreview(threads, agentName) {
  if (!agentName) return null
  const mine = (Array.isArray(threads) ? threads : [])
    .filter((t) => t && !t.is_room && t.agent_name === agentName && t.last_message_at)
  if (!mine.length) return null
  const ts = (t) => {
    const n = new Date(t.last_message_at).getTime()
    return Number.isNaN(n) ? 0 : n
  }
  const newest = mine.slice().sort((a, b) => ts(b) - ts(a))[0]
  // The thread TITLE, not the message body: the sidebar list is viewer-scoped
  // metadata (#2198) and carries no message content, so a body preview would
  // need a second fetch per agent — the N+1 that batch call exists to remove.
  const label = threadTitle(newest)
  return label === 'New chat' ? null : label
}

// What the composer says when the agent cannot take a message (AC 10).
//
// A LABEL, never a disabled input: disabling relocates the dead state rather
// than removing it, and the person can still type, queue their thought and read
// why it will not go yet. The server's 502 stays the real refusal — this only
// sets the expectation before they hit Enter. Returns null while the agent can
// run, including on `unknown`, which is not evidence of anything.
export function composerAvailabilityNotice(agent, { memberTier = viewerIsMemberTier(agent), starting = false } = {}) {
  const chip = availabilityChip(agent, { detailed: true, memberTier, starting })
  if (!chip) return null
  return { state: chip.state, message: chip.title }
}

// --- Answering an ask (ent#468) ----------------------------------------------

// What the person is told after their answer lands.
//
// The decision this issue asked for is RENDER, not drop: on an opt-in agent an
// answer sets real work in motion and spends the owner's budget, so the person
// who caused that is told it happened. ent#364's AC — "the answer reaches the
// agent and it resumes" — was true in the backend and invisible in the product.
//
// Consumes BOTH fields the answer response carries, which is the AC's "either
// both or neither":
//   * `status` is the gate. Only a row the server calls `answered` earns a
//     confirmation — anything else means the answer did not land the way this
//     copy would claim, and saying "Sent" over it would be the over-claim
//     ent#430 spent a blocker removing from the field below.
//   * `resume_requested` is the wording, and it is a report of INTENT
//     (`_resume_requested`'s own contract): the dispatch is backgrounded, so
//     "is picking this up" is the honest tense — not "has finished", and not a
//     promise the turn succeeded. A failure after this point surfaces as a
//     FAILED execution row and an audit entry on the operator's side.
//
//   * #4502 — an agent that is NOT RUNNING is not picking anything up.
//     `resume_requested` says a wake was requested; whether it could be
//     delivered is `wake_state`, which the answer response never carries (the
//     dispatch that learns the agent is stopped runs after it). So the caller
//     passes the roster's `availability` for the agent: `stopped` and
//     `unavailable` say only "Sent.", and so does a row that already reads
//     `wake_state: 'pending'`. `unknown` (Docker could not be asked) and an
//     agent the roster does not list keep the sentence — the dispatch itself
//     still tries in that case. And `verified: false` — the caller could not
//     read the roster just now — says only "Sent.": a roster from page load is
//     not evidence the agent is still running.
//
// Returns null when there is nothing honest to say, so the caller renders
// nothing rather than an empty line.
const NOT_RUNNING = new Set(['stopped', 'unavailable'])
export function answerConfirmation(answered, agentLabel = null, { availability = null, verified = true } = {}) {
  if (!answered || answered.status !== 'answered') return null
  const who = (agentLabel || answered.agent_name || 'the agent')
  const deferred = answered.wake_state === 'pending' || NOT_RUNNING.has(availability) || verified === false
  return answered.resume_requested === true && !deferred
    ? `Sent — ${who} is picking this up.`
    : 'Sent.'
}

// How long a confirmation stays before it clears itself. Long enough to read a
// short sentence you were not waiting for, short enough that it never becomes
// furniture — and it is a CONSTANT rather than a prop because the answer to
// "how long should this be up" does not vary by surface.
export const ANSWER_CONFIRMATION_MS = 6000

// Every agent row's preview + timestamp, in ONE pass over the thread list.
//
// The two helpers below each scan the whole list, and the sidebar template
// called them per row and twice each (a `v-if` and an interpolation) — so a
// 10-agent roster over 200 threads did ~8k iterations per render, on a surface
// that re-renders on every store tick. Same rules, same output; the cost is
// O(threads + agents) instead of O(rows × threads × 4).
export function agentRowMeta(threads, now = Date.now()) {
  const newest = new Map()
  const title = new Map()
  for (const t of Array.isArray(threads) ? threads : []) {
    if (!t || t.is_room || !t.agent_name || !t.last_message_at) continue
    const n = new Date(t.last_message_at).getTime()
    if (!Number.isFinite(n)) continue
    if (n > (newest.get(t.agent_name) || 0)) {
      newest.set(t.agent_name, n)
      title.set(t.agent_name, threadTitle(t))
    }
  }
  const out = {}
  for (const [name, n] of newest) {
    const label = title.get(name)
    out[name] = {
      // Same rule as `agentPreview`: an untitled chat is no preview, because a
      // row reading "New chat" under every agent is noise.
      preview: label === 'New chat' ? null : label,
      time: compactAge(n, now),
    }
  }
  return out
}

// The tight form, split out so `agentRowTime` and `agentRowMeta` cannot drift
// on what "2d" means.
function compactAge(then, now) {
  const diff = Math.max(0, now - then)
  if (diff < 60_000) return 'now'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)}m`
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)}h`
  if (diff < 7 * 86_400_000) return `${Math.floor(diff / 86_400_000)}d`
  return new Date(then).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

// The agent row's right-hand timestamp (ent#523, board A3): when you last
// heard from this agent, in the tightest form that is still unambiguous.
//
// Deliberately NOT `relativeTime` above, which other surfaces use and which
// says "just now" / "5m ago" / "2026-09-07". This column is a few characters
// wide beside a name and a preview, so it drops the "ago" the position already
// implies and shows a month-day past a week — the shape the design draws
// (`now` · `12m` · `2d` · `Aug 21`). Two formats because there are two jobs,
// not because one of them was overlooked.
export function agentRowTime(threads, agentName, now = Date.now()) {
  if (!agentName) return ''
  let newest = 0
  for (const t of Array.isArray(threads) ? threads : []) {
    if (!t || t.is_room || t.agent_name !== agentName || !t.last_message_at) continue
    const n = new Date(t.last_message_at).getTime()
    if (Number.isFinite(n) && n > newest) newest = n
  }
  if (!newest) return ''
  return compactAge(newest, now)
}

// ---------------------------------------------------------------------------
// #2580 — one shape for a message row, built in three places.
//
// `PortalConversation` constructs a thread row from history (`loadThread`), from
// a completed turn (`deliver`) and from a reattached turn (`reattach`). The
// defect the issue reports is that two of those three dropped the persisted
// `id`, so a reply the user had just watched arrive carried no id and
// `<PortalRating v-if="item.message.id">` hid the thumbs until the next page
// load — arbitrary, from the reader's side, since an older reply two lines up
// had them.
//
// A shared mapper rather than three corrected object literals: this is exactly
// the #2211 shape (a fix landing in one twin and not the other), and it is also
// the only form the rule can be TESTED in — `vitest.config.js` pins
// `environment: 'node'` with no mount harness, so a rule living inside an SFC
// is a rule no test can execute.
//
// `id` defaults to `null`, never `undefined`: the consumer's gate is a
// truthiness test either way, but a row whose id is explicitly null says "this
// was built without one" where a missing key says nothing at all.
/**
 * trinity-enterprise#754: the two "ran without approval" facts of a reply that
 * just landed, in the shape `assistantRow` takes, from either shape the reply
 * arrives in: the streaming path's row (`gateSelfApproved`, mapped by
 * `replyFromHistory`) or the synchronous fallback's raw `POST …/chat` body
 * (`gate_self_approved`). True only when the server said true.
 */
export function turnGateFlags(data) {
  return {
    gate_self_approved: (data?.gateSelfApproved ?? data?.gate_self_approved) === true,
    gate_self_approved_by_viewer: (data?.gateSelfApprovedByViewer ?? data?.gate_self_approved_by_viewer) === true,
  }
}

export function assistantRow({ content = '', id = null, my_rating = null,
                               source = null, voice_call_id = null,
                               execution_id = null, gate_self_approved = false,
                               gate_self_approved_by_viewer = false } = {}) {
  return {
    role: 'assistant',
    content,
    id: id || null,
    myRating: my_rating || null,
    source: source || null,
    voiceCallId: voice_call_id || null,
    // #3166: the turn that wrote the row.
    executionId: execution_id || null,
    // trinity-enterprise#754: the turn went through without approval because
    // the asker is the approver, and whether the viewer is that person.
    selfApproved: gate_self_approved === true,
    selfApprovedByViewer: gate_self_approved_by_viewer === true,
  }
}

// The reply a just-finished turn produced, read out of the history payload the
// client polls anyway (`awaitPersistedReply`).
//
// `baseline` is taken BEFORE dispatch (`replyBaseline`): the newest assistant
// row is only this turn's reply if it differs from the baseline, otherwise it
// is the PREVIOUS turn's and would be shown twice. Returns null while that is
// the case, which is the caller's "keep waiting".
//
// This is where the id was being lost. The persisted row was already in hand —
// it is what the count is derived from — and only its content and cost were
// carried out of the function.
//
// #2694: found by IDENTITY, not by count. The history read is now a window of
// typed turns plus the spoken rows of the calls among them, so between the
// baseline read and a poll the window can shift by a whole call — a count
// would never grow, the poll would idle out, and a turn that answered would
// be reported as "check shortly". The baseline is the id of the newest TYPED
// assistant row (`replyBaseline`); a reply is new when that id changed. A
// row with any `source` — spoken (`voice`), a completion report, a message the
// agent sent between turns (`proactive`, ent#1221) — is never this turn's
// answer: typed is `!source`, the backend's `_TYPED = "source IS NULL"`. The count
// survives only as the fallback for a row with no id (the best-effort write).
export function latestTypedReply(messages) {
  const rows = Array.isArray(messages) ? messages : []
  for (let i = rows.length - 1; i >= 0; i--) {
    const m = rows[i]
    if (m && m.role === 'assistant' && !m.source) return m
  }
  return null
}

function typedReplyCount(messages) {
  return (Array.isArray(messages) ? messages : [])
    .filter((m) => m && m.role === 'assistant' && !m.source).length
}

// What a reply must differ from: taken BEFORE dispatch, from the same rows the
// poll will read (the server's newest rows, or the local thread on a reattach).
export function replyBaseline(messages) {
  const last = latestTypedReply(messages)
  return { id: last?.id || null, count: typedReplyCount(messages) }
}

// A missing session id is not an empty conversation. The portal backend resolves
// it to the pair's Main chat, so the baseline read must make the same request and
// let the server name the thread. Otherwise Main's last reply looks new as soon
// as the streaming dispatch adopts the resolved session.
export async function readReplyBaseline(fetchHistory, sessionId) {
  try {
    const data = await fetchHistory(sessionId || null)
    return replyBaseline(data?.messages)
  } catch {
    return replyBaseline([])
  }
}

// #3166: `executionId` is the turn this caller is waiting on. Once the server
// sends `execution_id` on its rows, only the row carrying that id is this
// turn's reply: another turn on the same thread (the chat open in two tabs) can
// land its reply first, and a row with no id (a completion report) belongs to
// no turn. Without the field (an older backend) or without an id, the identity
// and count rules below still apply.
export function replyFromHistory(messages, baseline, executionId = null) {
  const rows = Array.isArray(messages) ? messages : []
  if (executionId && rows.some((m) => m && 'execution_id' in m)) {
    for (let i = rows.length - 1; i >= 0; i--) {
      const m = rows[i]
      if (m && m.role === 'assistant' && m.source !== 'voice' && m.execution_id === executionId) {
        return replyFields(m)
      }
    }
    return null
  }
  const last = latestTypedReply(rows)
  if (!last) return null
  const base = baseline && typeof baseline === 'object'
    ? baseline
    : { id: null, count: Number(baseline) || 0 }
  const isNew = last.id && base.id
    ? last.id !== base.id
    : typedReplyCount(messages) > (Number(base.count) || 0)
  if (!isNew) return null
  return replyFields(last)
}

function replyFields(row) {
  return {
    response: row.content,
    id: row.id || null,
    myRating: row.my_rating || null,
    // trinity-enterprise#610: the stored time, which places a chat-turn ask
    // before this reply without the browser's clock (`placeAsksInThread`).
    at: row.created_at || null,
    // trinity-enterprise#754: a just-landed reply shows "ran without
    // approval" without waiting for a reload.
    gateSelfApproved: row.gate_self_approved === true,
    gateSelfApprovedByViewer: row.gate_self_approved_by_viewer === true,
  }
}

// #3166: history is stored in save order, so two turns that overlap on one
// thread read Q_A, Q_B, R_A, R_B after a reload. Each typed reply that names
// its turn is moved to directly after the question of the same turn (and that
// turn's earlier replies). A reply stays where it is when its question is not
// in the window or carries no id, or when the move would cross a voice call's
// rows, whose folding depends on their position.
// trinity-enterprise#594: `executionIdOf` reads the turn id off a row — the
// stored `execution_id` by default, the mapped `executionId` when the rows are
// the transcript's own (a page prepended above the window is paired again).
const storedExecutionId = (m) => m?.execution_id
export function pairRepliesWithQuestions(messages, { executionIdOf = storedExecutionId } = {}) {
  const out = []
  for (const m of Array.isArray(messages) ? messages : []) {
    const eid = m && m.role === 'assistant' && !m.source ? executionIdOf(m) : null
    if (eid) {
      const qi = out.findIndex((x) => x && x.role === 'user' && !x.source && executionIdOf(x) === eid)
      if (qi !== -1) {
        let at = qi + 1
        while (at < out.length && executionIdOf(out[at]) === eid) at += 1
        if (at < out.length && out.slice(at).every((x) => !x?.source)) {
          out.splice(at, 0, m)
          continue
        }
      }
    }
    out.push(m)
  }
  return out
}

// trinity-enterprise#610 §3g S4 — the read's optimistic zero, and its rollback.
// `optimisticRead` zeroes a chat's unread and returns the ENTRY it wrote;
// `rollbackRead` restores the count only while that very entry is still in
// the state. Identity, not value: a refresh that replaced the state (the server
// has spoken since) is left alone, so a late failure never resurrects a count
// the server already settled. Known limit (round-3 review F6): a second read of
// an entry that is ALREADY zero writes nothing, so if the first write then
// fails its rollback restores the count although the second write succeeded —
// wrong until the next poll (≤20 s), never persisted.
export function optimisticRead(state, key) {
  const before = state && state[key]
  if (!before || !(Number(before.unread) > 0)) return { state, written: null }
  const entry = { ...before, unread: 0 }
  return { state: { ...state, [key]: entry }, written: { entry, before } }
}

export function rollbackRead(state, key, written) {
  if (!written || !state || state[key] !== written.entry) return state
  return { ...state, [key]: written.before }
}

// abilityai/trinity#3356 — a star click must survive a chat-state read that was
// already in flight when it happened.
//
// The defect: `refreshThreads` replaces the whole chat-state map with what
// `GET /chat-state` returned. A read that LEFT before the star's PUT landed (the
// 20 s poll, a turn finishing, a thread opening) answers with the pre-click
// state and overwrites the optimistic star — the server has the star, the
// screen does not, and the second click "works" only because it re-sends the
// same PUT after the stale read has gone by.
//
// The guard keeps each local write as an override until a read that STARTED
// after the write SETTLED has come back — only that read is evidence of the
// server's state. One logical clock orders the three events; a later write to
// the same key replaces the earlier one, so a stale settle or failure from a
// double click cannot touch the newer intent. Generic over the value, because
// ent#841's tab close (an `archived_at` on the thread list) has the same race
// against the same refresh.
export function createWriteGuard() {
  let clock = 0
  const pending = new Map() // key → { value, settledAt }
  return {
    begin(key, value) {
      const w = { value, settledAt: null }
      clock += 1
      pending.set(key, w)
      return w
    },
    // `ok` false drops the override (the caller reverts the screen). Returns
    // whether `w` was still the live write for `key` — a superseded write's
    // outcome changes nothing.
    settle(key, w, ok) {
      if (pending.get(key) !== w) return false
      if (ok) { clock += 1; w.settledAt = clock } else pending.delete(key)
      return true
    },
    // Call when a read is ISSUED; pass the token to `live` with its result.
    readStarted() {
      clock += 1
      return clock
    },
    // The overrides a read issued at `token` cannot have seen, as key → value.
    // Overrides that read DID see are retired here: the server has spoken.
    live(token) {
      const out = new Map()
      for (const [key, w] of [...pending]) {
        if (w.settledAt !== null && token > w.settledAt) pending.delete(key)
        else out.set(key, w.value)
      }
      return out
    },
    get size() { return pending.size },
  }
}

// The chat-state map with the live star overrides laid over it. Returns the
// same object when nothing differs, so an idle refresh costs no copy.
export function applyStarOverrides(state, live) {
  let out = state || {}
  for (const [key, starred] of live) {
    const cur = out[key]
    if (!!cur?.starred === starred) continue
    if (out === state) out = { ...state }
    const i = key.indexOf(':')
    out[key] = { ...(cur || { kind: key.slice(0, i), id: key.slice(i + 1) }), starred }
  }
  return out
}
