<template>
  <!-- ent#524: a room takes a file drop like a 1:1 does, and the file goes to
       EVERY participating agent's inbox (operator decision 13, 2026-09-06) —
       a room is one conversation, so its files should match its transcript.
       One gesture, N inbox writes, and the chip names the recipients so the
       fan-out is visible rather than assumed. -->
  <div
    class="relative flex flex-col h-full min-h-0"
    @dragenter="dropHandlers.onDragEnter"
    @dragover="dropHandlers.onDragOver"
    @dragleave="dropHandlers.onDragLeave"
    @drop="dropHandlers.onDrop"
  >
    <div
      v-if="fileDragging && !isClosed"
      class="absolute inset-2 z-20 pointer-events-none rounded-2xl border-2 border-dashed border-action-primary-400 bg-action-primary-50/80 dark:bg-action-primary-900/30 flex items-center justify-center"
      data-testid="portal-room-drop-overlay"
      aria-hidden="true"
    >
      <p class="text-sm font-medium text-action-primary-700 dark:text-action-primary-200">
        Drop files to send to {{ recipientLabel }}
      </p>
    </div>

    <!-- Header: who is in the room (ent#361 AC#2) -->
    <header class="shrink-0 flex items-center gap-2 px-3 sm:px-4 h-14 border-b border-gray-200 dark:border-gray-800 bg-white dark:bg-gray-900">
      <button class="sm:hidden -ml-1 p-2 text-gray-500 hover:text-gray-800 dark:hover:text-gray-200" aria-label="Menu" @click="$emit('open-menu')">
        <svg class="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 6h16M4 12h16M4 18h16" /></svg>
      </button>

      <div class="min-w-0 flex-1">
        <!-- ent#473: the room's name, renameable in place by any human member. -->
        <PortalEditableTitle
          :value="room?.name || ''"
          placeholder="Room"
          :rename="rename ? saveName : null"
          label="Rename this room"
          text-class="font-semibold text-sm"
        />
        <div class="flex items-center gap-1 mt-0.5">
          <PortalAvatar
            v-for="a in agentParticipants"
            :key="a"
            :name="labelFor(a)"
            :size="18"
            :title="a"
          />
          <span class="text-xs text-gray-500 dark:text-gray-400 truncate">
            {{ agentParticipants.join(', ') || 'no agents yet' }}
          </span>
        </div>
      </div>

      <!-- ent#381 AC#3: budget observability follows the room into workspace
           chrome. It lived only on the Sessions page (ParticipantsRail), and a
           room that closes at a cap with no prior warning reads as the agents
           going quiet. Shown from ~80% so there is time to react, not as a
           permanent gauge nobody asked for. -->
      <div
        v-if="notice"
        class="ml-auto mr-2 truncate text-xs"
        :class="notice.level === 'critical'
          ? 'text-status-danger-600 dark:text-status-danger-400 font-medium'
          : 'text-status-warning-700 dark:text-status-warning-400'"
        :title="`${notice.headline}. ${notice.detail}`"
        data-testid="room-budget-headline"
      >
        {{ notice.headline }}
      </div>

      <div class="flex items-center gap-1 shrink-0" :class="{ 'ml-auto': !notice }">
        <!-- ent#661: the room's project — badge + Detach, or "Add to a project". -->
        <ProjectChatControls kind="room" :target-id="roomId" @open-project="(id) => emit('open-project', id)" />
        <!-- ent#359 AC #4: star from the header, same as a 1:1. -->
        <PortalStarButton
          :starred="starred"
          @toggle="$emit('toggle-star', { id: roomId, is_room: true, starred })"
        />
        <!-- trinity-enterprise#701: who is in the room, one fixed-size control
             whatever the count (principle 30); the list opens below. -->
        <button
          v-if="room"
          ref="peopleToggle"
          :class="HEADER_ACTION_CLASS"
          :aria-expanded="peopleOpen ? 'true' : 'false'"
          title="People in this room"
          data-testid="room-people-toggle"
          @click="peopleOpen = !peopleOpen; addOpen = false"
          :aria-label="`People in this room: ${peopleCount}`"
        >
          <!-- Phone width keeps the room's title readable: an icon + the count. -->
          <svg class="sm:hidden w-4 h-4 inline -mt-0.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M17 20h5v-2a3 3 0 00-5.36-1.86M17 20H7m10 0v-2c0-.66-.13-1.28-.36-1.86M7 20H2v-2a3 3 0 015.36-1.86M7 20v-2c0-.66.13-1.28.36-1.86m0 0a5 5 0 019.28 0M15 7a3 3 0 11-6 0 3 3 0 016 0z" /></svg>
          <span class="hidden sm:inline">People · </span>{{ peopleCount }}
        </button>
        <button
          v-if="!isClosed && !roomGone"
          :class="HEADER_ACTION_CLASS"
          title="Add another agent to this conversation"
          @click="addOpen = !addOpen; peopleOpen = false"
        >+ Add agent</button>
        <!-- ent#625: the theme switch, filled by the shell (see PortalConversation). -->
        <slot name="header-end" />
      </div>
    </header>

    <PortalRoomPeople
      v-if="peopleOpen"
      :room-id="roomId"
      :room="room"
      @changed="load({ full: true })"
      @left="(id) => emit('left-room', id)"
      @close="closePeople"
    />

    <!-- Add-agent picker (AC#3) -->
    <div v-if="addOpen" class="shrink-0 border-b border-gray-200 dark:border-gray-800 bg-gray-50 dark:bg-gray-950 px-4 py-2">
      <p v-if="!addable.length" class="text-xs text-gray-500 dark:text-gray-400">
        Every agent shared with you is already here.
      </p>
      <div v-else class="flex flex-wrap gap-1.5">
        <button
          v-for="a in addable"
          :key="a.name"
          class="inline-flex items-center gap-1.5 rounded-full border border-gray-300 dark:border-gray-700 px-2.5 py-1 text-xs hover:bg-white dark:hover:bg-gray-900 transition disabled:opacity-50"
          :disabled="adding"
          @click="addAgent(a.name)"
        >
          <PortalAvatar :name="agentDisplayName(a)" :size="16" />
          {{ a.name }}
        </button>
      </div>
      <p v-if="addError" class="mt-1.5 text-xs text-status-danger-600 dark:text-status-danger-400">{{ addError }}</p>
    </div>

    <!-- Transcript. The wrapper is the jump-to-latest control's positioned box
         (#2624) — it floats over the transcript rather than taking layout, so
         appearing and disappearing never reflows what is being read. -->
    <div class="relative flex-1 min-h-0 flex flex-col">
    <div ref="scrollEl" data-analytics-block class="flex-1 min-h-0 overflow-y-auto px-3 sm:px-6 py-5" @scroll.passive="onTranscriptScroll">
      <div class="max-w-[var(--ws-message-max,64rem)] mx-auto space-y-6">
        <p v-if="loading" class="text-center text-sm text-gray-400">Loading…</p>
        <!-- trinity-enterprise#701: the room answered "not found" — the reader
             left it, was removed, or was never in it. Say so and offer the way
             out, rather than an empty room with a live composer. -->
        <div v-else-if="roomGone" class="py-16 text-center space-y-3" data-testid="room-gone">
          <p class="text-sm font-medium">You're no longer in this room.</p>
          <p class="text-xs">You may have left it, or been removed by the person who manages it.</p>
          <BaseButton variant="secondary" size="sm" @click="emit('left-room', roomId)">Back to chats</BaseButton>
        </div>

        <div v-for="m in messages" :key="m.seq">
          <!-- A system line is the room narrating itself: a join, a budget
               close, a wake that did not happen. It is not from a participant,
               so it renders as neither side of the conversation. -->
          <!-- trinity#4302: keyed on WHO (`sender_kind`), not on `kind` — a
               system row may be typed (`chain_paused`, `chain_continued`). -->
          <p v-if="m.sender_kind === 'system'" class="text-center text-xs text-gray-500 dark:text-gray-400 py-1">
            {{ m.content }}
          </p>

          <div v-else-if="isMine(m)" class="flex flex-col items-end gap-1">
            <div class="max-w-[85%] rounded-2xl rounded-br-md px-3.5 py-3 text-sm leading-relaxed whitespace-pre-wrap bg-action-primary-600 text-white" :class="BUBBLE_WRAP_CLASS">{{ m.content }}</div>
            <!-- trinity-enterprise#631: the tagger's own marks — each tag
                 landed in that person's Inbox (in-app only), and whether they
                 read it. Only on the sender's own messages. -->
            <PortalTagMarks :tags="tagsFor(m, room?.own_tags)" :data-testid="`portal-room-tags-${m.seq}`" />
          </div>

          <div v-else class="flex items-start gap-2.5">
            <PortalAvatar :name="m.sender_kind === 'agent' ? labelFor(m.sender_identity) : m.sender_identity" :size="28" class="mt-0.5" />
            <div class="max-w-[85%]">
              <div class="text-xs text-gray-500 dark:text-gray-400 mb-0.5">{{ m.sender_identity }}</div>
              <!-- #2515: the sender label stays out here (a room row is
                   attributed, a 1:1 is not); the bubble itself is the shared
                   component, so both transcripts render agent markdown the
                   same way by construction rather than by two copies kept in
                   step by a comment. -->
              <PortalAgentBubble :content="m.content" />
            </div>
          </div>
        </div>

        <!-- trinity#4302: the paused chain's Continue, once, after the
             transcript — from the payload's offer, not anchored under a row
             (a collaborator above the read floor has the offer without the
             row). Keyed by the pause so a later pause starts fresh. -->
        <PortalRoomContinue
          v-if="room?.paused_chain && !isClosed && !roomGone"
          :key="room.paused_chain.seq"
          :room-id="roomId"
          :offer="room.paused_chain"
          :reload="load"
        />

        <!-- Who is thinking. Derived from the SERVER (`room.working`), not just
             the local send, so a client that reloaded mid-turn still sees it —
             a reload used to make the dots vanish while two agents were still
             working, which reads as the room having given up. -->
        <!-- ent#525: the live card per working agent, from the Work feed the
             shell owns — status, elapsed, steps where the agent publishes
             them. Falls back to the server-derived line below until the feed
             has the rows, so a reload never shows a room that gave up. -->
        <div v-if="roomLiveItems.length" class="space-y-2" data-testid="portal-room-work">
          <div v-for="it in roomLiveItems" :key="it.id" class="flex items-start gap-2.5">
            <PortalAvatar :name="labelFor(it.agent_name)" :size="28" class="mt-0.5" />
            <!-- #2795: the card has always RENDERED a Stop button — it was
                 simply never handed the two props that turn it on, so a room
                 was the one surface where live work could not be interrupted.
                 `can_stop` is the server's verdict (it mirrors what the
                 terminate route will accept), never a local guess, and the
                 store action is the Work tab's own. -->
            <PortalWorkCard
              :item="it"
              show-agent
              :elapsed-seconds="elapsedOf(it)"
              :live-step="stepOf(it)"
              :can-stop="it.can_stop"
              :stopping="workStore.stoppingIds.includes(it.id)"
              show-open-in-work
              @stop="onStopWork"
              @open-work="emit('open-work')"
            />
          </div>
        </div>
        <div v-else-if="workingAgents.length" class="flex items-start gap-2.5">
          <PortalAvatar :name="labelFor(workingAgents[0])" :size="28" class="mt-0.5" />
          <div class="rounded-2xl rounded-bl-md bg-gray-100 dark:bg-gray-800 px-3.5 py-2.5 flex items-center gap-2">
            <span class="inline-flex gap-1">
              <span class="w-1.5 h-1.5 rounded-full bg-gray-400 animate-bounce" style="animation-delay:0ms"></span>
              <span class="w-1.5 h-1.5 rounded-full bg-gray-400 animate-bounce" style="animation-delay:150ms"></span>
              <span class="w-1.5 h-1.5 rounded-full bg-gray-400 animate-bounce" style="animation-delay:300ms"></span>
            </span>
            <span class="text-xs text-gray-500 dark:text-gray-400">
              {{ workingAgents.length === 1 ? `${workingAgents[0]} is thinking…`
                : `${workingAgents.join(', ')} are thinking…` }}
            </span>
          </div>
        </div>
        <div v-else-if="sending" class="flex items-start gap-2.5">
          <span class="inline-flex gap-1 mt-3">
            <span class="w-1.5 h-1.5 rounded-full bg-gray-400 animate-bounce" style="animation-delay:0ms"></span>
            <span class="w-1.5 h-1.5 rounded-full bg-gray-400 animate-bounce" style="animation-delay:150ms"></span>
            <span class="w-1.5 h-1.5 rounded-full bg-gray-400 animate-bounce" style="animation-delay:300ms"></span>
          </span>
        </div>
        <!-- A refused cancel is the one outcome the person must be told about:
             the turn is still running and still spending. A SUCCESSFUL stop
             needs no line here — the room posts its own "…turn was stopped."
             into the transcript.

             Placed AFTER the live-work chain closes, not between its arms:
             `v-else-if` binds to the immediately preceding element, so a
             conditional dropped inside the chain steals it and the fallbacks
             below render on the wrong condition. That is the #2794 defect, and
             the first draft of THIS change committed it. -->
        <InlineError
          v-if="stopError"
          :message="stopError"
          data-testid="portal-room-stop-error"
          @dismiss="stopError = ''"
        />
      </div>
    </div>
    <PortalJumpToLatest :show="showJumpToLatest" :count="unreadBelow" @jump="scrollToLatest" />
    </div>

    <!-- ent#474: the rail's mobile collapsed form — see PortalConversation. -->
    <slot name="rail-strip" />

    <!-- Composer -->
    <div class="shrink-0 border-t border-gray-200 dark:border-gray-800 bg-white dark:bg-gray-900 px-3 sm:px-6 py-3">
      <div class="max-w-[var(--ws-message-max,64rem)] mx-auto">
        <!-- A closed room is a dead end unless it SAYS so. Rooms end on their
             own (message budget, cost cap, TTL) — silence would read as the
             agents having stopped answering. -->
        <p v-if="isClosed" class="text-xs text-center text-gray-500 dark:text-gray-400 py-2">
          This conversation has ended{{ room?.stop_reason ? ` (${closedReason})` : '' }}. Start a new chat to keep going.
        </p>
        <!-- ent#524: one chip per file, with its own outcome, and the
             recipients named — a room's upload is a fan-out and the person
             should see who received it. -->
        <p v-if="batchNotice" class="mb-2 text-xs text-status-warning-700 dark:text-status-warning-300">{{ batchNotice }}</p>
        <!-- #2620 — the proactive half. The header line is ambient; this is
             where the person is about to SPEND one, so the last few messages
             say so in full, once, right above the box. Only at `critical`: a
             banner that is always there is a banner nobody reads. -->
        <div
          v-if="notice && notice.level === 'critical'"
          class="mb-2 rounded-lg border border-status-danger-200 bg-status-danger-50 px-3 py-2 text-xs text-status-danger-800 dark:border-status-danger-800 dark:bg-status-danger-900/30 dark:text-status-danger-200"
          data-testid="room-budget-banner"
          role="status"
        >
          <span class="font-medium">{{ notice.headline }}.</span>
          {{ notice.detail }}
        </div>

        <!-- ent#524: one chip per file, with its own outcome, and the
             recipients named. Sits ABOVE the composer and does not replace it
             (#2794) — the 1:1's shape, which this composer is otherwise a copy
             of (#2662). -->
        <div v-if="attachments.length && !isClosed" class="mb-2 flex flex-wrap gap-1.5">
          <PortalAttachmentChip
            v-for="(f, i) in attachments"
            :key="i"
            :entry="f"
            :locked="sending"
            :title="`${f.name} → ${recipientLabel}`"
            testid="portal-room-attachment-chip"
            @remove="removeAttachment(f)"
          >
            <template #sent><span class="opacity-70">· to {{ recipientLabel }}</span></template>
          </PortalAttachmentChip>
        </div>
        <!-- #2794: `v-if="!isClosed"`, NOT a `v-else`.
             The composer shipped as `<form v-else>` chained to the "this
             conversation has ended" line above (ent#358) — the right rule. It
             is no longer that rule: `v-else` binds to the immediately
             preceding ELEMENT, and three separate changes since have each
             inserted a conditional in between (the batch notice and the
             attachment chips in ent#524, the budget banner in #2620), so the
             chain now ends on `attachments.length`. That is two live defects
             in one expression: attaching a file to a room REPLACES the
             composer (and the room never clears its chips, so it does not come
             back), and a closed room renders a live composer under the line
             saying it has ended.
             The condition is therefore stated rather than inherited. A `v-else`
             is a promise about the neighbour above it, and this neighbourhood
             has broken that promise three times. -->
        <form v-if="!isClosed && !roomGone" @submit.prevent="send">
          <!-- #2662: the same composer shell as the 1:1 thread — field on top,
               controls in a row inside it. The two composers are the same
               markup in two files (the #2211 lesson recorded in
               `portalComposerAlignment.spec.js`), so this shape lands in BOTH
               or the room composer visibly diverges from the chat it sits
               beside. The room has no model picker — that is per-agent and a
               room has several — so its control row holds Send alone. -->
          <div
            class="rounded-2xl border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-800 px-2 py-2 transition has-[textarea:focus]:border-action-primary-600 dark:has-[textarea:focus]:border-action-primary-500 has-[textarea:focus]:ring-[3px] has-[textarea:focus]:ring-action-primary-500/40 dark:has-[textarea:focus]:ring-action-primary-400/40"
            @click="focusComposerFromShell"
          >
            <!-- ent#392: `@` typeahead over the room's WAKE-SET. Same anchored
                 wrapper as the 1:1 composer, same ref name, and the same
                 `block` on the textarea (#2259). It sheds `flex-1 min-w-0`
                 with its twin: it is the shell's first row, not a flex item. -->
            <div ref="composerWrap" class="relative">
              <PortalTypeahead
                v-if="typeaheadOpen"
                kind="@"
                :title="typeaheadTitle"
                :rows="typeaheadRows"
                :active-index="activeIndex"
                :overflow="typeaheadBound.overflow"
                :empty-message="typeaheadEmpty || ''"
                @pick="acceptActive"
                @hover="activeIndex = $event"
              />
              <textarea
                ref="textarea"
                v-model="input"
                rows="1"
                :placeholder="placeholder"
                class="block w-full resize-none border-0 bg-transparent text-sm px-2 py-2 leading-6 focus:outline-none focus:ring-0 max-h-40"
                @keydown="onComposerKeydown"
                @input="onComposerInput"
                @click="onComposerCaret"
                @select="onComposerCaret"
                @paste="dropHandlers.onPaste"
              ></textarea>
            </div>
            <div class="mt-1 flex items-center gap-1">
              <div class="ml-auto flex items-center gap-1 min-w-0">
                <button
                  type="submit"
                  class="shrink-0 h-11 w-11 flex items-center justify-center rounded-xl bg-action-primary-600 hover:bg-action-primary-700 text-white disabled:opacity-40 transition"
                  :disabled="!input.trim() || sending || messageLimit.over"
                  :title="messageLimit.over ? messageLimit.message : 'Send'"
                >
                  <svg class="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 12h14M12 5l7 7-7 7" /></svg>
                </button>
              </div>
            </div>
          </div>
        </form>
        <PortalMessageLimit :limit="messageLimit" />
        <p v-if="sendError" class="mt-1.5 text-xs text-status-danger-600 dark:text-status-danger-400">{{ sendError }}</p>
        <!-- #2794: what came with the message that created this room. The room
             is otherwise silent about attachments, so without this the person
             who escalated has no way to tell a carried file from a dropped one
             — which is half of what they reported.
             A plain `v-if` on its own, deliberately NOT chained to anything
             above: see the composer's comment. -->
        <div
          v-if="carryNotice && carryNotice.text"
          class="mt-1.5 flex items-start gap-2 text-xs"
          :class="carryNotice.problem
            ? 'text-status-warning-700 dark:text-status-warning-300'
            : 'text-status-info-700 dark:text-status-info-300'"
          :role="carryNotice.problem ? 'alert' : 'status'"
          data-testid="portal-room-carry-notice"
        >
          <svg class="w-3.5 h-3.5 mt-px shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15.172 7l-6.586 6.586a2 2 0 102.828 2.828l6.414-6.586a4 4 0 00-5.656-5.656l-6.415 6.585a6 6 0 108.486 8.486L20.5 13" /></svg>
          <span class="min-w-0">{{ carryNotice.text }}</span>
          <BaseButton
            size="sm"
            variant="ghost"
            class="ml-auto shrink-0"
            data-testid="portal-room-carry-notice-dismiss"
            @click="emit('dismiss-carry-notice')"
          >Dismiss</BaseButton>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { heldThrough } from '@/utils/readThrough'
/**
 * A multi-agent chat, backed by a room (ent#361).
 *
 * Sibling of PortalConversation, not a replacement: a one-agent chat stays a
 * portal thread because that path resumes, streams and reattaches
 * (ent#358/#286). This one exists because those things do not model SEVERAL
 * agents — a room does, with @mention-waking, per-participant budgets, and a
 * seq-ordered shared transcript.
 *
 * Two things a thread never has to express, and this must:
 *   * the room can END on its own (message budget, cost cap, TTL), and a closed
 *     room that says nothing reads as the agents having gone quiet;
 *   * a reply arrives per WOKEN AGENT, so the transcript grows by more than one
 *     message per turn and the poll is how the client learns that.
 *
 * Polling rather than streaming is deliberate for now: ent#286 hands a client
 * ONE execution id, and a room turn wakes N agents. Merging N live streams is
 * its own design; until then the seq cursor is the honest mechanism.
 */
import ProjectChatControls from './projects/ProjectChatControls.vue'
import { ref, computed, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { useClientPortalStore } from '@/stores/clientPortal'
import { budgetNotice } from '@/utils/roomBudgets'
import InlineError from '@/components/InlineError.vue'
import PortalAgentBubble from './PortalAgentBubble.vue'
import { BUBBLE_WRAP_CLASS } from './portalBubble'
import PortalWorkCard from './PortalWorkCard.vue'
import { usePortalWorkStore } from '@/stores/portalWork'
import { liveElapsedSeconds, liveItemsForRoom, soleStoppableItem } from './portalWork'
import { resolveActivityText } from '@/utils/workActivity'
import PortalAvatar from './PortalAvatar.vue'
import PortalRoomPeople from './PortalRoomPeople.vue'
import PortalRoomContinue from './PortalRoomContinue.vue'
import PortalStarButton from './PortalStarButton.vue'
import PortalEditableTitle from './PortalEditableTitle.vue'
import PortalTypeahead from './PortalTypeahead.vue'
import PortalMessageLimit from './PortalMessageLimit.vue'
import { ROOM_MESSAGE_MAX_CHARS, messageLimitState, messageRefusalReason } from './portalMessageLimit'
import PortalTagMarks from './PortalTagMarks.vue'
import { usePeoplePicker } from '@/composables/usePeoplePicker'
import { noOneCalled, peopleRows, personToken, tagsFor, typeaheadHeading } from './portalMentions'
import BaseButton from '@/components/base/BaseButton.vue'
import PortalJumpToLatest from './PortalJumpToLatest.vue'
import { workSignalFromRoom } from './portalRail'
import { agentLabels, roomTranscriptComplete, agentLabelOf } from './portalInbox'
import { usePortalFileDrop } from '@/composables/usePortalFileDrop'
import PortalAttachmentChip from './PortalAttachmentChip.vue'
import { useComposerDraft } from '@/composables/useComposerDraft'
import { usePortalDraftsStore } from '@/stores/portalDrafts'
import { draftKeyFor, shouldAutoFocusComposer } from './portalDrafts'
import { shouldCancelOnEscape, cancelOutcome } from '@/utils/turnCancel'
import { useStickToBottom } from '@/composables/useStickToBottom'
import {
  applyTypeaheadInsert,
  boundCandidates,
  resolveComposerGrowth,
  buildMentionToken,
  clampActiveIndex,
  detectTypeaheadTrigger,
  dismissAfterInsert,
  filterAgentCandidates,
  isSuppressed,
  nextActiveIndex,
  nextDismissState,
  resolveComposerKey,
  roomMentionSource,
  typeaheadEmptyMessage,
} from './portalUtils'
import { agentDisplayName } from '@/utils/agentName'

const props = defineProps({
  // ent#473: async (roomId, title) => void — the shell owns the request and
  // the sidebar list; null when renaming is unavailable.
  rename: { type: Function, default: null },
  roomId: { type: String, required: true },
  roster: { type: Array, default: () => [] },
  // ent#359: star state is per-viewer and owned by the shell, not by the room —
  // a room is shared, a star is not.
  starred: { type: Boolean, default: false },
  // ent#475: text to seed the composer with — the rail's "Ask for a canvas"
  // pre-fills, never sends. Same contract as `PortalConversation`'s.
  prefill: { type: String, default: '' },
  // #2794: `{ roomId, text, problem }` — what the shell carried into this room
  // when a 1:1 escalated into it, or null. Owned by the shell because the
  // carry happens while this component is still mounting, and scoped to a
  // room id there so it cannot follow the reader into another conversation.
  carryNotice: { type: Object, default: null },
})
const emit = defineEmits(['open-menu', 'rooms-changed', 'toggle-star', 'participants-changed', 'work-state', 'open-work', 'dismiss-carry-notice', 'open-project', 'left-room', 'read'])

const store = useClientPortalStore()
// #5069: an agent's avatar tile takes its display label, like the sidebar
// and the header (#4518), so one agent draws one tile everywhere.
const labels = computed(() => agentLabels(props.roster))
const labelFor = (name) => agentLabelOf(labels.value, name)

const room = ref(null)
// ent#473: the header's rename. The shell renames and re-reads the list; the
// room keeps its own header in step without a refetch, then tells the shell.
async function saveName(title) {
  await props.rename(props.roomId, title)
  if (room.value) room.value = { ...room.value, name: title }
  emit('rooms-changed')
}
const messages = ref([])
const loading = ref(true)
const sending = ref(false)
const sendError = ref(null)
const input = ref('')
// #3706: the server's limit, stated before sending (the 1:1's #3460 rule).
const messageLimit = computed(() => messageLimitState(input.value.trim(), ROOM_MESSAGE_MAX_CHARS))
// trinity-enterprise#657: the room's unsent text outlives this instance. The
// room is keyed on its id (the shell remounts per room), so the key never
// changes in-instance; `send()` giving the text back on failure makes it a
// draft again through the same write-through. Growing and focusing the field
// waits for `load()` — the composer sits behind `v-if="!isClosed"`.
const drafts = usePortalDraftsStore()
const draftKey = computed(() => draftKeyFor({ roomId: props.roomId }))
const { restored: draftRestored } = useComposerDraft({ key: draftKey, input })
const scrollEl = ref(null)
// #2624: an arriving message must not move a transcript the reader is holding.
// The 3s poll below is the worst offender on this surface — several agents can
// be replying at once, so reading anything but the tail used to be impossible.
// The rule lives in the composable, shared with `PortalConversation`.
const {
  unread: unreadBelow,
  showJumpToLatest,
  onScroll: onTranscriptScroll,
  onArrive: onMessagesArrived,
  pinToBottom,
  scrollToLatest,
  reset: resetFollowing,
} = useStickToBottom(scrollEl)
// The header's text actions (People, + Add agent) share one recipe.
const HEADER_ACTION_CLASS = 'px-2 py-1.5 rounded-lg text-xs font-medium text-action-primary-600 hover:bg-gray-100 dark:hover:bg-gray-800 transition'
const addOpen = ref(false)
// trinity-enterprise#701: the people panel, and how many people are present.
const peopleOpen = ref(false)
const peopleToggle = ref(null)
// Close from the panel's own ✕ or Esc; focus goes back to the control that
// opened it, so a keyboard user is not left on a removed element.
function closePeople() {
  peopleOpen.value = false
  nextTick(() => peopleToggle.value?.focus())
}
// trinity-enterprise#701: the room is gone for this reader (a 404 on load).
const roomGone = ref(false)
const peopleCount = computed(() => (room.value?.people || []).filter((p) => !p.left_at).length || 1)
const adding = ref(false)
const addError = ref(null)

// ent#392 — composer typeahead state (`@` only; see the block below for why
// there is no `/` here).
const textarea = ref(null)

// ent#475 — a prefill lands in the composer and focuses it; the person
// decides whether to send. Mirrors `PortalConversation`'s watcher.
watch(() => props.prefill, (v) => {
  if (v) { input.value = v; nextTick(() => { autoGrow(); textarea.value?.focus() }) }
})
const composerWrap = ref(null)
const typeaheadTrigger = ref(null)
const activeIndex = ref(-1)
const dismissed = ref(null)

let pollTimer = null
const POLL_MS = 3000

const agentParticipants = computed(() =>
  (room.value?.participants || []).filter((p) => p.kind === 'agent' && !p.left_at).map((p) => p.identity)
)
const isClosed = computed(() => room.value?.status === 'closed')

// ent#524 — the same drop/batch implementation the 1:1 conversation uses. The
// only difference is the destination: ONE upload call per participating agent,
// so the file lands in each of their inboxes (operator decision 13). A single
// failing participant is reported like any other per-file failure rather than
// failing the whole drop.
const recipientLabel = computed(() => {
  const names = agentParticipants.value
  if (!names.length) return 'this room'
  if (names.length === 1) return names[0]
  if (names.length === 2) return `${names[0]} and ${names[1]}`
  return `${names.length} agents`
})

const {
  dragging: fileDragging,
  entries: attachments,
  batchNotice,
  clear: clearAttachments,
  remove: removeAttachment,
  handlers: dropHandlers,
} = usePortalFileDrop(
  // #3738: returns where each copy landed and under what stored name, so a
  // removed chip can be deleted from every participant's inbox. A participant
  // refusing after others took the file attaches the same receipt to the error.
  async (file) => {
    const names = agentParticipants.value
    if (!names.length) throw new Error('This room has no agents to send to.')
    const stored = []
    try {
      for (const name of names) await store.uploadDocument(name, file).then((res) => stored.push({ agent: name, filename: res?.filename || file.name }))
    } catch (err) {
      if (stored.length && err && typeof err === 'object') err.receipt = { stored }
      throw err
    }
    return { filename: stored[0]?.filename, stored }
  },
  {
    disabled: () => isClosed.value,
    // Every copy is attempted; the first refusal is rethrown so it is logged.
    discard: async (e) => {
      const results = await Promise.allSettled(
        (e.receipt?.stored || []).map((s) => store.discardComposerUpload(s.agent, s.filename, e.file)),
      )
      const refused = results.find((r) => r.status === 'rejected')
      if (refused) throw refused.reason
    },
  },
)

// Server-reported, so it survives a reload. The local `sending` flag still
// covers the gap between posting and the first poll, when nobody has been
// marked working yet.
const workingAgents = computed(() => room.value?.working || [])

// ent#525 / #2792: the feed's live rows for THIS room — joined on the chat id
// the room turn stamps on its execution, never on the agent name alone. The
// feed is agent-scoped in a room (the rail's Work tab wants everything the
// participants are doing), so by name every schedule run, loop turn, 1:1
// thread or other room on a working participant rendered here as this room's
// work. The SERVER's `working` list stays in the join so a row the room's own
// poll has already retired never draws a card under the posted reply, and it
// stays the "thinking…" fallback below for the rows the feed has not read yet.
const workStore = usePortalWorkStore()
const roomLiveItems = computed(() => liveItemsForRoom(workStore.live, props.roomId, workingAgents.value))
const clockMs = ref(Date.now())
let clockTimer = null
watch(() => roomLiveItems.value.length > 0, (on) => {
  if (on && !clockTimer) clockTimer = setInterval(() => { clockMs.value = Date.now() }, 1000)
  if (!on && clockTimer) { clearInterval(clockTimer); clockTimer = null }
}, { immediate: true })
onBeforeUnmount(() => { if (clockTimer) clearInterval(clockTimer) })
function elapsedOf(it) { return liveElapsedSeconds(it, { fetchedAtMs: workStore.fetchedAt, nowMs: clockMs.value }) }
// trinity-enterprise#620: a room's cards carry the activity line too — the
// room has no stream of its own, so every card reads the heartbeat feed.
function stepOf(it) {
  return resolveActivityText({ live: true, activity: workStore.activityFor(it), nowMs: clockMs.value })
}

// #2795 — stopping a room turn.
//
// The store action is the Work tab's, unchanged: it re-checks `can_stop`, calls
// the same portal terminate route, treats a 404 as the lost race rather than a
// refusal, and refetches so CANCELLED comes back from the server instead of
// being written optimistically here. Two surfaces, one cancel path.
//
// Only a FAILURE is reported. A successful stop already says so where the
// reader is looking — `_wake_agent` posts "<agent>'s turn was stopped." into
// the transcript — so a banner would be the same news twice.
const stopError = ref('')

async function onStopWork(item) {
  stopError.value = ''
  const res = await workStore.stopItem(item)
  if (!res.success) stopError.value = cancelOutcome({ ok: false }).message
}

// Escape stops the turn ONLY when there is exactly one to stop (see
// `soleStoppableItem`). A room fans out to several agents, and a keystroke that
// picks one of them by position would destroy work somebody is still waiting
// for. In practice the fan-out is sequential, so a room normally has one live
// row and Escape behaves exactly as it does in a 1:1; when it does not, the
// tile's own Stop button is the unambiguous control.
const escapeStoppable = computed(() => soleStoppableItem(roomLiveItems.value, workStore.stoppingIds))

// ent#474 — the shell scopes the rail to the room's participants and derives
// its Work signal from the SERVER's `working` list (never a local flag), so
// both survive a reload and follow the room's own poll — live push degrades
// to poll, never to a stuck indicator.
watch(agentParticipants, (list) => emit('participants-changed', list), { immediate: true, deep: true })
watch(workingAgents, (list) => emit('work-state', workSignalFromRoom(list)), { immediate: true, deep: true })

// #2620 — the notice now names the CONSEQUENCE, not just the ratio. The rule
// is pure and lives in `utils/roomBudgets.js`, where a node-env test can reach
// it; this component only decides where it appears.
const notice = computed(() => budgetNotice(room.value))

const closedReason = computed(() => ({
  max_messages: 'message limit reached',
  max_cost: 'cost limit reached',
  expired: 'timed out',
  user_closed: 'closed',
}[room.value?.stop_reason] || room.value?.stop_reason))

// AC#6: the placeholder names who is actually here, so it is obvious that a
// message goes to several agents and which @name will reach whom.
const placeholder = computed(() => {
  const names = agentParticipants.value
  if (!names.length) return 'Message…'
  if (names.length === 1) return `Message ${names[0]}…`
  return `Message ${names.join(', ')} — @name to wake one`
})

// Agents shared with the caller who are not already participants.
const addable = computed(() => {
  const here = new Set(agentParticipants.value)
  return (props.roster || []).filter((a) => !here.has(a.name))
})

// ---- ent#392: `@` typeahead over the room's wake-set ------------------------
//
// @mention-waking is first-class here and completely undiscoverable — a room has
// many counterparts, so it needs the affordance more than a 1:1 does. The
// candidate list is the AGENT PARTICIPANTS, never the roster, and that is not an
// assumption: posting `@<participant>` to a live instance answered
// {"mentions":["acme-scout"],"woke":["acme-scout"]} while `@<non-participant>`
// answered {"mentions":[],"woke":[]}. Participants demonstrably wake; a
// non-participant demonstrably wakes nobody on that turn — so offering the
// roster would put names in front of the user with no evidence that choosing
// one does anything, the same class of silent no-op as offering a slug the
// grammar cannot carry. See roomMentionSource() in portalUtils.js for what this
// deliberately does not claim about recruiting.
//
// There is deliberately NO `/` typeahead: a room has N participants and no
// active agent, so "whose playbooks?" has no answer without inventing a picker
// this issue does not specify. Stated as a scope limitation (AC#9).
//
// Recruiting a NEW agent stays with the explicit "+ Add agent" control, which is
// the honest place for it — that spends money on another agent, and the probe
// above saw a non-participant mention wake nobody. Whether it recruits by some
// other path is OPEN, not settled here (requirements §5.12 records an
// engine-side newcomer-join from ent#361).

const mentionSource = computed(() => roomMentionSource(agentParticipants.value, props.roster))

// trinity-enterprise#631: the same `@` also tags a PERSON — a colleague on
// this instance who can reach one of the room's agents (read from the server
// once there is a query; never a directory). People follow the agents in the
// list; picking one inserts `@Name` and remembers who, so the send carries the
// address beside the text (`tagsInText`). A tag is a pointer, never a wake.
const peoplePicker = usePeoplePicker({ fetch: (q) => store.fetchRoomPeople(props.roomId, q) })
watch(() => typeaheadTrigger.value?.query, (q) => {
  if (typeaheadTrigger.value) peoplePicker.lookup(q)
  else peoplePicker.clear()
})

const typeaheadResult = computed(() => {
  const t = typeaheadTrigger.value
  if (!t || t.kind !== '@') return null
  return filterAgentCandidates(mentionSource.value, t.query)
})

const typeaheadCandidates = computed(() => {
  const agents = (typeaheadResult.value?.items || []).map((a) => ({ kind: 'agent', name: a.name, agent: a }))
  const q = typeaheadTrigger.value?.query || ''
  const people = q && peoplePicker.answeredFor.value === q.trim() ? peopleRows(peoplePicker.people.value) : []
  return [...agents, ...people]
})

const typeaheadBound = computed(() => boundCandidates(typeaheadCandidates.value))

const typeaheadTitle = computed(() => typeaheadHeading({ people: !peoplePicker.unavailable.value }))

const typeaheadEmpty = computed(() => {
  const t = typeaheadTrigger.value
  const r = typeaheadResult.value
  if (!t || !r || typeaheadCandidates.value.length) return null
  if (t.query === '') return typeaheadEmptyMessage('@', r, { scope: 'room' })
  // trinity-enterprise#631: the named refusal — only once the server answered
  // "no one" for exactly this query (a person may tag; agents matched nothing).
  if (!peoplePicker.unavailable.value && peoplePicker.answeredFor.value === t.query.trim()) {
    return noOneCalled(t.query, agentParticipants.value)
  }
  return null
})

const typeaheadOpen = computed(() => {
  const t = typeaheadTrigger.value
  const r = typeaheadResult.value
  if (!t || !r || isClosed.value) return false
  if (isSuppressed(dismissed.value, t)) return false
  return typeaheadBound.value.visible.length > 0 || !!typeaheadEmpty.value
})

const typeaheadRows = computed(() => typeaheadBound.value.visible.map((c) => (
  c.kind === 'person'
    ? c
    : { key: `ag-${c.name}`, primary: agentDisplayName(c.agent), secondary: `@${c.name}` }
)))

watch(typeaheadBound, (b) => { activeIndex.value = clampActiveIndex(activeIndex.value, b.visible.length) })

function closeTypeahead() {
  typeaheadTrigger.value = null
  activeIndex.value = -1
}

function dismissTypeahead() {
  dismissed.value = nextDismissState(typeaheadTrigger.value)
  closeTypeahead()
}

// Every programmatic write to `input.value` — send() clearing it, and send()
// giving it back on failure — fires no input event, so the sentinel is cleared
// here or it outlives the message it was armed against.
function resetTypeahead() {
  closeTypeahead()
  dismissed.value = null
}

function refreshTypeahead(el) {
  if (!el) return
  const t = detectTypeaheadTrigger(el.value, el.selectionStart, el.selectionEnd)
  // A room has no `/` surface, so a `/` trigger is simply not a trigger here —
  // dropped at the edge rather than filtered downstream, so nothing below has to
  // remember that this composer is single-kind.
  typeaheadTrigger.value = t && t.kind === '@' ? t : null
  if (!typeaheadTrigger.value) activeIndex.value = -1
}

// #2211: the room composer had NO auto-grow at all — the issue assumed this file
// carried a copy of `PortalConversation`'s `autoGrow()`, and it does not. So the
// composer never grew past its single `rows="1"` line: a long message scrolled
// inside a one-line box, which is a worse version of the symptom reported next
// door. It gets the CORRECTED implementation rather than a copy of the buggy one.
//
// `scrollHeight` EXCLUDES the border under `box-sizing: border-box`, and this
// textarea has a 1px border per side — assigning it directly leaves the field 2px
// short of the line it must hold, which is what put a scrollbar in an EMPTY
// composer. The border box is measured, not hardcoded, so a future `border-2`
// cannot silently reintroduce it.
const COMPOSER_MAX_PX = 160   // matches the `max-h-40` class on the textarea

function autoGrow() {
  const el = textarea.value
  if (!el) return
  el.style.height = 'auto'
  const { height, overflowY } = resolveComposerGrowth(el, COMPOSER_MAX_PX)
  el.style.height = height + 'px'
  el.style.overflowY = overflowY
}

// Review finding: `autoGrow()` reads the DOM, but Vue patches `v-model` on the NEXT
// microtask — so every call that follows a programmatic `input.value = ...` (send,
// clear, restore-on-failure, dictation, typeahead pick) measured the OLD content.
// Before this PR that only meant "did not resize"; now that `overflow-y` is managed
// explicitly it also means a taller value can be left clipped AND unscrollable. So
// programmatic mutations use this deferred form, and the direct `@input` path keeps
// the synchronous one (the DOM is already current there).
function autoGrowAfterUpdate() {
  nextTick(autoGrow)
}


function onComposerInput(e) {
  // Review finding: this must run BEFORE the paste/drop early-return. Pasting a long
  // message otherwise left the box one line tall — and with `overflow-y` now managed,
  // a prior keystroke's `hidden` would leave the pasted text clipped AND unscrollable.
  autoGrow()
  if (e?.inputType === 'insertFromPaste' || e?.inputType === 'insertFromDrop') {
    closeTypeahead()
    return
  }
  refreshTypeahead(e?.target)
}

function onComposerCaret(e) { refreshTypeahead(e?.target) }
/**
 * #2662: the shell owns the chrome, so the visible box is bigger than the field
 * and a click on its padding used to land on <body>. Twin of the 1:1 composer's
 * handler, guard included — the typeahead picks on `mousedown` and the click
 * that follows would otherwise arrive here. No `voiceCallActive` arm: a room has
 * no call. The room's shell chrome is unconditional for the same reason.
 */
const SHELL_INTERACTIVE = 'button, select, textarea, input, a, [role="listbox"], [role="option"]'
function focusComposerFromShell(event) {
  if (event.target?.closest?.(SHELL_INTERACTIVE)) return
  textarea.value?.focus()
}

function onComposerKeydown(e) {
  // Asked BEFORE `resolveComposerKey`, and gated on the typeahead/add-agent
  // popups via `overlays`, so a press that belongs to something nearer the
  // keystroke never reaches the turn (ent#155's rule, unchanged).
  const target = escapeStoppable.value
  if (target && shouldCancelOnEscape(e, {
    inFlight: true,
    cancelling: workStore.stoppingIds.includes(target.id),
    overlays: [typeaheadOpen.value, addOpen.value],
  })) {
    e.preventDefault()
    onStopWork(target)
    return
  }

  const length = typeaheadBound.value.visible.length
  switch (resolveComposerKey({
    key: e.key,
    shiftKey: e.shiftKey,
    ctrlKey: e.ctrlKey,
    metaKey: e.metaKey,
    altKey: e.altKey,
    isComposing: e.isComposing,
    keyCode: e.keyCode,
    open: typeaheadOpen.value,
    hasActive: activeIndex.value >= 0,
    hasCandidates: length > 0,
  })) {
    case 'move-down': e.preventDefault(); activeIndex.value = nextActiveIndex(activeIndex.value, 1, length); break
    case 'move-up': e.preventDefault(); activeIndex.value = nextActiveIndex(activeIndex.value, -1, length); break
    case 'accept': e.preventDefault(); acceptActive(activeIndex.value >= 0 ? activeIndex.value : 0); break
    case 'dismiss': e.preventDefault(); dismissTypeahead(); break
    case 'close': closeTypeahead(); break
    case 'send': e.preventDefault(); send(); break
    default: break
  }
}

function acceptActive(index) {
  const t = typeaheadTrigger.value
  const row = typeaheadBound.value.visible[index]
  if (!t || !row) return
  // trinity-enterprise#631: a person's token is their name; who they are
  // travels beside the text (`peoplePicker.picked`), never parsed out of it.
  if (row.kind === 'person') peoplePicker.pick(row.person)
  const token = row.kind === 'person' ? personToken(row.person) : buildMentionToken(row.name)
  const { value, caret } = applyTypeaheadInsert(input.value, t, token)
  input.value = value
  closeTypeahead()
  // See PortalConversation: a mid-sentence pick leaves the caret inside the
  // token, and setSelectionRange() fires a `select` that would reopen the popup
  // over its own successful choice.
  const settled = dismissAfterInsert(value, caret)
  if (settled) dismissed.value = settled
  nextTick(() => {
    const el = textarea.value
    if (el) { el.focus(); el.setSelectionRange(caret, caret) }
    // Review finding: PortalConversation regrows here and this file did not, so a
    // mention insert that wrapped to a second line left the field one line tall.
    autoGrow()
  })
}

// Outside the composer and its popup closes without arming the Esc sentinel.
function onDocClick(e) {
  if (typeaheadTrigger.value && composerWrap.value && !composerWrap.value.contains(e.target)) closeTypeahead()
}

function isMine(m) {
  if (m.sender_kind === 'agent' || m.sender_kind === 'system') return false
  // trinity-enterprise#701: a room can hold more than one person, so "a human
  // sender" is no longer "the caller" — the server names who is reading.
  const you = room.value?.you
  if (you) return m.sender_kind === you.kind && m.sender_identity === you.identity
  return true
}

// Only ONE load at a time. The 3s poll can otherwise overlap a send() or
// addAgent() load: both read the same `since` cursor, both receive the same
// messages, and both concat them — duplicate bubbles and duplicate Vue keys on
// one seq, self-correcting only on a full reload.
let loading_ = false
// trinity-enterprise#959 fix round 1 (Codex code review #2): a read the room
// OWES — set by an open or an agent's message landing — and paid only once the
// transcript on screen is the whole room (`roomTranscriptComplete`). The full
// load is one oldest-first page, so a room longer than that is read when the
// poll has brought the rest, not on the first page; a failed load owes nothing.
let readOwed = false

async function load({ full = false } = {}) {
  if (loading_ && !full) return
  loading_ = true
  try {
    const since = full ? 0 : (messages.value.length ? messages.value[messages.value.length - 1].seq : 0)
    const data = await store.fetchRoom(props.roomId, since)
    room.value = data
    const incoming = data.messages || []
    if (full) messages.value = incoming
    else if (incoming.length) messages.value = messages.value.concat(incoming)
    // #2624: a FULL load is opening the room — an intent, so it pins. An
    // incremental load is the poll, i.e. somebody else's message arriving:
    // it follows only if the reader was already at the bottom, and otherwise
    // counts toward the jump-to-latest control.
    if (full) await pinToBottom()
    else if (incoming.length) await onMessagesArrived(incoming.length)
    // trinity-enterprise#959: the room on screen is read — on open (every door:
    // the sidebar, the Inbox, a link) and whenever an agent's message lands in
    // it, the rule a chat follows for a reply that arrives while you watch.
    // Without it the room would badge in the sidebar while the person reads it.
    // Only once ALL of it is on screen (fix round 1): see `readOwed`.
    if (full || incoming.some((m) => m && m.sender_kind === 'agent')) readOwed = true
    if (readOwed && roomTranscriptComplete(messages.value.length, data)) {
      readOwed = false
      emit('read', props.roomId, heldThrough(messages.value))
    }
  } catch (err) {
    if (full && err?.response?.status === 404) { roomGone.value = true; room.value = null }
    else if (full) sendError.value = 'Could not load this conversation.'
  } finally {
    loading_ = false
    loading.value = false
  }
}

async function send() {
  const text = input.value.trim()
  if (!text || sending.value) return
  // Enter reaches `send()` without the button, so the limit is checked here too.
  if (messageLimit.value.over) return
  sending.value = true
  sendError.value = null
  input.value = ''
  autoGrowAfterUpdate()   // deferred: Vue patches the textarea next tick
  resetTypeahead()
  // trinity-enterprise#631: the people still named in the text, as picked.
  const tags = peoplePicker.tagsFor(text)
  try {
    await store.postRoomMessage(props.roomId, text, { tags })
    peoplePicker.reset()
    // #2794: the chips describe what is going out with THIS message, so they
    // clear once it has gone — the 1:1's rule, which this composer never had.
    // Without it a room accumulated every chip it had ever drawn, describing
    // files that had been delivered several messages ago as though they were
    // still pending.
    clearAttachments()
    // The carry notice describes the message that CREATED this room. Once a
    // newer message exists it is describing history while sitting under the
    // composer, so a send retires it — same reason as the chips above. The
    // escalation's own first post is made by the shell, not here, so this
    // cannot retire the notice before it has been read.
    if (props.carryNotice) emit('dismiss-carry-notice')
    // The post returns once the mentioned agents have been woken; their replies
    // land as further messages, which the poll picks up.
    await load()
  } catch (err) {
    const detail = err?.response?.data?.detail
    sendError.value = messageRefusalReason(err) || detail?.message
      || (typeof detail === 'string' ? detail : null) || 'That message was not delivered.'
    input.value = text        // give it back rather than losing what they typed
    resetTypeahead()
  } finally {
    sending.value = false
    // Sending is an explicit intent to follow the bottom — it pins and re-arms
    // whatever the prior position, so a reader who was scrolled up is not
    // handed an unread badge for their own message.
    await pinToBottom()
  }
}

async function addAgent(name) {
  adding.value = true
  addError.value = null
  try {
    await store.addRoomParticipant(props.roomId, name)
    addOpen.value = false
    await load({ full: true })   // the join is recorded in the transcript
  } catch (err) {
    const detail = err?.response?.data?.detail
    addError.value = detail?.message || (typeof detail === 'string' ? detail : null)
      || `Could not add ${name}.`
  } finally {
    adding.value = false
  }
}

function startPolling() {
  stopPolling()
  pollTimer = setInterval(() => {
    // Nothing to wait for once the room is closed — except the rest of a long
    // closed room the open still owes its read on (trinity-enterprise#959).
    if ((!isClosed.value || readOwed) && !roomGone.value && !document.hidden) load()
  }, POLL_MS)
}
function stopPolling() {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = null
}

watch(() => props.roomId, async () => {
  messages.value = []
  readOwed = false
  loading.value = true
  resetTypeahead()
  // #2624: the outgoing room's element is about to be replaced, so re-arm
  // WITHOUT scrolling it; the incoming room's full load pins.
  resetFollowing()
  await load({ full: true })
  // Same reason as on mount: switching rooms can swap a closed room for an open
  // one, which mounts a fresh textarea that has never been measured.
  autoGrowAfterUpdate()
})

onMounted(async () => {
  document.addEventListener('click', onDocClick)
  window.addEventListener('resize', onViewportResize)
  await load({ full: true })
  // ent#475's prefill, applied at MOUNT as well as by the watcher above — the
  // sibling conversation has always done both (`PortalConversation.onMounted`).
  // The watcher is not `immediate`, so a prefill set while this component was
  // still mounting reaches nothing; trinity-enterprise#657 made that reachable
  // (a room post that fails after `openRoom` hands the text back this way), and
  // a text-losing path must not depend on which of two async settlings won.
  if (props.prefill) input.value = props.prefill
  // trinity-enterprise#657: a closed room has no composer, so a draft left in
  // it has no field to come back to — clear it rather than mark a row the
  // person cannot type into. Otherwise a restored draft gets the caret at its
  // end, on a fine pointer only (a phone would get the keyboard over the room).
  if (isClosed.value) drafts.clear(draftKey.value)
  else if (draftRestored && !props.prefill
      && shouldAutoFocusComposer(typeof window !== 'undefined' ? window.matchMedia?.bind(window) : null)) {
    nextTick(() => {
      const el = textarea.value
      if (!el || el.disabled) return
      el.focus()
      const end = el.value.length
      try { el.setSelectionRange(end, end) } catch { /* not a text control */ }
    })
  }
  // #2259: and only NOW — the composer sits behind `v-if="!isClosed"`, so before
  // the room resolves there is no textarea to measure and an eager call would
  // silently no-op on the null ref. Without this the field mounts with `overflow-y`
  // still at its stylesheet `auto`: the very state #2211 replaced with an explicit
  // `hidden` ("the scrollbar must be gone rather than merely unused"). It is
  // invisible at rest only because the untouched `rows="1"` box happens to fit its
  // one line — a coincidence, not the contract.
  autoGrowAfterUpdate()
  startPolling()
})
// Review finding: `overflow-y` is now pinned, so the height must be recomputed when
// the box REWRAPS — narrowing the window (or opening a drawer) makes a fitting draft
// taller, and a stale `hidden` would leave that text invisible and unscrollable
// where it previously scrolled. Cheap: one listener, only while mounted.
function onViewportResize() {
  autoGrow()
}

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocClick)
  window.removeEventListener('resize', onViewportResize)
  stopPolling()
})
</script>
