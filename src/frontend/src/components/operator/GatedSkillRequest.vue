<!--
  trinity-enterprise#755 — the gated-skill approval card: which agent would run
  which skill, with what input, on whose request, by when, and how it ended.

  ONE component for the Workspace Inbox, the chat card and Operations
  (`PortalAsks`, `QueueCard`, `ResolvedCard`), rendered in place of the generic
  `QueueProposal` when the ask carries the platform's `gate` view. The input is
  the ask's frozen `proposal.input` — exactly what Approve runs. The card says
  everything the gate's question says, so its hosts leave the question out.
  Every value is requester- or agent-authored: text interpolation only, never
  v-html.
-->
<template>
  <div data-testid="gate-card">
    <dl class="rounded-lg bg-gray-50 dark:bg-gray-900/50 px-3 py-2 space-y-2 text-[12.5px]">
      <div :class="ROW">
        <dt :class="TERM">Agent</dt>
        <dd :class="VALUE" data-testid="gate-card-agent">{{ item.agent_name }}</dd>
      </div>
      <div :class="ROW">
        <dt :class="TERM">{{ skills.length === 1 ? 'Skill' : 'Skills' }}</dt>
        <dd class="min-w-0 space-y-1">
          <p v-for="skill in skills" :key="skill.name" data-testid="gate-card-skill">
            <span class="font-mono font-semibold text-gray-900 dark:text-gray-100">{{ skill.name }}</span>
            <span v-if="skill.description" class="text-gray-600 dark:text-gray-300"> — {{ skill.description }}</span>
          </p>
        </dd>
      </div>
      <!-- trinity#3527: a chat surface sent earlier turns with the request — lead
           with the message typed that turn; the full input (what Approve runs) follows. -->
      <div v-if="gate.request" :class="ROW">
        <dt :class="TERM">Request</dt>
        <dd :class="[VALUE, 'whitespace-pre-wrap']" data-testid="gate-card-request">{{ gate.request }}</dd>
      </div>
      <div :class="ROW">
        <dt :class="TERM">{{ gate.request ? 'Full input' : 'Input' }}</dt>
        <dd class="min-w-0 flex-1">
          <!-- Bounded either way: folded to a few lines, or scrolling in its own box.
               PR #4552 review 3: one block per line with a hanging indent, so a
               wrapped segment (a long line, a run of spaces) never starts at the
               left edge, where only a real line start (a sender line) sits.
               4ch: a wrapped segment also sits right of the `  | ` marker
               that starts a post's further lines.
               trinity-enterprise#1437: unbounded for a viewer whose Approve runs
               it with owner-level access — they read all of it before deciding. -->
          <div
            class="font-mono text-gray-900 dark:text-gray-100"
            :class="runsAsApprover ? '' : (foldable && folded ? 'max-h-24 overflow-y-auto' : 'max-h-80 overflow-y-auto')"
            data-testid="gate-card-input"
          ><div
            v-for="(line, i) in inputLines"
            :key="i"
            class="min-h-[1lh] whitespace-pre-wrap break-words pl-[4ch] -indent-[4ch]"
            data-testid="gate-card-input-line"
          >{{ line }}</div></div>
          <BaseButton
            v-if="foldable"
            size="sm"
            variant="ghost"
            class="mt-1"
            :aria-expanded="!folded"
            data-testid="gate-card-input-toggle"
            @click.stop="folded = !folded"
          >{{ folded ? 'Show the whole input' : 'Show less' }}</BaseButton>
          <p v-if="gate.request" class="mt-1 text-xs text-gray-500 dark:text-gray-400" data-testid="gate-card-history-note">
            Sent with earlier messages of the conversation as context. Approve runs this whole text.
          </p>
        </dd>
      </div>
      <div v-if="gate.also_sent" :class="ROW">
        <dt :class="TERM">Also sent</dt>
        <dd :class="[VALUE, 'whitespace-pre-wrap']" data-testid="gate-card-also-sent">{{ gate.also_sent }}</dd>
      </div>
      <div :class="ROW">
        <dt :class="TERM">Requested by</dt>
        <dd :class="VALUE" data-testid="gate-card-requester">
          {{ requester.label || 'A caller' }}
          <template v-if="canOpenRuns && requester.execution_id && requester.agent">
            ·
            <router-link
              :to="runPath(requester.agent, requester.execution_id)"
              :class="LINK"
              data-testid="gate-card-requester-run"
              @click.stop
            >from this run</router-link>
          </template>
        </dd>
      </div>
      <div :class="ROW">
        <dt :class="TERM">Raised</dt>
        <dd :class="VALUE" :title="formatLocalDateTime(item.created_at)" data-testid="gate-card-raised">
          {{ formatRelativeTime(item.created_at) }}
        </dd>
      </div>
      <div v-if="item.expires_at" :class="ROW">
        <dt :class="TERM">Deadline</dt>
        <dd :class="[VALUE, 'tabular-nums']" data-testid="gate-card-deadline">
          {{ formatLocalDateTime(item.expires_at) }}
        </dd>
      </div>
      <div v-if="waiting" :class="ROW">
        <dt :class="TERM">Waiting on</dt>
        <dd :class="VALUE" data-testid="gate-card-waiting-on">{{ waiting }}</dd>
      </div>
    </dl>

    <p
      v-if="deciding"
      class="mt-2 text-[12.5px] text-gray-600 dark:text-gray-300"
      data-testid="gate-card-hint"
    >{{ hint }}</p>
    <p
      v-if="outcome"
      class="mt-2 flex flex-wrap items-center gap-2 text-[12.5px] text-gray-600 dark:text-gray-300"
      data-testid="gate-card-outcome"
      :data-state="outcome.state"
    >
      <BaseBadge :variant="outcome.variant">{{ outcome.label }}</BaseBadge>
      <span>{{ outcome.text }}</span>
      <router-link
        v-if="canOpenRuns && outcome.ran && gate.execution_id"
        :to="runPath(item.agent_name, gate.execution_id)"
        :class="LINK"
        data-testid="gate-card-run"
        @click.stop
      >Open the run</router-link>
    </p>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import { gateOutcome, gateInputLong, standInNote, waitsForNobody } from '../../utils/skillGateCard'
