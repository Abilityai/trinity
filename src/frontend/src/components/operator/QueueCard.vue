<template>
  <div data-analytics-block
    class="bg-white dark:bg-gray-800 rounded-xl border transition-all duration-200"
    data-testid="queue-card"
    :aria-expanded="isExpanded"
    :class="isExpanded
      ? 'border-blue-300 dark:border-blue-600 shadow-lg ring-1 ring-blue-100 dark:ring-blue-900/50'
      : 'border-gray-200 dark:border-gray-700 shadow-sm hover:shadow-md hover:border-gray-300 dark:hover:border-gray-600 cursor-pointer'"
    @click="!isExpanded && store.toggleExpand(item.id)"
  >
    <!-- Card Header — always visible -->
    <div class="p-4">
      <div class="flex items-start gap-3">
        <!-- Agent Avatar -->
        <AgentAvatar :name="item.agent_name" :avatar-url="agentAvatarUrl" size="lg" />

        <!-- Main content -->
        <div class="flex-1 min-w-0">
          <!-- Agent name + time -->
          <div class="flex items-center gap-2 mb-0.5">
            <span
              class="text-sm font-semibold text-gray-900 dark:text-white"
              :title="agentNameTooltip(agentsStore.agentRefForSlug(item.agent_name))"
            >{{ item.agent_name }}</span>
            <span class="text-xs text-gray-500 dark:text-gray-400">&middot;</span>
            <span class="text-xs text-gray-400 dark:text-gray-400">{{ timeAgo(item.created_at) }}</span>
          </div>

          <!-- Title -->
          <h3 class="text-base text-gray-900 dark:text-white leading-snug">
            <AskMarkdown :text="item.title" inline data-testid="queue-card-title" />
          </h3>
          <!-- #3246: a platform alert is one row per condition, updated in place
               by each reading — "seen N times · last seen …" so it does not read
               as a fresh alert (utils/operatorQueue.js::queueSeenLine). -->
          <p v-if="seenLine" class="mt-0.5 text-xs opacity-75" data-testid="queue-seen-line">{{ seenLine }}</p>

          <!-- Type + priority pills (subtle) -->
          <div class="flex items-center gap-2 mt-1.5">
            <span class="text-xs px-2 py-0.5 rounded-full" :class="typePill(item.type)">
              {{ queueTypeLabel(item.type) }}
            </span>
            <!-- #2915: what the platform last established about the agent's own
                 copy — ONE rule (utils/operatorQueue.js::queueSyncBadge), a
                 primitive, silent when there is nothing to say. -->
            <BaseBadge
              v-if="syncBadge"
              :variant="syncBadge.variant"
              dot
              :title="syncBadge.title"
              data-testid="queue-sync-badge"
            >{{ syncBadge.label }}</BaseBadge>
            <!-- trinity-enterprise#611 (#627 AC6): a re-ask and the expired ask it
                 re-raises name each other — one rule
                 (utils/operatorQueue.js::queueReaskBadges), one fact per badge. #3247:
               a replaced ask and its successor name each other the same way. -->
            <BaseBadge
              v-for="b in reaskBadges"
              :key="b.key"
              :title="b.title"
              :data-testid="`queue-${b.key}`"
            >{{ b.prefix }} <span v-if="b.id" class="min-w-0 max-w-[12rem] truncate font-mono" :title="b.id" data-testid="queue-reask-id">{{ b.id }}</span></BaseBadge>
            <span
              v-if="item.priority === 'critical' || item.priority === 'high'"
              class="text-xs px-2 py-0.5 rounded-full"
              :class="priorityPill(item.priority)"
            >
              {{ item.priority }}
            </span>
          </div>
        </div>

        <!-- Expand/collapse toggle -->
        <button
          v-if="isExpanded"
          @click.stop="store.toggleExpand(item.id)"
          class="flex-shrink-0 p-1 text-gray-500 dark:text-gray-400 hover:text-gray-600 dark:hover:text-gray-300 rounded"
          aria-label="Collapse"
        >
          <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
          </svg>
        </button>
      </div>
    </div>

    <!-- Expanded Content -->
    <div v-if="isExpanded" class="border-t border-gray-100 dark:border-gray-700">
      <!-- Question body -->
      <div v-if="!isGateCard(item)" class="px-4 pt-3 pb-4">
        <AskMarkdown :text="item.question" class="text-gray-700 dark:text-gray-300" data-testid="queue-card-question" />
      </div>

      <!-- trinity-enterprise#611: the exact action this approval would run, always
           shown — it is what the operator is deciding, unlike `context` below. -->
      <!-- trinity-enterprise#755: a gated-skill approval has its own card. -->
      <GatedSkillRequest v-if="isGateCard(item)" :item="item" class="px-4 pt-3 pb-4" />
      <QueueProposal v-else-if="item.proposal" :proposal="item.proposal" :uncapped="runLifts" class="px-4 pb-4" />

      <!-- trinity-enterprise#1437: what THIS answer will do — run the proposed
           action with owner-level access, or not — said before the answer. -->
      <p
        v-if="runNotice"
        class="mx-4 mb-4 rounded-lg bg-status-info-50 dark:bg-status-info-900/20 px-3 py-2 text-sm text-status-info-700 dark:text-status-info-300"
        data-testid="queue-approval-run"
      >{{ runNotice }}</p>

      <!-- trinity-enterprise#1749: the answer this person may not give, and why. -->
      <p
        v-if="withheld"
        class="mx-4 mb-4 rounded-lg bg-status-info-50 dark:bg-status-info-900/20 px-3 py-2 text-sm text-status-info-700 dark:text-status-info-300"
        data-testid="queue-not-approvable"
      >{{ withheld.text }}</p>

      <!-- trinity-enterprise#980: an approval addressed to someone else — said
           up front, with no controls, rather than learned from a refusal. -->
      <p
        v-if="addressedWaiting"
        class="mx-4 mb-4 rounded-lg bg-status-info-50 dark:bg-status-info-900/20 px-3 py-2 text-sm text-status-info-700 dark:text-status-info-300"
        data-testid="queue-addressed-waiting"
      >
        Waiting on <span class="font-semibold">{{ addressedWaiting }}</span>.
        Only they can decide this, from their Workspace Inbox.
      </p>
      <p
        v-else-if="!item.gate && waitsForNobody(item)"
        class="mx-4 mb-4 rounded-lg bg-status-warning-50 dark:bg-status-warning-900/20 px-3 py-2 text-sm text-status-warning-700 dark:text-status-warning-300"
        data-testid="queue-waits-for-nobody"
      >{{ NOBODY_CAN_ANSWER }}</p>

      <!-- Context (collapsible) -->
      <div v-if="item.context && Object.keys(item.context).length > 0" class="px-4 pb-4">
        <button
          @click.stop="showContext = !showContext"
          class="text-xs text-gray-400 dark:text-gray-400 hover:text-gray-600 dark:hover:text-gray-200 flex items-center gap-1"
        >
          <svg class="w-3.5 h-3.5 transition-transform" :class="showContext ? 'rotate-90' : ''" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
          </svg>
          {{ showContext ? 'Hide' : 'Show' }} details
        </button>
        <div v-if="showContext" class="mt-2 bg-gray-50 dark:bg-gray-900/50 rounded-lg p-3">
          <div v-for="(value, key) in item.context" :key="key" class="flex gap-3 text-xs py-0.5">
            <span class="text-gray-400 dark:text-gray-400 font-mono min-w-[100px]">{{ key }}</span>
            <a
              v-if="webLink(value)"
              :href="webLink(value)"
              target="_blank"
              rel="noopener"
              class="text-blue-600 dark:text-blue-400 hover:underline font-mono"
              @click.stop
            >{{ value }}</a>
            <span v-else class="text-gray-700 dark:text-gray-300 font-mono">{{ value }}</span>
          </div>
        </div>
      </div>

      <!-- #2915: the response was refused because the agent changed or closed
           this item after the card was read. A verb outcome lives beside the
           control (p18); the next Send answers anyway (the store carries the
           acknowledgement). -->
      <div v-if="diverged" class="px-4 pb-3">
        <InlineError :message="store.QUEUE_RESPONSE_DIVERGED" data-testid="queue-diverged-notice" />
      </div>

      <!-- trinity-enterprise#751: a gated-skill approval addressed to someone
           else — refused, nothing recorded. Beside the controls and kept until
           dismissed (p18); the queue's poll never clears it. -->
      <div v-if="notAddressee" class="px-4 pb-3">
        <InlineError
          :message="store.notAddresseeText || store.QUEUE_RESPONSE_NOT_ADDRESSEE"
          data-testid="queue-not-addressee-notice"
          @dismiss="store.notAddresseeItemId = null"
        />
      </div>

      <!-- Response area. trinity-enterprise#755: only a person a gated-skill
           approval is addressed to gets its controls; anyone else reads who it
           is waiting on (the card above). -->
      <div v-if="!readOnly" class="px-4 pb-4">
        <!-- Approval: option buttons -->
        <div v-if="responseKind === 'approval'" class="space-y-3">
          <div class="flex flex-wrap gap-2">
            <button
              v-for="(option, idx) in chips"
              :key="option"
              @click.stop="selectedOption = option"
              class="px-4 py-2 rounded-lg text-sm font-medium border-2 transition-all"
              :class="selectedOption === option ? optionClass(idx) : CHIP_IDLE_CLASS"
            >
              <AskMarkdown :text="option" inline />
            </button>
            <!-- #3242: the platform's off-menu answer — outside the v-for so it
                 never takes a positional colour; hidden where the sink refuses it. -->
            <button
              v-if="offersSomethingElse"
              data-testid="something-else-chip"
              @click.stop="selectedOption = SOMETHING_ELSE"
              class="px-4 py-2 rounded-lg text-sm font-medium border-2 border-dashed transition-all"
              :class="somethingElseArmed ? optionClass(-1) : CHIP_IDLE_CLASS"
              :aria-pressed="somethingElseArmed"
            >
              {{ SOMETHING_ELSE_LABEL }}
            </button>
          </div>
          <div class="flex gap-2">
            <input
              v-model="responseText"
              type="text"
              maxlength="4000"
              data-testid="approval-note"
              class="flex-1 text-sm rounded-lg border-gray-200 dark:border-gray-600 dark:bg-gray-700 dark:text-white placeholder-gray-400 dark:placeholder-gray-500 focus:ring-blue-500 focus:border-blue-500"
              :placeholder="somethingElseArmed ? 'Instruction — none of the options will be carried out' : (rejecting ? 'Reason (optional) — the requester is told' : 'Add a note (optional)...')"
              :aria-label="somethingElseArmed ? 'Instruction' : (rejecting ? 'Reason' : 'Note')"
              @click.stop
              @keydown.enter.stop="selectedOption && submitApproval()"
            />
            <button
              data-testid="approval-send"
              @click.stop="submitApproval"
              :disabled="!sendBody"
              class="px-5 py-2 rounded-lg text-sm font-medium text-white transition-colors"
              :class="sendBody
                ? 'bg-blue-600 hover:bg-blue-700 dark:bg-blue-500 dark:hover:bg-blue-600'
                : 'bg-gray-200 dark:bg-gray-700 text-gray-500 dark:text-gray-400 cursor-not-allowed'"
            >
              {{ somethingElseArmed ? 'Send instruction' : 'Send' }}
            </button>
          </div>
        </div>

        <!-- Question: freeform answer -->
        <div v-else-if="responseKind === 'question'" class="space-y-2">
          <textarea
            v-model="responseText"
            rows="3"
            class="w-full text-sm rounded-lg border-gray-200 dark:border-gray-600 dark:bg-gray-700 dark:text-white placeholder-gray-400 dark:placeholder-gray-500 focus:ring-blue-500 focus:border-blue-500"
            placeholder="Type your answer..."
            @click.stop
          ></textarea>
          <div class="flex justify-end">
            <button
              @click.stop="submitAnswer"
              :disabled="!responseText.trim()"
              class="px-5 py-2 rounded-lg text-sm font-medium text-white transition-colors"
              :class="responseText.trim()
                ? 'bg-blue-600 hover:bg-blue-700 dark:bg-blue-500 dark:hover:bg-blue-600'
                : 'bg-gray-200 dark:bg-gray-700 text-gray-500 dark:text-gray-400 cursor-not-allowed'"
            >
              Send Answer
            </button>
          </div>
        </div>

        <!-- trinity-enterprise#1066: a credential ask has no respond box here —
             the value is typed into the masked field in the person's
             Workspace, and the backend refuses any other answer. -->
        <p v-else-if="responseKind === 'credential'" class="text-xs" data-testid="queue-credential-notice">
          Answered in the person's Workspace, through the secret field. It can't be answered from here.
        </p>

        <!-- Alert: acknowledge -->
        <div v-else class="flex justify-end">
          <button
            @click.stop="store.acknowledgeItem(item.id)"
            class="px-5 py-2 rounded-lg text-sm font-medium text-gray-700 dark:text-gray-200 bg-gray-100 dark:bg-gray-700 hover:bg-gray-200 dark:hover:bg-gray-600 transition-colors"
          >
            Got it
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import AskMarkdown from './AskMarkdown.vue'
import { useOperatorQueueStore } from '../../stores/operatorQueue'
import { useAgentsStore } from '../../stores/agents'
import { agentNameTooltip } from '../../utils/agentName'
import { webLink } from '../../utils/webLink'
import {
  queueTypeLabel, queueResponseKind, queueSyncBadge, queueReaskBadges, queueSeenLine,
  SOMETHING_ELSE, SOMETHING_ELSE_LABEL, offeredChips, decidedByOptions, buildQueueResponse,
  approvalRunNotice, notApprovable, answerableChips,
} from '../../utils/operatorQueue'
import AgentAvatar from '../AgentAvatar.vue'
import BaseBadge from '../base/BaseBadge.vue'
import InlineError from '../InlineError.vue'
import QueueProposal from './QueueProposal.vue'
import GatedSkillRequest from './GatedSkillRequest.vue'
import { isGateCard, gateReadOnly, gateRejecting, addressedReadOnly, addressedWaitingOn, waitsForNobody, NOBODY_CAN_ANSWER } from '../../utils/skillGateCard'

