<!--
  trinity-enterprise#610 — one Inbox tab's rows.

  A bounded list (principle 28): its own scroll, the total stated above it
  ("70 · latest 50 shown"), and rows that are real `<button>`s in visual order,
  so Tab walks them and Enter / Space opens one (principle 23). Presentational:
  the rows arrive built (`portalInbox.js`), selection is the parent's, and the
  only thing this emits is "open this one".

  Two honest states a row can be drawn in without leaving the list (principle 5,
  D8/D11): a chat that was just READ keeps its place with no count, and an ask
  that ENDED while selected keeps its place drawn ended — both until the
  selection moves on.

  The one row that does leave: an ask the reader just answered themselves
  ("answer, then next", `crossing`). It holds its ended badge for a beat
  (`done`), then its height collapses (`leaving`) and the rows below follow it
  up. The container owns the timing and drops the row when the collapse is over;
  here it is two class arms on that one row, so nothing else in the list moves
  (principle 29: a height transition, not a snap; no motion when reduced).
-->
<template>
  <div class="flex flex-col min-h-0 h-full">
    <!-- trinity-enterprise#856: the head line is one fixed 44px box — the
         ghost select's own height — so a control in `#head-end` (Action's sort)
         fits inside it, and the line is the same box with or without one. The
         Inbox's loading reserve draws the same box (PortalInbox.vue). -->
    <div class="shrink-0 h-11 px-4 flex items-center justify-between gap-2" data-testid="inbox-list-head">
      <p
        class="min-w-0 truncate text-[11px] font-semibold uppercase tracking-wide tabular-nums text-gray-500 dark:text-gray-400"
        :title="headExact || undefined"
        data-testid="inbox-list-total"
      ><span :aria-hidden="headExact ? 'true' : undefined">{{ head }}</span><span v-if="headExact" class="sr-only">{{ headExact }}</span></p>
      <slot name="head-end" />
    </div>
    <!-- `relative`: each ask row's spoken kind is `sr-only` (absolute). With no
         positioned ancestor it escaped this scroll box and stretched the PAGE
         to the list's full height, so the whole shell scrolled away (sign-off). -->
    <!-- The 4px between rows is each row's own `pb-1`, INSIDE the collapsing
         track, so it goes with the row; a sibling margin (`space-y`) would stay
         behind and jump when the row is removed. The list's bottom pad is `pb-1`
         for the same total. -->
    <ul class="relative flex-1 min-h-0 overflow-y-auto px-2 pb-1" :aria-label="label" data-testid="inbox-list">
      <!-- One track, 1fr → 0fr: the height an `auto` row cannot animate. The
           wrapper is the grid item (min-h-0, so the track can reach zero) and
           clips ONLY while leaving — clipped all the time it would cut the
           focus ring. `duration-200` is the container's ANSWER_COLLAPSE_MS
           (it drops the row when that has passed). Both motion-reduce classes:
           `transition-none` alone leaves the duration set. A leaving row is
           inert: it is on its way out, not a target. -->
      <li
        v-for="it in items"
        :key="it.key"
        class="grid transition-[grid-template-rows,opacity] duration-200 ease-out motion-reduce:transition-none motion-reduce:duration-0"
        :class="leaving(it) ? 'grid-rows-[0fr] opacity-0' : 'grid-rows-[1fr]'"
        :inert="leaving(it) ? '' : undefined"
        :aria-hidden="leaving(it) ? 'true' : undefined"
        :data-crossing="crossing[it.key] || undefined"
      >
        <div class="min-h-0 min-w-0" :class="leaving(it) ? 'overflow-hidden' : ''">
        <div class="pb-1">
        <button
          type="button"
          class="w-full text-left rounded-lg px-3 py-2.5 flex items-start gap-3 transition focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40"
          :class="it.key === selectedKey
            ? 'bg-gray-100 dark:bg-gray-750'
            : 'hover:bg-gray-50 dark:hover:bg-gray-800'"
          :aria-current="it.key === selectedKey ? 'true' : undefined"
          :data-inbox-row="it.key"
          :data-testid="`inbox-row-${it.key}`"
          @click="$emit('open', it)"
        >
          <!-- Identity by SHAPE (principle 24): each ask kind its own outline
               (shield-check / question-mark-circle / bell), a speech bubble for
               a chat — in gray, so an ended ask is not orange and the kind is
               never carried by hue (§3g A10). The kind is spoken. -->
          <template v-if="it.type === 'ask'">
            <svg
              class="w-4 h-4 mt-0.5 shrink-0 text-gray-500 dark:text-gray-400"
              fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden="true"
            ><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" :d="askKindIcon(it.ask && it.ask.kind).path" /></svg>
            <span class="sr-only">{{ kindLabel(it) }}</span>
          </template>
          <!-- trinity-enterprise#631: a person tagged you — the at-sign, by
               shape (principle 24), and spoken. -->
          <template v-else-if="it.type === 'mention'">
            <svg
              class="w-4 h-4 mt-0.5 shrink-0"
              :class="meta(it)"
              fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden="true"
            ><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M16 12a4 4 0 10-8 0 4 4 0 008 0zm0 0v1.5a2.5 2.5 0 005 0V12a9 9 0 10-9 9m4.5-1.206a8.959 8.959 0 01-4.5 1.207" /></svg>
            <span class="sr-only">Mention</span>
          </template>
          <svg
            v-else
            class="w-4 h-4 mt-0.5 shrink-0"
            :class="meta(it)"
            fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden="true"
          ><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 10h.01M12 10h.01M16 10h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z" /></svg>

          <span class="min-w-0 flex-1">
            <span class="flex items-center gap-2 min-w-0">
              <!-- Round 3: the agent keeps its width (to 60%) and the chat title
                   is what truncates — both shrank, and a long title left the
                   agent at 1–7 characters. -->
              <span class="shrink-0 max-w-[60%] text-sm font-medium truncate text-gray-900 dark:text-gray-100" :data-testid="`inbox-row-agent-${it.key}`">{{ it.type === 'mention' ? (it.mention && it.mention.tagged_by) || 'Someone' : it.type === 'room' ? roomAgentsLabel(it, labels) : labelFor(it.agent_name) }}</span>
              <span v-if="isChatItem(it)" class="min-w-0 text-[12.5px] truncate" :class="meta(it)">· {{ threadTitle(it) }}</span>
              <span
                class="ml-auto shrink-0 text-[12.5px] tabular-nums"
                :class="meta(it)"
                :title="absolute(it.at)"
              >{{ relative(it.at) }}</span>
            </span>

            <span v-if="it.type === 'ask'" class="mt-0.5 block text-sm truncate" :class="secondary(it)">{{ it.title }}</span>
            <!-- trinity-enterprise#901: the agent's reason for withdrawing it —
                 its own clamped line (full text on hover), never in the badge. -->
            <span
              v-if="it.type === 'ask' && withdrawReason(it)"
              class="mt-0.5 block text-[12.5px] truncate"
              :class="meta(it)"
              :title="withdrawReason(it)"
              :data-testid="`inbox-row-ending-reason-${it.key}`"
            >{{ withdrawReason(it) }}</span>
            <span v-else-if="it.type === 'mention'" class="mt-0.5 block text-sm truncate" :class="secondary(it)">Mentioned you {{ mentionWhere(it.mention) }}</span>
            <span v-else-if="it.latest && it.latest.excerpt" class="mt-0.5 block text-sm truncate" :class="secondary(it)">{{ it.latest.excerpt }}</span>

            <!-- #4229: the badge line always holds a badge, so a row is one
                 height in every state and answering an ask swaps a badge in
                 place instead of adding one (the skeleton reserves this line
                 too, PortalInboxSkeleton.vue). -->
            <span class="mt-1 flex items-center gap-1.5 flex-wrap" :data-testid="`inbox-row-badges-${it.key}`">
              <BaseBadge v-if="isChatItem(it) && it.n > 0" variant="primary" class="tabular-nums" :data-testid="`inbox-row-new-${it.key}`">{{ newLabel(it.n) }}</BaseBadge>
              <!-- trinity-enterprise#631: a tag is New until opened, then Read
                   (kept in place, drawn read, until the selection moves). -->
              <BaseBadge v-if="it.type === 'mention' && it.status === 'unread'" variant="primary" :data-testid="`inbox-row-new-${it.key}`">New</BaseBadge>
              <BaseBadge
                v-else-if="it.type === 'mention'"
                variant="neutral"
                :class="it.key === selectedKey ? 'ring-1 ring-inset ring-gray-300 dark:ring-gray-600' : ''"
                :data-testid="`inbox-row-read-${it.key}`"
              >Read</BaseBadge>
              <!-- On a selected row the neutral fill is the row's own (gray-750
                   in dark), so it gets an edge (round 3). -->
              <BaseBadge
                v-if="isChatItem(it) && it.readInPlace"
                variant="neutral"
                :class="it.key === selectedKey ? 'ring-1 ring-inset ring-gray-300 dark:ring-gray-600' : ''"
                :data-testid="`inbox-row-read-${it.key}`"
              >Read</BaseBadge>
              <!-- `failed` carries an icon AND a word — never hue alone. -->
              <BaseBadge v-if="outcomeOf(it) === 'failed'" variant="danger" :data-testid="`inbox-row-failed-${it.key}`">
                <svg class="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.5" d="M6 18L18 6M6 6l12 12" /></svg>
                Didn't finish
              </BaseBadge>
              <BaseBadge v-else-if="outcomeOf(it) === 'done'" variant="success">
                <svg class="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.5" d="M5 13l4 4L19 7" /></svg>
                Finished
              </BaseBadge>
              <BaseBadge v-if="it.latest && it.latest.kind === 'deliverable'" variant="purple">Deliverable</BaseBadge>
              <!-- §3g A10: what DIFFERS between pending asks — a high or critical
                   priority, and an expiry within the day — at most two badges;
                   a replacement adds the third that names what it replaces
                   (#3247), because that is what differs about it.
                   "Waiting on you" was true of every row, so it said nothing.
                   #4229: a row with none of those still carries ONE badge —
                   Unanswered, the state the ended badge replaces — so the
                   line is never empty and the row never grows on answer. -->
              <template v-if="it.type === 'ask' && it.status === 'pending'">
                <BaseBadge
                  v-if="priorityBadge(it.ask && it.ask.priority)"
                  :variant="priorityBadge(it.ask.priority).variant"
                  data-testid="inbox-row-badge-priority"
                >{{ priorityBadge(it.ask.priority).label }}</BaseBadge>
                <BaseBadge
                  v-if="expiry(it)"
                  :variant="expiry(it).variant"
                  class="tabular-nums"
                  :title="absolute(it.ask.expires_at)"
                  data-testid="inbox-row-badge-expiry"
                >{{ expiry(it).label }}</BaseBadge>
                <!-- #3247: the replacement names the ask it replaced — unless
                     it is an alert raised again, whose own line below says
                     what differs about it (trinity-enterprise#1367). -->
                <BaseBadge
                  v-if="replacesBadge(it)"
                  variant="neutral"
                  :data-testid="`inbox-row-replaces-${it.key}`"
                >{{ replacesBadge(it) }}</BaseBadge>
                <BaseBadge
                  v-if="pendingSaysNothing(it)"
                  variant="neutral"
                  :class="it.key === selectedKey ? 'ring-1 ring-inset ring-gray-300 dark:ring-gray-600' : ''"
                  :data-testid="`inbox-row-pending-${it.key}`"
                >Unanswered</BaseBadge>
              </template>
              <BaseBadge
                v-else-if="it.type === 'ask'"
                :variant="it.status === 'expired' ? 'warning' : 'neutral'"
                :data-testid="`inbox-row-ended-${it.key}`"
              >{{ askStatusLabel(it) }}</BaseBadge>
            </span>
            <!-- trinity-enterprise#1367: an alert raised again says how often
                 and since when on its OWN line — never a badge in the wrapping
                 row above, where a priority and an expiry badge beside it
                 pushed it to a second line and the row grew. A re-raised row
                 is one height whatever badges it carries; a row with no raise
                 has no such line. -->
            <span
              v-if="raised(it)"
              class="mt-1 block text-[12.5px] truncate tabular-nums"
              :class="meta(it)"
              :title="`First raised ${absolute(it.ask.first_raised_at)}`"
              :data-testid="`inbox-row-raised-${it.key}`"
            >{{ raised(it) }}</span>
          </span>
        </button>
        </div>
        </div>
      </li>
    </ul>
    <div
      v-if="notes.length || total > items.length"
      class="shrink-0 px-4 pt-2 pb-3 border-t border-gray-200 dark:border-gray-750 space-y-0.5 text-[12.5px] text-gray-600 dark:text-gray-300"
      data-testid="inbox-list-footer"
    >
      <p v-if="total > items.length" class="flex items-center gap-3" data-testid="inbox-list-page">
        <span class="tabular-nums">Showing {{ items.length }} of {{ total }}</span>
        <BaseButton variant="secondary" size="sm" data-testid="inbox-show-more" @click="$emit('show-more')">Show more</BaseButton>
      </p>
      <p v-for="n in notes" :key="n">{{ n }}</p>
    </div>
  </div>
</template>

<script setup>
import { onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from '@/i18n'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import { relativeTime } from './portalUtils'
import { newLabel, isChatItem, roomAgentsLabel } from './portalInbox'
import { mentionWhere } from './portalMentions'
import { priorityBadge, expiresSoonLabel, needsExpiryTick, nextExpiryEntry, askKindIcon } from './portalAskUrgency'
import { queueEnding, queueTypeLabel, workspaceEndingText, workspaceRaisedText, workspaceReplacesText } from '@/utils/operatorQueue'
// trinity#3524: an answered approval's verdict on its row.
import { workspaceOwnAnswer } from '@/utils/operatorQueue'
import { formatLocalDateTime } from '@/utils/timestamps'

const props = defineProps({
  items: { type: Array, default: () => [] },
  // The line above the rows — the container's, because it counts LIVE rows
  // (a ghost is not a member of the tab) and knows the tab's full total.
  head: { type: String, default: '' },
  // The head with its capped count in full (`listHeadExact`), or null.
  headExact: { type: String, default: null },
  // Lines under the rows that say what the tab does NOT hold, in tertiary ink
  // (§3g D-4b) — the ended-ask window, the asks cap, rooms.
  notes: { type: Array, default: () => [] },
  // §3g SM / C4: the rows in the tab (the window is `items`); the paging line
  // shows only while some are not rendered.
  total: { type: Number, default: 0 },
  selectedKey: { type: String, default: null },
  // agent name → the human-facing label (the roster's display_label).
  labels: { type: Object, default: () => ({}) },
  label: { type: String, default: 'Inbox items' },
  // Answer, then next: the rows the reader's own answer is crossing off —
  // key → 'done' (the beat: drawn ended, still in place) | 'leaving' (collapsing).
  crossing: { type: Object, default: () => ({}) },
})
defineEmits(['open', 'show-more'])

const labelFor = (name) => props.labels[name] || name || ''
const leaving = (it) => props.crossing[it.key] === 'leaving'
const relative = (iso) => relativeTime(iso)

// Principle 22: relative for recency, absolute + timezone on hover.
let zone = ''
try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone || '' } catch { zone = '' }
const absolute = (iso) => (iso ? `${formatLocalDateTime(iso)}${zone ? ` (${zone})` : ''}` : undefined)

const { t } = useI18n()
const threadTitle = (it) => (it.is_main ? t('workspace.chat.main') : (it.title || t('workspace.sidebar.chat'))) + (it.archived ? t('workspace.chat.archivedSuffix') : '')
const outcomeOf = (it) => (it.type === 'thread' ? it.latest?.outcome || null : null)

// Ink by ground (#2201): tertiary ink is for surface, not chrome — a selected
// row sits on a chrome fill, so its meta steps up one tier. Mutually exclusive
// arms, never two utilities of one property in one string (#2662).
const meta = (it) => (it.key === props.selectedKey
  ? 'text-gray-600 dark:text-gray-300'
  : 'text-gray-500 dark:text-gray-400')
const secondary = (it) => (it.key === props.selectedKey
  ? 'text-gray-700 dark:text-gray-200'
  : 'text-gray-600 dark:text-gray-300')

// §3g A10: the expiry badge counts down on a 30 s clock that runs ONLY while a
// pending row has an expiry within the day.
// Round 3: `now` is refreshed whenever the rows change (a fresh ask was labelled
// against the mount time), and one timer wakes the list when the next ask
// ENTERS the day — with nothing inside it the clock was off and never moved.
const now = ref(Date.now())
let tick = null
let entry = null
const stopTick = () => { if (tick) { clearInterval(tick); tick = null } }
const stopEntry = () => { if (entry) { clearTimeout(entry); entry = null } }
const pendingAsks = () => props.items.filter((it) => it.type === 'ask').map((it) => it.ask || {})
watch(() => props.items, () => { now.value = Date.now() })
watch(() => needsExpiryTick(pendingAsks(), now.value), (on) => {
  if (on && !tick) tick = setInterval(() => { now.value = Date.now() }, 30_000)
  else if (!on) stopTick()
}, { immediate: true })
watch([() => props.items, now], () => {
  stopEntry()
  const wait = nextExpiryEntry(pendingAsks(), now.value)
  if (wait !== null) entry = setTimeout(() => { entry = null; now.value = Date.now() }, wait + 1000)
}, { immediate: true })
onBeforeUnmount(() => { stopTick(); stopEntry() })
const expiry = (it) => expiresSoonLabel(it.ask && it.ask.expires_at, now.value)
// #4229: a pending ask with no priority / expiry / replaces badge would leave
// the badge line empty, and the ended badge then grows the row on answer. Such
// a row carries Unanswered instead — one badge in every state.
const raised = (it) => (it.type === 'ask' ? workspaceRaisedText(it.ask, now.value) : '')
// The "Replaces …" badge; an alert raised again carries its raised line instead.
const replacesBadge = (it) => (raised(it) ? '' : workspaceReplacesText(it.ask))
const pendingSaysNothing = (it) => it.type === 'ask' && it.status === 'pending'
  && !priorityBadge(it.ask && it.ask.priority) && !expiry(it) && !replacesBadge(it)
const kindLabel = (it) => queueTypeLabel(it.ask && it.ask.kind) || 'Ask'

// trinity-enterprise#901: an ended ask the agent withdrew, and why.
function withdrawReason(it) {
  if (it.status === 'pending') return ''
  const ending = queueEnding(it.ask)
  return ending?.kind === 'withdrawn' ? ending.reason || '' : ''
}

function askStatusLabel(it) {
  const s = it.status
  if (s === 'answered') {
    if (it.ask?.ended_by === 'you') {
      // trinity#3524: an approval's row says which way it went.
      const own = workspaceOwnAnswer(it.ask)
      return own?.past ? `${own.past[0].toUpperCase()}${own.past.slice(1)} · you` : 'Answered · you'
    }
    // trinity-enterprise#816: a shared ask another person answered first.
    if (it.ask?.ended_by === 'someone_else') return `Answered · ${it.ask.answered_by || 'someone else'}`
    return 'Answered'
  }
  if (s === 'expired') return 'Expired'
  // #3247: the agent replaced it (trinity-enterprise#901: or withdrew it) —
  // never read as the operator's cancel.
  if (s === 'cancelled' && it.ask?.ended_by === 'agent') return workspaceEndingText(it.ask)
  if (s === 'cancelled') return 'Cancelled'
  // trinity-enterprise#748: the addressee's own "no answer".
  if (s === 'dismissed') return it.ask?.ended_by === 'you' ? 'Dismissed · you' : 'Dismissed'
  if (s === 'unavailable') return 'No longer available'
  return s || ''
}
</script>
