<!--
  Agent-initiated asks (ent#364).

  ONE component for all three renderings the issue asks for — the agent page and
  inline in chat render it directly, and the sidebar shows `store.askCount` from the
  same list. That is deliberate: the underlying item is one `operator_queue` row, so
  answering here clears it in every surface with no sync step. Three bespoke
  renderers reading three queries is exactly how that stops being true.

  Renders nothing when there is nothing to show, including on an OSS or unentitled
  build where the endpoint 404s — the store keeps `asksAvailable` false and the list
  empty.
-->
<template>
  <div v-if="visible" class="space-y-2" :data-testid="tid.root">
    <!-- ent#468: what happened to the answer you just gave. It lives HERE and
         not on the ask row, because answering removes that row — the row is the
         one place this cannot be. On an opt-in agent the answer sets work in
         motion and spends the owner's budget, so the person who caused it is
         told; with the opt-in off it says only that the answer was sent.
         Clears itself; `aria-live` because it appears without a navigation. -->
    <p
      v-for="c in confirmations"
      :key="c.id"
      class="rounded-xl border border-gray-200 dark:border-gray-700 px-3 py-2 text-sm text-gray-600 dark:text-gray-300"
      role="status"
      aria-live="polite"
      :data-testid="tid.confirmation"
    >{{ c.message }}</p>

    <div
      v-for="ask in items"
      :key="ask.id"
      class="rounded-xl border px-3 py-2.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40"
      :class="isEnded(ask)
        ? 'border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/40'
        : 'border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-900/20'"
      :ref="(el) => setCardRef(ask.id, el)"
      tabindex="-1"
      :data-testid="`${tid.prefix}-${ask.id}`"
      :data-status="ask.status"
    >
      <div class="flex items-start gap-2">
        <span class="mt-0.5 text-xs font-medium uppercase tracking-wide"
              :class="isEnded(ask) ? 'text-gray-400' : 'text-amber-700 dark:text-amber-300'">
          {{ kindLabel(ask.kind) }}
        </span>
        <span v-if="showAgent" class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{{ ask.agent_name }}</span>
        <!-- #2915: coarse sync state / aging from the projection, same rule as the desktop.
             trinity-enterprise#611: only while the ask is still waiting — once
             it ended, the agent's copy is not something the person can act on.
             ent#610 §3g B5: minus "Unconfirmed", platform bookkeeping a
             Workspace reader cannot act on (workspaceAskBadge). -->
        <BaseBadge
          v-if="!isEnded(ask) && workspaceAskBadge(ask)"
          :variant="workspaceAskBadge(ask).variant"
          dot
          :title="workspaceAskBadge(ask).title"
          :data-testid="tid.syncBadge"
        >{{ workspaceAskBadge(ask).label }}</BaseBadge>
        <!-- ent#610 A2 round 1: in the Inbox pane the deadline and a priority
             worth saying sit in the card's header, where the person decides —
             not in the context below the Send row. The row's own rule. -->
        <template v-if="showUrgency && !isEnded(ask)">
          <BaseBadge
            v-if="priorityBadge(ask.priority)"
            :variant="priorityBadge(ask.priority).variant"
            :data-testid="`${tid.prefix}-priority-${ask.id}`"
          >{{ priorityBadge(ask.priority).label }}</BaseBadge>
          <BaseBadge
            v-if="expiresSoonLabel(ask.expires_at, now)"
            :variant="expiresSoonLabel(ask.expires_at, now).variant"
            class="tabular-nums"
            :title="ask.expires_at ? formatLocalDateTime(ask.expires_at) : undefined"
            :data-testid="`${tid.prefix}-expiry-${ask.id}`"
          >{{ expiresSoonLabel(ask.expires_at, now).label }}</BaseBadge>
        </template>
      </div>

      <!-- trinity-enterprise#1134: an ask the agent addressed `to: project`
           says which seat brought it to this reader — never who else holds one. -->
      <p
        v-if="projectSeat(ask)"
        class="mt-0.5 text-xs"
        :data-testid="`${tid.prefix}-seat-${ask.id}`"
      >To you as this project's {{ projectSeat(ask) }}</p>
      <p class="mt-1 text-sm font-medium text-gray-900 dark:text-gray-100">
        <AskMarkdown :text="ask.title" inline :data-testid="`${tid.prefix}-title-${ask.id}`" />
      </p>
      <!-- An agent writes its ask in markdown, as it writes its replies: the
           body goes through the one ask renderer (AskMarkdown → the app's
           sanitiser, #3115 — the same on every surface), never printed as its
           syntax (ent#610 sign-off). -->
      <!-- trinity-enterprise#1066: a credential ask can come from any turn (a
           schedule reaches the owner's Inbox), so the card itself says WHO asks
           — whatever the surface's showAgent — and the reason is quoted as the
           agent's own words, its claim, never the platform's. -->
      <div
        v-if="ask.kind === 'credential'"
        class="mt-1 min-w-0 text-sm"
        :data-testid="`${tid.prefix}-asker-${ask.id}`"
      >
        <p>
          <span class="font-medium">{{ askerLabel(ask) }}</span> is asking you for
          <code class="font-mono">{{ ask.credential_name }}</code><template v-if="ask.credential_destination">
            <!-- trinity-enterprise#1109: the value lands elsewhere — say where, in plain words. Never "your": nothing here ties the host to the reader; an admin's registry ties it to the platform. -->
            for the agent <span class="font-medium" :data-testid="`${tid.prefix}-destination-${ask.id}`">{{ ask.credential_destination.agent_name }}</span> on the Trinity at <span class="font-medium">{{ ask.credential_destination.host }}</span></template>.<template v-if="!ask.question"> It gave no reason.</template>
        </p>
        <figure v-if="ask.question" class="mt-1">
          <figcaption class="text-xs" :data-testid="`${tid.prefix}-why-by-${ask.id}`">In {{ askerLabel(ask) }}’s words:</figcaption>
          <blockquote class="mt-0.5 border-l-2 border-current pl-2" :data-testid="`${tid.prefix}-why-${ask.id}`">
            <AskMarkdown :text="ask.question" />
          </blockquote>
        </figure>
      </div>
      <AskMarkdown
        v-else-if="ask.question && ask.question !== ask.title && !isGateCard(ask)"
        :text="ask.question"
        class="mt-0.5 min-w-0 text-gray-600 dark:text-gray-300"
        :data-testid="`${tid.prefix}-question-${ask.id}`"
      />
      <!-- trinity-enterprise#611: the exact action this approval would run, which is
           what the person is deciding. Kept on an ended ask, so it still says what
           was decided. -->
      <!-- trinity-enterprise#755: a gated-skill approval has its own card —
           the same one Operations draws (one object, two windows). -->
      <GatedSkillRequest v-if="isGateCard(ask)" :item="ask" class="mt-2" />
      <!-- trinity-enterprise#1749: a workflow run's request says the decision in
           words (title, question); its ids are for machines, so their rows sit
           behind a closed Details, and the run page is one link away for a
           person who can open it. -->
      <template v-else-if="isWorkflowRequest(ask)">
        <router-link
          v-if="runLinkOf(ask)"
          :to="runLinkOf(ask)"
          :class="INBOX_LINK_CLASS"
          class="mt-1 text-sm font-medium"
          :data-testid="`${tid.prefix}-run-${ask.id}`"
        >Open the run</router-link>
        <p
          v-if="!isEnded(ask) && starterNotice(ask)"
          class="mt-2 rounded-lg bg-status-info-50 dark:bg-status-info-900/20 px-3 py-2 text-sm text-status-info-700 dark:text-status-info-300"
          :data-testid="`${tid.prefix}-starter-${ask.id}`"
        >{{ starterNotice(ask) }}</p>
        <details class="mt-2" :data-testid="`${tid.prefix}-details-${ask.id}`">
          <summary class="cursor-pointer text-xs">Details</summary>
          <QueueProposal :proposal="ask.proposal" :uncapped="ask.approval_run?.code === 'approver'" class="mt-1" />
        </details>
      </template>
      <QueueProposal v-else-if="ask.proposal" :proposal="ask.proposal" :uncapped="ask.approval_run?.code === 'approver'" class="mt-2" />
      <!-- trinity-enterprise#1437: what THIS answer will do — the owner or an
           admin signed in with their platform account only (the platform sends
           nothing to anyone else). -->
      <p
        v-if="approvalRunNotice(ask)"
        class="mt-2 rounded-lg bg-status-info-50 dark:bg-status-info-900/20 px-3 py-2 text-sm text-status-info-700 dark:text-status-info-300"
        :data-testid="`${tid.prefix}-approval-run-${ask.id}`"
      >{{ approvalRunNotice(ask) }}</p>
      <!-- trinity-enterprise#1234: a steward's kickoff plan is too big for these
           rows; the platform attached its project, where the whole plan is. -->
      <router-link
        v-if="ask.project?.event === 'plan_proposal' && ask.project?.id"
        :to="{ name: 'WorkspaceProject', params: { projectId: ask.project.id } }"
        :class="INBOX_LINK_CLASS"
        class="mt-1 text-sm font-medium"
        :data-testid="`${tid.prefix}-plan-${ask.id}`"
      >Open the whole plan</router-link>
      <!-- ent#610 §3g L6 (E2 seam): the agent's brief — Why now, then what it
           recommends — after the proposal and before the options. Kept on an
           ended ask, like the proposal: it says what the decision was about. -->
      <QueueBrief :item="ask" part="lead" :agent-label="agentLabel || ask.agent_name" class="mt-2" />

      <!-- An ending is RENDERED, never silently dropped: an ask that simply
           vanishes reads as "answered" to the person who did not answer it.
           trinity-enterprise#611: answered / cancelled / expired, with a coarse
           who (you / the operator / timeout) and when — never an operator's
           email or the reason they gave. -->
      <p
        v-if="isEnded(ask)"
        class="mt-2 text-xs text-gray-500 dark:text-gray-400"
        :title="endedAtAbsolute(ask) || undefined"
        :data-testid="tid.ending"
      >
        {{ endingLine(ask) }}
        <!-- trinity#3524: the note the viewer gave with their own answer. -->
        <span
          v-if="ask.answer_note && workspaceOwnAnswer(ask)"
          class="mt-0.5 block"
          :data-testid="`${tid.prefix}-answer-note-${ask.id}`"
        >Your note: “{{ ask.answer_note }}”</span>
        <!-- trinity-enterprise#901: the agent's reason for withdrawing it,
             its own clamped line (full text on hover). -->
        <span
          v-if="withdrawReason(ask)"
          class="mt-0.5 block truncate"
          :title="withdrawReason(ask)"
          :data-testid="`${tid.prefix}-ending-reason`"
        >{{ withdrawReason(ask) }}</span>
        <!-- abilityai/trinity-enterprise#1108 AC #4: the answer landed, the agent
             was not running, and its next start picks it up — said plainly, so
             "answered" never implies the agent is already on it. -->
        <span
          v-if="ask.wake_state === 'pending'"
          class="mt-0.5 block"
          :data-testid="`${tid.prefix}-wake-pending`"
        >Agent not yet woken — it picks this up when it next runs.</span>
      </p>
      <!-- #3247: the agent's replacement names the ask it replaced, by
           request_id only — there is no deep link to a single item. -->
      <p
        v-if="workspaceReplacesText(ask)"
        class="mt-2 text-xs"
        :data-testid="`${tid.prefix}-replaces`"
      >
        {{ workspaceReplacesText(ask) }}
      </p>
      <!-- trinity-enterprise#1367: an alert raised again — how often, and how
           long the condition has stood. -->
      <p
        v-if="workspaceRaisedText(ask)"
        class="mt-1 text-xs tabular-nums"
        :title="formatLocalDateTime(ask.first_raised_at)"
        :data-testid="`${tid.prefix}-raised`"
      >
        {{ workspaceRaisedText(ask) }}
      </p>

      <!-- trinity-enterprise#748: a dismissal is undoable for a few seconds,
           here on the card it ended — nothing is sent until the window lapses. -->
      <div
        v-if="undoable(ask)"
        class="mt-1.5 flex items-center gap-2"
        role="status"
        aria-live="polite"
        :data-testid="`${tid.prefix}-dismissed-${ask.id}`"
      >
        <!-- The card's own ink: no new raw gray (the #2605 ratchet). -->
        <span class="text-xs">Dismissed — the agent hears nothing until this closes.</span>
        <BaseButton
          size="sm"
          variant="secondary"
          :data-testid="`${tid.prefix}-undo-${ask.id}`"
          @click="undoDismiss(ask)"
        >Undo</BaseButton>
      </div>

      <!-- ent#429: the conversation this ask was raised against. Shown only when
           it is somewhere the reader is not — an ask raised by a scheduled run
           attaches to a thread at RAISE time, and without a way back to it the
           attachment is a fact nobody can act on. Additive: its own `v-if`, so
           it never takes the controls below away (#3055 — it once did, and
           every ask read outside Main lost its answer). -->
      <!-- Sign-off: its own line (`flex w-fit` — a block box as wide as its
           words), so the inline controls below never run into it; and the
           card's own ink, underlined, with an arrow — a brand blue on the
           amber card (no dark half) was low-contrast and fought the card. -->
      <button
        v-if="threadLink && askThreadLink(ask, currentSessionId)"
        type="button"
        class="mt-1.5 flex w-fit items-center gap-1 text-xs font-medium underline underline-offset-2 decoration-1 hover:decoration-2 rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
        :data-testid="`${tid.prefix}-open-thread-${ask.id}`"
        @click="emit('open-thread', { id: askThreadLink(ask, currentSessionId), agent_name: ask.agent_name })"
      >
        Open the conversation
        <svg class="w-3 h-3 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M13 7l5 5m0 0l-5 5m5-5H6" /></svg>
      </button>

      <template v-if="!isEnded(ask)">
        <!-- #2375: controls come from the shared kind rule (queueResponseKind),
             so this surface cannot drift from desktop QueueCard and /m. An
             approval is select → optional note → explicit Send; the tapped
             option only arms Send. trinity#3527: except a skill gate's
             (`decidedByOptions`) — Approve / Reject IS the decision, so the
             option sends, with the note typed before it, and there is no Send. -->
        <template v-if="controlsKind(ask) === 'approval'">
          <!-- ent#610 §3g L6: when the brief says what an option DOES
               (impact), the options stack full-width — the label, then the
               consequence as the button's description; otherwise chips. -->
          <div class="mt-2 flex gap-2" :class="stacked(ask) ? 'flex-col' : 'flex-wrap'">
            <button
              v-for="(opt, i) in chipsOf(ask)"
              :key="`${i}:${opt}`"
              type="button"
              :disabled="busyId === ask.id"
              :class="[CHIP_BASE, picks[ask.id] === opt
                ? 'bg-action-primary-600 border-action-primary-600 text-white'
                : CHIP_IDLE, stacked(ask) ? 'w-full text-left' : '']"
              :aria-pressed="picks[ask.id] === opt"
              :aria-describedby="impactOf(ask)[opt] ? impactId(ask, i) : undefined"
              :data-testid="`${tid.prefix}-option-${ask.id}`"
              @click="pick(ask, opt)"
            >
              <!-- #3115: an option label is agent markdown, rendered inline (the
                   value sent stays the raw string). -->
              <template v-if="stacked(ask)">
                <!-- Label first: the 14px label size, then the consequence at
                     meta size in secondary ink (white on the picked arm). -->
                <span class="block text-sm font-semibold"><AskMarkdown :text="optionText(ask, opt)" inline /></span>
                <span
                  v-if="impactOf(ask)[opt]"
                  :id="impactId(ask, i)"
                  class="mt-0.5 block text-[12.5px] font-normal"
                  :class="picks[ask.id] === opt ? 'text-white' : 'text-gray-600 dark:text-gray-300'"
                >{{ impactOf(ask)[opt] }}</span>
              </template>
              <AskMarkdown v-else :text="optionText(ask, opt)" inline />
            </button>
            <!-- #3242: the platform's off-menu answer, after the agent's options;
                 hidden on an approval decided by its options (a gate). -->
            <button
              v-if="offersSomethingElse(ask)"
              type="button"
              :disabled="busyId === ask.id"
              :class="[CHIP_BASE, somethingElseArmed(ask)
                ? 'bg-action-primary-600 border-action-primary-600 text-white'
                : CHIP_IDLE, 'border-dashed', stacked(ask) ? 'w-full text-left' : '']"
              :aria-pressed="somethingElseArmed(ask)"
              :data-testid="`${tid.prefix}-something-else-${ask.id}`"
              @click="pick(ask, SOMETHING_ELSE)"
            >{{ SOMETHING_ELSE_LABEL }}</button>
          </div>
          <form class="mt-2 flex items-center gap-2" @submit.prevent="submit(ask)">
            <!-- ent#610 §3g B2: a pick moves focus here, so the Enter that
                 follows sends (the form's submit) instead of re-clicking the
                 chip and unselecting it. -->
            <input
              :ref="(el) => setNoteRef(ask.id, el)"
              v-model="notes[ask.id]"
              type="text"
              maxlength="4000"
              :disabled="busyId === ask.id"
              :placeholder="somethingElseArmed(ask) ? 'What should it do instead? None of the options will run.' : noteCopy(ask).placeholder"
              :aria-label="somethingElseArmed(ask) ? 'Instruction' : noteCopy(ask).label"
              :class="FIELD"
              :data-testid="`${tid.prefix}-note-${ask.id}`"
              @keydown.enter="(oneClick(ask) || !picks[ask.id]) && $event.preventDefault()"
            />
            <span
              v-if="oneClick(ask) && busyId === ask.id"
              class="text-xs"
              role="status"
              :data-testid="`${tid.prefix}-sending-${ask.id}`"
            >Sending…</span>
            <button
              v-if="!oneClick(ask)"
              type="submit"
              :disabled="busyId === ask.id || !approvalSendable(ask)"
              :class="SEND"
              :aria-label="somethingElseArmed(ask) ? 'Send instruction' : undefined"
              :data-testid="`${tid.prefix}-send-${ask.id}`"
            >{{ busyId === ask.id ? 'Sending…' : 'Send' }}</button>
          </form>
        </template>

        <!-- trinity-enterprise#1066: a credential ask is answered through the
             masked secret field, never a typed answer — the value goes to the
             agent's environment, the ask ends "provided" by name. -->
        <PortalCredentialField
          v-else-if="controlsKind(ask) === 'credential'"
          :ask="ask"
          :notify-answered="notifyAnswered"
          @provided="(answered) => credentialProvided(ask, answered)"
        />

        <!-- An alert only wants acknowledging; "Got it" mirrors desktop and /m. -->
        <button
          v-else-if="controlsKind(ask) === 'acknowledge'"
          type="button"
          :disabled="busyId === ask.id"
          class="mt-2"
          :class="SEND"
          :data-testid="`${tid.prefix}-ack-${ask.id}`"
          @click="submit(ask)"
        >{{ busyId === ask.id ? 'Sending…' : 'Got it' }}</button>

        <!-- A question (or an approval that offered no options) takes a typed
             answer — sent as the DECISION (`response`), never as a note (#2375).
             ent#610 §3g B3: the options a question offered are quick picks
             that FILL the answer — they never send. -->
        <template v-else>
        <div v-if="quickPicks(ask).length" class="mt-2 flex flex-wrap gap-2">
          <button
            v-for="(opt, i) in quickPicks(ask)"
            :key="`${i}:${opt}`"
            type="button"
            :disabled="busyId === ask.id"
            :class="[CHIP_BASE, drafts[ask.id] === opt ? CHIP_CHOSEN : CHIP_IDLE]"
            :aria-pressed="drafts[ask.id] === opt"
            :data-testid="`${tid.prefix}-pick-${ask.id}`"
            @click="fillAnswer(ask, opt)"
          ><AskMarkdown :text="opt" inline /></button>
        </div>
        <form class="mt-2 flex items-center gap-2" @submit.prevent="submit(ask)">
          <input
            :ref="(el) => setAnswerRef(ask.id, el)"
            v-model="drafts[ask.id]"
            type="text"
            maxlength="500"
            :disabled="busyId === ask.id"
            placeholder="Your answer…"
            :class="FIELD"
            :data-testid="`${tid.prefix}-input-${ask.id}`"
          />
          <button
            type="submit"
            :disabled="busyId === ask.id || !String(drafts[ask.id] || '').trim()"
            :class="SEND"
            :data-testid="`${tid.prefix}-send-${ask.id}`"
          >{{ busyId === ask.id ? 'Sending…' : 'Send' }}</button>
        </form>
        </template>

        <!-- ent#610 §3g L6: what happens if nobody answers, beside the answer
             row — only while the ask can still be answered. -->
        <QueueBrief :item="ask" part="fallback" class="mt-2" />

        <!-- trinity-enterprise#747 / #748: talk it through before deciding, or
             decline to decide. Secondary to the answer above: the answer stays
             the card's one primary action. Discuss is hidden inside the very
             chat it would open. -->
        <div
          v-if="canDiscuss(ask) || canDismiss(ask)"
          class="mt-2 flex flex-wrap items-center gap-2"
          :data-testid="`${tid.prefix}-actions-${ask.id}`"
        >
          <BaseButton
            v-if="canDiscuss(ask)"
            size="sm"
            variant="secondary"
            :loading="discussingId === ask.id"
            loading-label="Opening…"
            :disabled="busyId === ask.id"
            :data-testid="`${tid.prefix}-discuss-${ask.id}`"
            @click="discuss(ask)"
          >{{ ask.discussion_chat_id ? 'Continue discussion' : 'Discuss' }}</BaseButton>
          <BaseButton
            v-if="canDismiss(ask)"
            size="sm"
            variant="ghost"
            :disabled="busyId === ask.id || discussingId === ask.id"
            title="End this ask without answering. The agent is told you chose not to decide."
            :data-testid="`${tid.prefix}-dismiss-${ask.id}`"
            @click="dismiss(ask)"
          >Dismiss</BaseButton>
        </div>

        <p v-if="errors[ask.id] || store.askDismissErrors[ask.id]" class="mt-1.5 text-xs text-red-600 dark:text-red-400">{{ errors[ask.id] || store.askDismissErrors[ask.id] }}</p>
      </template>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, reactive, ref, watch, onBeforeUnmount } from 'vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import AskMarkdown from '@/components/operator/AskMarkdown.vue'
import QueueProposal from '../operator/QueueProposal.vue'
import GatedSkillRequest from '../operator/GatedSkillRequest.vue'
import QueueBrief from '../operator/QueueBrief.vue'
import PortalCredentialField from './PortalCredentialField.vue'
import { agentLabels } from './portalInbox'
import { useClientPortalStore } from '@/stores/clientPortal'
import {
  expiredLabel, askThreadLink, answerConfirmation, ANSWER_CONFIRMATION_MS, INBOX_LINK_CLASS,
} from './portalUtils'
import { queueResponseKind, buildQueueResponse, queueTypeLabel } from '@/utils/operatorQueue'
// #2915: the same home; a second line so the #2375 import pin above stays byte-exact.
import { respondRefusedAsDiverged, QUEUE_RESPONSE_DIVERGED } from '@/utils/operatorQueue'
// trinity-enterprise#611: the one ending rule, a third line for the same reason.
import { queueEnding, workspaceEndingText, workspaceRaisedText, workspaceReplacesText } from '@/utils/operatorQueue'
// trinity#3524: the viewer's own answer on an answered card.
import { workspaceOwnAnswer } from '@/utils/operatorQueue'
// trinity-enterprise#610 §3g B3/B5: the Workspace's badge and a question's quick picks.
import { workspaceAskBadge, questionQuickPicks } from '@/utils/operatorQueue'
// trinity-enterprise#610 §3g L6 (E2 seam): the brief's per-option consequence.
import { briefImpactFor } from '@/utils/operatorQueue'
// trinity-enterprise#755: the gated-skill approval card.
import { isGateCard, gateRejecting } from '@/utils/skillGateCard'
// #3242: the reserved off-menu approval answer.
import { SOMETHING_ELSE, SOMETHING_ELSE_LABEL, offeredChips, decidedByOptions } from '@/utils/operatorQueue'
import { approvalRunNotice } from '@/utils/operatorQueue'
// trinity-enterprise#1749: a workflow run's approval / stop request.
import { isWorkflowRequest, workflowOptionWord, workflowRunPath, canOpenWorkflowRun, workflowStarterNotice } from '@/utils/workflowRequest'
import { useAuthStore } from '@/stores/auth'
import { formatLocalDateTime, formatRelativeTime } from '@/utils/timestamps'
// trinity-enterprise#610 A2 round 1: the row's urgency rule, for the pane's card header.
import { priorityBadge, expiresSoonLabel, needsExpiryTick } from './portalAskUrgency'

const DEFAULT_TESTID_PREFIX = 'portal-ask'
// An option chip at rest — the approval's unpicked arm and a question's quick
// pick (ent#610 §3g B3) are one look, spelled once.
// A2 round 1: the design-system focus ring (never the browser outline), a 44px
// target on a phone, and a dark border that keeps 3:1 on the amber card
// (gray-600 measured 2.16:1). Colour stays on the mutually exclusive arms
// below (#2662); CHIP_BASE carries none.
const RING = 'focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40'
// Round 2 (QA mobile F2): 44px on any touch screen, not only below `sm` — a
// 768 tablet measured 28–34px, and the tile in the thread is where it answers.
const CHIP_BASE = `rounded-lg border text-xs font-medium px-2.5 py-1.5 max-sm:min-h-11 [@media(pointer:coarse)]:min-h-11 disabled:opacity-50 ${RING}`
const CHIP_IDLE = 'bg-white dark:bg-gray-900 border-gray-300 dark:border-gray-500 text-gray-700 dark:text-gray-200 hover:border-action-primary-500'
// A quick pick that filled the answer: a light tint, never the solid armed
// approval — it chose the text, it did not arm a send.
const CHIP_CHOSEN = 'bg-action-primary-50 dark:bg-action-primary-500/16 border-action-primary-500 text-action-primary-700 dark:text-action-primary-300'
const FIELD = 'flex-1 min-w-0 rounded-lg border border-gray-300 dark:border-gray-500 bg-white dark:bg-gray-900 px-2.5 py-1.5 text-sm max-sm:min-h-11 [@media(pointer:coarse)]:min-h-11 focus:outline-none focus:border-action-primary-500 focus:ring-[3px] focus:ring-action-primary-500/40 dark:focus:ring-action-primary-400/40'
const SEND = `rounded-lg bg-action-primary-600 hover:bg-action-primary-700 disabled:opacity-50 text-white text-xs font-medium px-2.5 py-1.5 max-sm:min-h-11 [@media(pointer:coarse)]:min-h-11 ${RING}`

const props = defineProps({
  // Omit to render every ask addressed to this user (chat/global); pass a name to
  // render one agent's (the agent page).
  agentName: { type: String, default: null },
  // ent#525: or several agents' asks. (Work rendered its participants' asks
  // here until the 09-30 ruling, trinity-enterprise#610; it now draws one line
  // to the Inbox.) A computed over `store.asks`, never a narrowed fetch:
  // `fetchAsks(agentName)` replaces the shared list the sidebar badge reads.
  agentNames: { type: Array, default: null },
  // ent#661 v3: or exactly these asks — a project's "Needs you" card. The ids
  // come from the server's project read, which already applied the Inbox's
  // own addressee rule; this only narrows the shared list, never widens it.
  askIds: { type: Array, default: null },
  showAgent: { type: Boolean, default: false },
  // trinity-enterprise#611: only what is still waiting — a project's "Needs
  // you" card. Every other rendering also shows asks that ended.
  pendingOnly: { type: Boolean, default: false },
  // The thread on screen, when there is one. Only used to suppress a link that
  // would go where the reader already is (ent#429).
  currentSessionId: { type: String, default: null },
  // trinity-enterprise#610 (D8): the Inbox pane renders ONE ask through this
  // same component rather than a second card. `askIds` narrows to those asks
  // and wins over `pendingOnly`: an ask that ends while it is selected stays
  // drawn in place, as ended (§3g S1, principle 5) — unless the reader ended it
  // themselves here, which `notifyAnswered` below tells the Inbox.
  askIds: { type: Array, default: null },
  // trinity-enterprise#610 (D8): namespaces EVERY data-testid this component
  // emits, the static ones included, so two instances rendering the same ask
  // (the Inbox pane next to the Work tab) never share an address. The rule:
  //   root          `${prefix}s`              (portal-asks)
  //   confirmation  `${prefix}-confirmation`  (portal-ask-confirmation)
  //   per ask       `${prefix}-${id}`, `${prefix}-<part>-${id}`
  //   ending        `${prefix}-ending`        (portal-ask-ending)
  //   sync badge    `queue-sync-badge` with the default prefix (the id the
  //                 #2915 specs address), `${prefix}-sync-badge` otherwise.
  // With the default every id is byte-identical to what it was before. (The
  // literal repeats DEFAULT_TESTID_PREFIX: defineProps is hoisted out of setup.)
  testidPrefix: { type: String, default: 'portal-ask' },
  // #3055: a surface that is already beside the ask's chat can turn the
  // "Open the conversation" link off. It never affects the controls.
  threadLink: { type: Boolean, default: true },
  // ent#610 A2 round 1: the Inbox pane puts the priority and the expiry in the
  // card's header (the row's badges), since its context sits below Send.
  showUrgency: { type: Boolean, default: false },
  // The agent's display name, when the surface has one (the Inbox pane) —
  // "Scout Bot recommends", not the slug (A2 round 1).
  agentLabel: { type: String, default: '' },
  // The Inbox's "answer, then next": called with (askId, answered) once the
  // server CONFIRMED the reader's own answer — never on a failure, never for a
  // Dismiss. A function prop, not an emit: the Inbox pane is keyed by the item,
  // so selecting another row while the answer is on the wire unmounts this
  // card, and Vue drops an emit from an unmounted instance. A surface that
  // passes it takes over what happens next, so the "Sent" line is not shown.
  notifyAnswered: { type: Function, default: null },
  // The same surface: how long this card ignores a send after it mounts. An
  // auto-advance puts this ask's buttons where the last ask's were, and a late
  // second click must not answer an ask the reader has not read (0 = never).
  holdMs: { type: Number, default: 0 },
})

const emit = defineEmits(['open-thread'])

const store = useClientPortalStore()
// trinity-enterprise#1066: who is asking, by the name the person knows it by.
const labelOf = computed(() => agentLabels(store.agents))
const askerLabel = (ask) => props.agentLabel || labelOf.value[ask.agent_name] || ask.agent_name || 'An agent'
const busyId = ref(null)
const drafts = reactive({})   // question: the typed answer (the DECISION)
const picks = reactive({})    // approval: the selected option
const notes = reactive({})    // approval: the optional free-text note
const errors = reactive({})
const diverged = reactive({})   // #2915: ask id → the person has seen the divergence notice

// ent#610 §3g B2/B3/after-Send: the elements focus moves between. Plain maps,
// not refs — nothing renders from them.
const cardEls = new Map()
const noteEls = new Map()
const answerEls = new Map()
const keep = (map) => (id, el) => { if (el) map.set(id, el); else map.delete(id) }
const setCardRef = keep(cardEls)
const setNoteRef = keep(noteEls)
const setAnswerRef = keep(answerEls)
// A coarse pointer is a touch screen: focusing a field there pops the keyboard
// over the options the person is still reading, so focus stays put.
const coarsePointer = () => (
  typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  && window.matchMedia('(pointer: coarse)').matches
)

// B2: a pick arms Send and moves to the note, so Enter sends; an un-pick
// only disarms. Still two steps (#2375) — the pick never sends — except on a
// skill gate (trinity#3527), whose options are the whole decision: the pick
// sends, with whatever note was typed first.
const oneClick = (ask) => decidedByOptions(ask)
function pick(ask, opt) {
  if (oneClick(ask)) {
    if (busyId.value === ask.id || held) return
    picks[ask.id] = opt
    submit(ask)
    return
  }
  const next = picks[ask.id] === opt ? null : opt
  picks[ask.id] = next
  if (!next || coarsePointer()) return
  nextTick(() => noteEls.get(ask.id)?.focus())
}
// #3242: the platform's off-menu answer, unless the approval is decided by
// its options. With no pick, typing arms it (the note box is the instruction);
// Enter never sends that auto-armed state — the person clicks Send.
const offersSomethingElse = (ask) => !decidedByOptions(ask)
// trinity-enterprise#755: beside a picked Reject on a gated-skill approval the
// note is the reason, and the requester is told it.
const NOTE = { placeholder: 'Add a note (optional)…', label: 'Note' }
const REASON = { placeholder: 'Reason (optional) — the requester is told', label: 'Reason' }
// trinity#3527: a one-click gate card sends on Approve / Reject, so the note is
// typed first — and on Reject it is the reason the requester is told.
const ONE_CLICK_NOTE = { placeholder: 'Reason if you reject (optional), then choose above…', label: 'Reason' }
const noteCopy = (ask) => (oneClick(ask) ? ONE_CLICK_NOTE : gateRejecting(ask, picks[ask.id]) ? REASON : NOTE)
const approvalOption = (ask) => picks[ask.id]
  ?? (offersSomethingElse(ask) && (notes[ask.id] || '').trim() ? SOMETHING_ELSE : null)
const somethingElseArmed = (ask) => approvalOption(ask) === SOMETHING_ELSE
const approvalSendable = (ask) =>
  buildQueueResponse({ kind: 'approval', option: approvalOption(ask), note: notes[ask.id] || '' }) !== null
// E2 seam: an approval whose brief says what an option does stacks its options.
const impactOf = (ask) => briefImpactFor(ask)
// trinity-enterprise#1749: a workflow request's options read as words with a
// capital (the value sent stays the option); other kinds' labels as written.
const optionText = (ask, opt) => (isWorkflowRequest(ask) ? workflowOptionWord(opt) : opt)
// "Open the run" only for a reader who can open the run page: a platform
// account above the Workspace-only rung. The entitlement is the run route's to
// check (`requiresEntitlement: 'workflow_runs'`); the Workspace never reads the
// operator feature-flags route, which refuses a Workspace-only reader (#837).
const authStore = useAuthStore()
const canOpenRun = computed(() => canOpenWorkflowRun(authStore.user?.role))
const runLinkOf = (ask) => (canOpenRun.value ? workflowRunPath(ask) : null)
// trinity-enterprise#1749 follow-up: the run's starter cannot approve a step
// that cannot be undone. Told before pressing anything, and offered no Approve
// (the platform refuses it from them); Reject stays theirs.
const starterNotice = (ask) => workflowStarterNotice(ask, store.clientEmail || authStore.user?.email)
const chipsOf = (ask) => (starterNotice(ask) ? offeredChips(ask).filter((o) => o !== 'approve') : offeredChips(ask))
const stacked = (ask) => Object.keys(impactOf(ask)).length > 0
const impactId = (ask, i) => `${tid.value.prefix}-impact-${ask.id}-${i}`
// B3: a quick pick FILLS the answer and focuses it; the person still sends.
const quickPicks = (ask) => questionQuickPicks({ type: ask.kind, options: ask.options })
function fillAnswer(ask, opt) {
  drafts[ask.id] = opt
  // Not on a touch screen: the keyboard would cover the other picks (the
  // approval pick's rule — A2 round 1, QA F1).
  if (coarsePointer()) return
  nextTick(() => answerEls.get(ask.id)?.focus())
}

const allItems = computed(() => {
  if (Array.isArray(props.askIds)) {
    const ids = new Set(props.askIds)
    return store.asks.filter((a) => ids.has(a.id))
  }
  if (props.agentName) return store.asksForAgent(props.agentName)
  if (Array.isArray(props.agentNames)) {
    const names = new Set(props.agentNames.filter(Boolean))
    return store.asks.filter((a) => names.has(a.agent_name))
  }
  return store.asks
})
const items = computed(() => {
  if (Array.isArray(props.askIds)) {
    const ids = new Set(props.askIds.filter(Boolean))
    return store.asks.filter((a) => ids.has(a.id))
  }
  // trinity-enterprise#748: an ask inside its Undo window stays drawn, so the
  // Undo is reachable even where only waiting asks are shown.
  return props.pendingOnly
    ? allItems.value.filter((a) => a.status === 'pending' || store.askDismissals[a.id])
    : allItems.value
})

const tid = computed(() => {
  const p = props.testidPrefix || DEFAULT_TESTID_PREFIX
  return {
    prefix: p,
    root: `${p}s`,
    confirmation: `${p}-confirmation`,
    ending: `${p}-ending`,
    syncBadge: p === DEFAULT_TESTID_PREFIX ? 'queue-sync-badge' : `${p}-sync-badge`,
  }
})

// trinity-enterprise#611 — how an ask ended, from the one rule.
const isEnded = (ask) => ask.status !== 'pending'
function endingLine(ask) {
  const ending = queueEnding(ask)
  // An expiry keeps its own sentence: the deadline is the fact a person reads.
  if (!ending || ending.kind === 'expired') return expiredLabel(ask.expires_at)
  // trinity#3524: an ask the viewer answered says WHICH answer, not just "by you".
  const text = workspaceOwnAnswer(ask)?.text || workspaceEndingText(ask)
  return ending.when ? `${text} · ${formatRelativeTime(ending.when)}` : text
}
// trinity-enterprise#901: the agent's reason, for an ask it withdrew only.
function withdrawReason(ask) {
  const ending = queueEnding(ask)
  return ending?.kind === 'withdrawn' ? ending.reason || '' : ''
}
const endedAtAbsolute = (ask) => {
  const when = queueEnding(ask)?.when
  return when ? formatLocalDateTime(when) : ''
}
// ent#468: a confirmation keeps the component mounted after the last ask goes.
// Gating on `items.length` alone unmounted the whole surface at the instant the
// row was removed, which is the same instant the confirmation is created — so
// the message would have been rendered for exactly zero frames.
const confirmations = ref([])

// The header's expiry badge counts down like the row's: a 30 s clock, only
// while a shown pending ask expires within the day.
const now = ref(Date.now())
let urgencyTick = null
watch(() => props.showUrgency && needsExpiryTick(items.value, now.value), (on) => {
  if (on && !urgencyTick) urgencyTick = setInterval(() => { now.value = Date.now() }, 30_000)
  else if (!on && urgencyTick) { clearInterval(urgencyTick); urgencyTick = null }
}, { immediate: true })
onBeforeUnmount(() => { if (urgencyTick) clearInterval(urgencyTick) })
const visible = computed(() => (
  store.asksAvailable && (items.value.length > 0 || confirmations.value.length > 0)
))

let confirmationTimers = []

function showConfirmation(message) {
  if (!message) return
  const id = `ack-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
  confirmations.value.push({ id, message })
  const timer = setTimeout(() => {
    confirmations.value = confirmations.value.filter((c) => c.id !== id)
    // Drop the handle too: a fired timer left in the list is dead weight that
    // grows for the life of the mount, and `onBeforeUnmount` would then clear
    // a pile of expired ids.
    confirmationTimers = confirmationTimers.filter((t) => t !== timer)
  }, ANSWER_CONFIRMATION_MS)
  confirmationTimers.push(timer)
}

// A timer that outlives the component would write to a dead ref on a chat
// switch — the surface unmounts and remounts constantly. `gone` covers the
// other half: an answer confirmed AFTER the unmount (the reader moved on while
// it was on the wire) must not start a timer nothing will clear.
let gone = false
onBeforeUnmount(() => {
  gone = true
  confirmationTimers.forEach(clearTimeout)
  confirmationTimers = []
})

// `holdMs`: see the prop. Not reactive — nothing renders from it, the controls
// look the same; a send inside the window is simply not taken.
let held = props.holdMs > 0
let holdTimer = held ? setTimeout(() => { held = false; holdTimer = null }, props.holdMs) : null
onBeforeUnmount(() => { if (holdTimer) clearTimeout(holdTimer) })

// #4502: what to say about an answer that landed. A surface that
// takes the answer over (`notifyAnswered`, the Inbox pane) says nothing here.
// "is picking this up" needs the agent to be running, and the response cannot
// know that (answerConfirmation), so an answer that requested a wake re-reads
// the roster first, quietly. Nothing is said while that read is out, and a
// read that fails says only "Sent.": the roster in hand is from page load, and
// the line must never claim an agent that has stopped since.
// The read is bounded: a roster that does not answer must not hold the line
// back, so after ROSTER_WAIT_MS it counts as a read that failed.
const ROSTER_WAIT_MS = 1500
async function confirmAnswer(answered, ask) {
  if (props.notifyAnswered || gone) return
  let availability = null
  let verified = true
  if (answered && answered.status === 'answered' && answered.resume_requested === true) {
    let giveUp = null
    try {
      // `refreshRoster` resolves true only for a read that succeeded.
      verified = (await Promise.race([
        store.refreshRoster(),
        new Promise((resolve) => { giveUp = setTimeout(resolve, ROSTER_WAIT_MS) }),
      ])) === true
    } catch (_) { verified = false }
    clearTimeout(giveUp)
    availability = (store.agents || []).find((a) => a && a.name === ask.agent_name)?.availability || null
  }
  if (gone) return
  showConfirmation(answerConfirmation(answered, ask.agent_name, { availability, verified }))
}

// #2375: one label set and one controls rule across desktop, /m and the
// Workspace — both come from utils/operatorQueue, the single home #2370
// established. An ask's `kind` is the queue row's `type` verbatim.
const kindLabel = (kind) => queueTypeLabel(kind) || 'Question'
// trinity-enterprise#1134: the seat a `to: project` ask reached this reader
// through. Only the two seats the platform resolves; anything else says nothing.
const PROJECT_SEATS = new Set(['steward', 'creator'])
const projectSeat = (ask) => (
  ask?.destination?.kind === 'project' && PROJECT_SEATS.has(ask.destination.seat) ? ask.destination.seat : null
)
const controlsKind = (ask) => queueResponseKind({ type: ask.kind, options: ask.options })

// trinity-enterprise#747: an alert has nothing to decide, so nothing to
// discuss; and the chat already discussing this ask needs no link to itself.
// trinity-enterprise#816: not on a SHARED ask (one delivered to everyone a role
// resolves to) — the server refuses both (`shared_ask`) until they are per
// person, so the card does not offer them.
// trinity-enterprise#1066: nor on a credential ask — a discussion chat is a
// composer, which is exactly where the value must not be typed.
const canDiscuss = (ask) => ask.kind !== 'alert' && ask.kind !== 'credential' && !ask.shared
  && !(ask.discussion_chat_id && ask.discussion_chat_id === props.currentSessionId)
// trinity-enterprise#748: a question or an approval can be declined; an alert
// is acknowledged ("Got it"), which already ends it without a decision.
const canDismiss = (ask) => ask.kind !== 'alert' && !ask.shared
// Not once the dismissal is on the wire: the server may already have told the agent.
const undoable = (ask) => !!store.askDismissals[ask.id] && !store.askDismissals[ask.id].committing
const discussingId = ref(null)

async function discuss(ask) {
  if (discussingId.value) return
  discussingId.value = ask.id
  errors[ask.id] = null
  try {
    const out = await store.discussAsk(ask.id)
    if (out?.chat_id) emit('open-thread', { id: out.chat_id, agent_name: out.agent_name || ask.agent_name })
  } catch (err) {
    errors[ask.id] = err.response?.data?.detail?.message || 'Could not open the discussion. Try again.'
  } finally {
    discussingId.value = null
  }
}

// One click, no confirmation: the Undo on the card is the safety net.
function dismiss(ask) {
  errors[ask.id] = null
  store.dismissAsk(ask.id)
}

async function undoDismiss(ask) {
  if (!store.undoDismissAsk(ask.id)) return
  await nextTick()
  cardEls.get(ask.id)?.focus?.({ preventScroll: true })
}

// trinity-enterprise#1066: the secret field answered — the same confirmation
// and focus landing as a typed answer (below), nothing kept.
async function credentialProvided(ask, answered) {
  confirmAnswer(answered, ask)
  await nextTick()
  cardEls.get(ask.id)?.focus?.({ preventScroll: true })
}

async function submit(ask) {
  // Enter is the main path now (B2): a second Enter while the first is on the
  // wire must not POST again (the second would be refused as already answered).
  if (busyId.value === ask.id || held) return
  // The shared builder decides the wire shape: the decision travels as
  // `response` (the field the agent reads), a note as `response_text`. It
  // returns null when there is nothing valid to send — no option picked,
  // blank answer — and the controls stay armed.
  const body = buildQueueResponse({
    kind: controlsKind(ask),
    option: approvalOption(ask),
    note: notes[ask.id] || '',
    answer: drafts[ask.id] || '',
  })
  if (!body) return
  busyId.value = ask.id
  errors[ask.id] = null
  try {
    const answered = await store.answerAsk(ask.id, {
      response: body.response, responseText: body.response_text,
      acknowledgeDivergence: !!diverged[ask.id],
    })
    delete diverged[ask.id]
    // The server confirmed it: tell the surface that advances on that (the
    // Inbox). Only here, on the success path — a refusal lands in `catch`.
    props.notifyAnswered?.(ask.id, answered)
    // ent#468: the response was discarded here, so `resume_requested` and the
    // `answered` status were on the wire and read by nothing.
    confirmAnswer(answered, ask)
    delete drafts[ask.id]
    delete picks[ask.id]
    delete notes[ask.id]
    if (gone) return
    // After Send the controls unmount (the ask ended), and focus fell to
    // <body>. It lands on the answered card instead, where the ending line
    // and the confirmation above say what happened. A card that left the
    // list (a surface showing pending only) has nothing to hold focus.
    await nextTick()
    cardEls.get(ask.id)?.focus?.({ preventScroll: true })
  } catch (err) {
    if (respondRefusedAsDiverged(err)) {
      // #2915: the agent changed or closed this ask after it was read. Show it,
      // refresh the projection so the badge appears, and let the next send
      // answer anyway.
      diverged[ask.id] = true
      errors[ask.id] = QUEUE_RESPONSE_DIVERGED
      if (typeof store.fetchAsks === 'function') { try { await store.fetchAsks() } catch (_) { /* the notice stands */ } }
      return
    }
    // The backend's refusals are already written for a human ("This ask expired
    // before it was answered."), so surface them rather than replacing them with
    // a generic failure.
    errors[ask.id] = err.response?.data?.detail?.message
      || err.response?.data?.detail
      || 'Could not send your answer.'
  } finally {
    busyId.value = null
  }
}
</script>