const props = defineProps({
  item: { type: Object, required: true }
})

const store = useOperatorQueueStore()
const agentsStore = useAgentsStore()

// ent#499: the controls come from the ONE shared rule, never a local v-if
// chain. `type` is free TEXT and the platform emits non-protocol types
// (skill_not_found #1410, workspace_problem_report ent#499); the hardcoded
// chain rendered NO control for those, so they could not be closed from the
// queue at all — and a budgeted alert type whose items cannot be closed jams
// its own pending cap permanently.
const responseKind = computed(() => queueResponseKind(props.item))
// #2915: sync/delivery/aging badge and the refused-response notice.
const syncBadge = computed(() => queueSyncBadge(props.item))
const seenLine = computed(() => queueSeenLine(props.item))   // #3246
const reaskBadges = computed(() => queueReaskBadges(props.item, store.items))   // trinity-enterprise#611
const diverged = computed(() => store.divergedItemId === props.item.id)
const notAddressee = computed(() => store.notAddresseeItemId === props.item.id)
// trinity-enterprise#1437: the platform's per-viewer `approval_run`.
const runNotice = computed(() => approvalRunNotice(props.item))
const runLifts = computed(() => props.item?.approval_run?.code === 'approver')
// trinity-enterprise#1749: what THIS person may not answer and why (per viewer).
const withheld = computed(() => notApprovable(props.item))