import { formatLocalDateTime, formatRelativeTime } from '../../utils/timestamps'
import { kindOptionLabel } from '../../utils/skillCards'
import { isWorkspaceOnlyRole } from '../../utils/workspaceOnly'
import { useAuthStore } from '../../stores/auth'

const ROW = 'flex items-start gap-3'
const TERM = 'flex-shrink-0 w-24 text-gray-500 dark:text-gray-400'
const VALUE = 'min-w-0 break-words text-gray-900 dark:text-gray-100'
const LINK = 'font-medium underline underline-offset-2 text-action-primary-700 dark:text-action-primary-300 rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40'

const props = defineProps({
  // The ask: an operator-queue row or a Workspace ask, carrying `gate`.
  item: { type: Object, required: true },
})

const gate = computed(() => props.item.gate || {})
const skills = computed(() => (Array.isArray(gate.value.skills) ? gate.value.skills : []))
const requester = computed(() => gate.value.requester || {})
const input = computed(() => {
  const value = props.item.proposal?.input
  return typeof value === 'string' ? value : ''
})
const inputLines = computed(() => input.value.split('\n'))
const long = computed(() => gateInputLong(input.value))
// trinity-enterprise#1437: this viewer's Approve runs it as their own turn —
// with owner-level access, or (abilityai/trinity-enterprise#1675) a seated
// decider's, with the access the agent has when they chat with it.
const runsAsApprover = computed(() => gate.value.runs_as_approver === true)
const hint = computed(() => {
  const to = requester.value.label || 'whoever asked'
  if (!runsAsApprover.value) return 'Approve runs it once, exactly as written. Reject runs nothing.'
  if (gate.value.runs_as_reach === 'seat') {
    return 'Approve runs it once, exactly as written, as your own turn: with the access the agent ' +
      `has when you chat with it, commands included. Its reply goes back to ${to}. Reject runs nothing.`
  }
  return 'Approve runs it once, exactly as written, in a turn recorded as yours with owner-level ' +
    `access, and its reply goes back to ${to}. Reject runs nothing.`
})
// PR #3648 review: with a Request row shown, the full input — what Approve
// runs — is never folded away under it, so nothing it carries can hide. Nor
// for a viewer whose Approve runs it with owner-level access (#1437).
const foldable = computed(() => long.value && !gate.value.request && !runsAsApprover.value)
const folded = ref(true)
const outcome = computed(() => gateOutcome(props.item))
// Who it is waiting on, for a viewer who cannot decide it — and only while it waits.
const waiting = computed(() => (
  !outcome.value && props.item.status === 'pending' && gate.value.can_decide !== true
    ? (gate.value.waiting_on?.length ? gate.value.waiting_on.join(', ') + standInNote(props.item) : '')
      || (waitsForNobody(props.item) ? 'nobody, until a primary person is assigned' : '')
      || kindOptionLabel(gate.value.waiting_role?.value, gate.value.waiting_role?.label) || ''
    : ''
))

const deciding = computed(() => (
  !outcome.value && props.item.status === 'pending' && gate.value.can_decide === true
))

// trinity#3708: an execution page is an operator route. A Workspace-only
// member is sent back to the Workspace and an external client has no platform
// account, so the run links are drawn only for a known role that can open them.
const authStore = useAuthStore()
const canOpenRuns = computed(() => {
  const role = authStore.user?.role
  return !!role && !isWorkspaceOnlyRole(role)
})

const runPath = (agent, executionId) =>
  `/agents/${encodeURIComponent(agent)}/executions/${encodeURIComponent(executionId)}`
</script>