const isExpanded = computed(() => store.expandedItemId === props.item.id)
const agentAvatarUrl = computed(() => {
  const agent = agentsStore.agents.find(a => a.name === props.item.agent_name)
  return agent?.avatar_url || null
})

const selectedOption = ref(null)
const responseText = ref('')
// trinity-enterprise#755 (a skill gate's card) and #980 (any approval addressed to someone else).
const readOnly = computed(() => gateReadOnly(props.item) || addressedReadOnly(props.item))
const addressedWaiting = computed(() => addressedWaitingOn(props.item))
const rejecting = computed(() => gateRejecting(props.item, selectedOption.value))
const showContext = ref(false)

// Reset form when collapsed
watch(isExpanded, (val) => {
  if (!val) {
    selectedOption.value = null
    responseText.value = ''
    showContext.value = false
  }
})

// #3242: the agent's chips, then the platform's "Something else". An explicit
// pick wins; with none, typing alone arms "Something else" (T3) — but Enter
// sends only after an explicit pick, so a note never silently becomes an
// instruction.
const CHIP_IDLE_CLASS = 'border-gray-200 dark:border-gray-600 text-gray-600 dark:text-gray-400 hover:border-gray-300 dark:hover:border-gray-500'
const chips = computed(() => answerableChips(props.item))
const offersSomethingElse = computed(() => !decidedByOptions(props.item))
const decision = computed(() => selectedOption.value
  ?? (offersSomethingElse.value && responseText.value.trim() ? SOMETHING_ELSE : null))
const somethingElseArmed = computed(() => decision.value === SOMETHING_ELSE)
const sendBody = computed(() => buildQueueResponse({ kind: 'approval', option: decision.value, note: responseText.value }))

function submitApproval() {
  const body = sendBody.value
  if (!body) return
  store.respondToItem(props.item.id, body.response, body.response_text ?? '')
}

function submitAnswer() {
  if (!responseText.value.trim()) return
  store.respondToItem(props.item.id, responseText.value.trim(), '')
}

function optionClass(idx) {
  if (idx === 0) return 'border-status-success-500 bg-status-success-50 text-status-success-700 dark:border-status-success-400 dark:bg-status-success-900/20 dark:text-status-success-300'
  if (idx === 1) return 'border-status-danger-500 bg-status-danger-50 text-status-danger-700 dark:border-status-danger-400 dark:bg-status-danger-900/20 dark:text-status-danger-300'
  return 'border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-400 dark:bg-blue-900/20 dark:text-blue-300'
}

function typePill(type) {
  return {
    approval: 'bg-accent-purple-50 text-accent-purple-600 dark:bg-accent-purple-900/20 dark:text-accent-purple-400',
    question: 'bg-blue-50 text-blue-600 dark:bg-blue-900/20 dark:text-blue-400',
    alert: 'bg-state-autonomous-50 text-state-autonomous-600 dark:bg-state-autonomous-900/20 dark:text-state-autonomous-400',
    // #3130: the budgeted flood alarm keeps the alert's pill.
    queue_flood: 'bg-state-autonomous-50 text-state-autonomous-600 dark:bg-state-autonomous-900/20 dark:text-state-autonomous-400'
  }[type] || ''
}

function priorityPill(priority) {
  return {
    critical: 'bg-status-danger-50 text-status-danger-600 dark:bg-status-danger-900/20 dark:text-status-danger-400',
    high: 'bg-status-urgent-50 text-status-urgent-600 dark:bg-status-urgent-900/20 dark:text-status-urgent-400'
  }[priority] || ''
}


function timeAgo(isoString) {
  const now = new Date()
  const then = new Date(isoString)
  const diffMs = now - then
  const diffMin = Math.floor(diffMs / 60000)
  const diffHr = Math.floor(diffMs / 3600000)
  const diffDay = Math.floor(diffMs / 86400000)

  if (diffMin < 1) return 'just now'
  if (diffMin < 60) return `${diffMin}m ago`
  if (diffHr < 24) return `${diffHr}h ago`
  return `${diffDay}d ago`
}

</script>
