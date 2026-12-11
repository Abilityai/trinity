<template>
  <div
    class="bg-gray-50 dark:bg-gray-900"
    :class="isBoundedTab ? 'min-h-dvh flex flex-col' : 'min-h-screen'"
  >
    <!--
      #3451: on the four list tabs the page is the window. The list takes the
      height the header, tabs and panel chrome leave and scrolls inside its own
      BoundedRegion (design-system p28); below the region's 20rem floor the page
      scrolls by the shortfall only. Every link from here down to the region is
      a flex column growing from a 0px basis — see BoundedRegion for why
      `flex-1` regrows the page. Health and Reports keep the plain page
      (AgentDetail's FULLSCREEN_TABS is the precedent for a per-tab layout).
    -->
    <NavBar />

    <!--
      Operations (#1109) — the single fleet-operations surface. Absorbs the
      former standalone Health (/monitoring) and Executions (/executions)
      pages as tabs alongside the existing Operating Room tabs. Container is
      max-w-7xl so the wide Health grid / Executions table breathe; the
      narrow operator card-feed tabs re-constrain themselves to max-w-3xl.
    -->
    <main
      class="max-w-7xl mx-auto py-6 px-4 sm:px-6"
      :class="{ 'w-full grow basis-0 flex flex-col': isBoundedTab }"
    >
      <!-- Page Header -->
      <div class="mb-6">
        <h1 class="text-2xl font-bold text-gray-900 dark:text-white">Operations</h1>
        <p class="mt-1 text-sm text-gray-500 dark:text-gray-400" data-testid="ops-subtitle">
          {{ subtitle }}
        </p>
        <!-- #2915: the visible escalation — counts from the list response, never
             a queue item about queue items. -->
        <p
          v-if="honestyCounts"
          class="mt-1 text-xs text-status-urgent-700 dark:text-status-urgent-300"
          data-testid="ops-honesty-counts"
        >{{ honestyCounts }}</p>
      </div>

      <!-- OPS-001-LINK: `?item=<id>` is the item's own page — that one item and
           its answer controls, no tab strip and no list to search. -->
      <section
        v-if="focusId"
        class="max-w-3xl mx-auto w-full"
        aria-label="Queue item"
        data-testid="ops-focus"
      >
        <div class="mb-4">
          <button
            type="button"
            class="inline-flex items-center gap-1 text-sm font-medium text-action-primary-600 dark:text-action-primary-400 hover:text-action-primary-700 dark:hover:text-action-primary-300 rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
            data-testid="ops-focus-all"
            @click="showAllItems"
          >
            <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 19l-7-7 7-7" />
            </svg>
            All items
          </button>
        </div>

        <!-- A refused answer (someone else answered first, the item ended): the
             Needs Response banner is not rendered here, so the page says it. -->
        <p
          v-if="operatorQueueStore.error && (focusView === 'open' || focusView === 'ended')"
          role="alert"
          class="mb-3 text-sm text-status-danger-700 dark:text-status-danger-400"
          data-testid="ops-focus-error"
        >{{ operatorQueueStore.error }}</p>

        <!-- No data yet: the card's own footprint (p4), never "not found". -->
        <BaseCard v-if="focusView === 'waiting'">
          <SkeletonLoader variant="rows" :count="3" height="0.875rem" />
          <span class="sr-only">Opening the item…</span>
        </BaseCard>

        <LoadFailed
          v-else-if="focusView === 'failed'"
          title="Couldn't load this item"
          message="Check your connection and try again."
          :detail="operatorQueueStore.focusError"
          @retry="loadFocus"
        />

        <BaseCard v-else-if="focusView === 'missing'">
          <p
            role="status"
            class="text-sm text-status-warning-700 dark:text-status-warning-400"
            data-testid="ops-focus-missing"
          >This item can't be found. It may have been removed, or it isn't yours to answer.</p>
        </BaseCard>

        <QueueCard v-else-if="focusView === 'open'" :item="focusRow" pinned />

        <template v-else-if="focusView === 'ended'">
          <p
            role="status"
            class="mb-3 text-sm text-status-info-700 dark:text-status-info-400"
            data-testid="ops-deeplink-note"
          >This item has already ended. Its outcome is below.</p>
          <ResolvedCard :item="focusRow" />
        </template>
      </section>

      <template v-else>
      <!-- Tabs (#1109, #1925). OverflowTabs measures and collapses what does
           not fit into a counted "More" menu; the hand-rolled strip this
           replaces was `overflow-x-auto` with no scrollbar affordance, so a
           narrow viewport hid tabs with no signal that more existed.

           `:model-value` + `@update:modelValue` rather than `v-model`:
           `switchTab` also does the `router.replace` that keeps `?tab=` in
           step, and v-model would assign `activeTab` and skip it. -->
      <div class="flex items-center gap-1 mb-6 border-b border-gray-200 dark:border-gray-700">
        <div class="min-w-0 flex-1">
          <OverflowTabs
            :tabs="visibleTabs"
            :model-value="activeTab"
            @update:modelValue="switchTab"
          />
        </div>

        <!-- Spacer + Clear All / Refresh buttons (operator tabs only —
             Health/Executions panels carry their own refresh controls) -->
        <div class="ml-auto flex items-center gap-1 pb-1">
          <!-- #2915: one-click cancel of items the agent closed on its side. Goes
               through the same ConfirmDialog as Clear All (#1924, p19). -->
          <button
            v-if="activeTab === 'needs-response' && closedByFilerIds.length > 0"
            @click="askCancelClosed"
            :disabled="clearing"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-status-urgent-700 dark:text-status-urgent-300 hover:text-status-urgent-800 dark:hover:text-status-urgent-200 rounded-md hover:bg-status-urgent-50 dark:hover:bg-status-urgent-900/20 transition-colors disabled:opacity-50 whitespace-nowrap"
            data-testid="ops-cancel-closed"
          >
            Cancel {{ closedByFilerIds.length }} closed by {{ closedByFilerIds.length === 1 ? 'the agent' : 'agents' }}
          </button>
          <!-- Clear All (#1017) — hidden when the active tab has nothing to clear -->
          <button
            v-if="isOperatorTab && clearableCount > 0"
            @click="clearMode = 'all'; showClearConfirm = true"
            :disabled="clearing"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-status-danger-600 dark:text-status-danger-400 hover:text-status-danger-700 dark:hover:text-status-danger-300 rounded-md hover:bg-status-danger-50 dark:hover:bg-status-danger-900/20 transition-colors disabled:opacity-50 whitespace-nowrap"
            data-testid="ops-clear-all"
          >
            <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16" />
            </svg>
            Clear All
          </button>
          <button
            v-if="isOperatorTab"
            @click="refresh"
            :disabled="operatorQueueStore.loading"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-gray-500 dark:text-gray-400 hover:text-gray-700 dark:hover:text-gray-300 rounded-md hover:bg-gray-100 dark:hover:bg-gray-800 transition-colors disabled:opacity-50"
            title="Refresh"
          >
            <svg
              class="w-3.5 h-3.5"
              :class="{ 'animate-spin': operatorQueueStore.loading }"
              fill="none" stroke="currentColor" viewBox="0 0 24 24"
            >
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
            </svg>
            Refresh
          </button>
        </div>
      </div>

      <!-- Needs Response Tab (narrow card feed) -->
      <div v-if="activeTab === 'needs-response'" class="max-w-3xl mx-auto w-full grow basis-0 flex flex-col">
        <!-- Failed REFRESH (#1926) — the 5s poll stopped landing. The cards
             below are real but stale, and an operator reading a queue must
             know that; blanking them would be worse. Above the region, so it
             stays in view however deep the operator has scrolled. -->
        <InlineError
          v-if="queueRefreshFailed"
          class="mb-3"
          message="Couldn't refresh the queue — showing the last items that loaded."
          :detail="staleQueueError"
          retryable
          @retry="operatorQueueStore.fetchItems"
          @dismiss="dismissStaleQueue"
        />

        <!-- #3451: the region wraps the whole state chain, so a poll that keeps
             the feed keeps this node and the operator's place in it. The inset
             leaves room for an expanded card's ring and shadow. -->
        <BoundedRegion label="Items that need a response" data-testid="ops-list-region" class="-mx-1 px-1 py-1">
          <!-- Loading state (#1926) — before the first poll returns we do NOT
               know the queue is empty; claiming "All caught up" is optimistic
               success (principle 15). -->
          <div v-if="queueFirstLoad" class="text-center py-16" aria-busy="true">
            <!-- #1921: card-shaped placeholders in the list's own footprint. The
                 centred 16-unit circle was a different shape and size from the
                 queue cards it became, so the page jumped when items landed. The
                 #1926 point this block exists for is unchanged: before the first
                 poll returns we do NOT claim "All caught up". -->
            <div class="space-y-3 text-left">
              <div
                v-for="n in 3"
                :key="n"
                class="rounded-lg border border-gray-200 dark:border-gray-700 p-4 space-y-3 animate-pulse motion-reduce:animate-none"
              >
                <div class="h-4 w-1/3 rounded bg-gray-200 dark:bg-gray-800"></div>
                <div class="h-3 w-5/6 rounded bg-gray-100 dark:bg-gray-800/60"></div>
                <div class="h-3 w-2/3 rounded bg-gray-100 dark:bg-gray-800/60"></div>
              </div>
            </div>
            <span class="sr-only">Checking the queue…</span>
          </div>

          <!-- Failed state (#1926) -->
          <LoadFailed
            v-else-if="queueLoadFailed"
            title="Couldn't load the queue"
            message="We can't tell whether your agents need you. Check your connection and try again."
            :detail="operatorQueueStore.error"
            :retrying="operatorQueueStore.loading"
            @retry="operatorQueueStore.fetchItems"
          />

          <!-- Empty state — a fetch succeeded and returned zero -->
          <div v-else-if="operatorQueueStore.openItems.length === 0" class="text-center py-16">
            <div class="inline-flex items-center justify-center w-16 h-16 rounded-full bg-status-success-100 dark:bg-status-success-900/20 mb-4">
              <svg class="w-8 h-8 text-status-success-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
              </svg>
            </div>
            <h3 class="text-lg font-medium text-gray-900 dark:text-white">All caught up</h3>
            <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">Your agents are working independently. Nice.</p>
          </div>

          <!-- Card feed -->
          <div v-else class="space-y-3">
            <QueueCard
              v-for="item in operatorQueueStore.openItems"
              :key="item.id"
              :item="item"
            />
          </div>
        </BoundedRegion>
      </div>

      <!-- Notifications Tab (narrow card feed) -->
      <div v-if="activeTab === 'notifications'" class="max-w-3xl mx-auto w-full grow basis-0 flex flex-col">
        <NotificationsPanel />
      </div>

      <!-- Health Tab (admin-only — fleet monitoring) -->
      <div v-if="activeTab === 'health' && isAdmin">
        <MonitoringPanel />
      </div>

      <!-- Executions Tab (fleet execution list) -->
      <div v-if="activeTab === 'executions'" class="grow basis-0 flex flex-col">
        <ExecutionsPanel />
      </div>

      <!-- Reports Tab (#918) -->
      <div v-if="activeTab === 'reports'">
        <ReportsPanelFleet />
      </div>

      <!-- Resolved Items Tab (narrow card feed) -->
      <div v-if="activeTab === 'resolved'" class="max-w-3xl mx-auto w-full grow basis-0 flex flex-col">
        <BoundedRegion label="Resolved items" data-testid="ops-list-region" class="-mx-1 px-1 py-1">
          <div v-if="queueFirstLoad" class="text-center py-16" aria-busy="true">
            <p class="text-sm text-gray-500 dark:text-gray-400">Loading resolved items…</p>
          </div>

          <LoadFailed
            v-else-if="queueLoadFailed"
            title="Couldn't load resolved items"
            message="The queue didn't load. Check your connection and try again."
            :detail="operatorQueueStore.error"
            :retrying="operatorQueueStore.loading"
            @retry="operatorQueueStore.fetchItems"
          />

          <div v-else-if="operatorQueueStore.resolvedItems.length === 0" class="text-center py-16">
            <p class="text-sm text-gray-500 dark:text-gray-400">No resolved items yet</p>
          </div>

          <div v-else class="space-y-2">
            <ResolvedCard
              v-for="item in operatorQueueStore.resolvedItems"
              :key="item.id"
              :item="item"
            />
          </div>
        </BoundedRegion>
      </div>
      </template>
    </main>

    <!-- Clear All confirmation (#1017) -->
    <ConfirmDialog
      :visible="showClearConfirm"
      :title="clearConfirmTitle"
      :message="clearConfirmMessage"
      confirm-text="Clear All"
      variant="danger"
      @confirm="confirmClearAll"
      @cancel="showClearConfirm = false"
      @update:visible="showClearConfirm = $event"
    />
  </div>
</template>

<script setup>
import OverflowTabs from '../components/OverflowTabs.vue'
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import NavBar from '../components/NavBar.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import QueueCard from '../components/operator/QueueCard.vue'
import ResolvedCard from '../components/operator/ResolvedCard.vue'
import NotificationsPanel from '../components/operator/NotificationsPanel.vue'
import MonitoringPanel from '../components/MonitoringPanel.vue'
import ExecutionsPanel from '../components/ExecutionsPanel.vue'
import ReportsPanelFleet from '../components/ReportsPanelFleet.vue'
import LoadFailed from '../components/LoadFailed.vue'
import InlineError from '../components/InlineError.vue'
import BoundedRegion from '../components/BoundedRegion.vue'
import BaseCard from '../components/base/BaseCard.vue'
import SkeletonLoader from '../components/SkeletonLoader.vue'
import { useOperatorQueueStore } from '../stores/operatorQueue'
import { useNotificationsStore } from '../stores/notifications'
import { useAgentsStore } from '../stores/agents'
import { useAuthStore } from '../stores/auth'
import { pendingResponsesPhrase, resolvedPhrase } from '../utils/operatorQueueRead'

const route = useRoute()
const router = useRouter()
const operatorQueueStore = useOperatorQueueStore()
const notificationsStore = useNotificationsStore()
const agentsStore = useAgentsStore()
const authStore = useAuthStore()

const isAdmin = computed(() => authStore.role === 'admin')

// OPS-001-LINK: the item this page was opened on, if any (see focusRow below).
const focusId = computed(() => (typeof route.query.item === 'string' ? route.query.item : ''))

// #1926 — the loading / failed / empty triad for the operator-queue tabs.
// `hasLoaded` flips only on a SUCCEEDED fetch, so an empty list before the
// first poll returns reads as loading, and a failed first poll reads as failed
// (it used to read as "All caught up" — optimistic success).
// A background poll failing after a good load keeps the stale list visible
// rather than blanking the surface (principle 13: refresh is invisible).
const queueFirstLoad = computed(
  () => !operatorQueueStore.hasLoaded && !operatorQueueStore.error
)
const queueLoadFailed = computed(
  () => !operatorQueueStore.hasLoaded && !!operatorQueueStore.error
)
// We have items, but the newest poll failed — the feed is stale, not wrong.
// #3451: stale until a read SUCCEEDS. `loadList` clears `error` as each read
// starts, so a banner gated on `error` alone went away for every in-flight poll
// during an outage and came back when it failed — and above the bounded list
// each blink moved the feed. Only a read landing clean clears it: a write's
// prologue (`bulkCancel`, `clearResolved`) also clears `error`, re-reading nothing.
const staleQueueError = ref(operatorQueueStore.error || null)
watch(() => operatorQueueStore.error, (error) => {
  if (error) staleQueueError.value = error
})
watch(() => operatorQueueStore.loading, (loading, wasLoading) => {
  if (wasLoading && !loading && !operatorQueueStore.error) staleQueueError.value = null
})
const queueRefreshFailed = computed(
  () => operatorQueueStore.hasLoaded && !!staleQueueError.value
)
function dismissStaleQueue() {
  operatorQueueStore.error = null
  staleQueueError.value = null
}

// Health is admin-only; non-admins must not reach it even via deep link.
const VALID_TABS = ['needs-response', 'notifications', 'health', 'executions', 'reports', 'resolved']
const OPERATOR_TABS = ['needs-response', 'notifications', 'resolved']

function resolveTab(q) {
  // A non-admin landing on ?tab=health (e.g. the /monitoring redirect) is
  // bounced to the default tab rather than shown an empty Health surface.
  if (q === 'health' && !isAdmin.value) return 'needs-response'
  return VALID_TABS.includes(q) ? q : 'needs-response'
}

const activeTab = ref(resolveTab(route.query.tab))

const isOperatorTab = computed(() => OPERATOR_TABS.includes(activeTab.value))

// #3451: the tabs whose list scrolls inside the window (see the template's root).
const BOUNDED_TABS = ['needs-response', 'notifications', 'executions', 'resolved']
const isBoundedTab = computed(() => !focusId.value && BOUNDED_TABS.includes(activeTab.value))

const FOCUS_SUBTITLES = {
  open: 'Needs your response',
  ended: 'This item has ended',
  missing: 'Item not found',
  failed: "Couldn't load this item",
  waiting: 'Opening the item…',
}

const subtitle = computed(() => {
  if (focusId.value) return FOCUS_SUBTITLES[focusView.value]
  if (activeTab.value === 'health') {
    return 'Fleet-wide health status and alerts'
  }
  if (activeTab.value === 'executions') {
    return 'All task runs across your fleet'
  }
  // #3302: the Resolved list is a window; its subtitle states the total
  // (design-system principle 28).
  if (activeTab.value === 'resolved') {
    const line = resolvedPhrase({
      total: operatorQueueStore.resolvedTotal,
      shown: operatorQueueStore.resolvedItems.length,
    })
    if (line) return line
  }

  const queueCount = operatorQueueStore.pendingCount
  const notifCount = notificationsStore.pendingCount
  const total = queueCount + notifCount

  if (total === 0) {
    return 'All clear — your agents are working independently'
  }

  const parts = []
  if (queueCount > 0) {
    parts.push(pendingResponsesPhrase({
      count: queueCount,
      shown: operatorQueueStore.openItems.length,
      complete: operatorQueueStore.pendingComplete,
      exact: operatorQueueStore.pendingCountExact,
    }))
  }
  if (notifCount > 0) parts.push(`${notifCount} ${notifCount === 1 ? 'notification' : 'notifications'}`)
  return parts.join(', ')
})

// #1925: the tab set, as data. Health stays admin-gated exactly as the old
// strip's `v-if="isAdmin"` did — the panel render below is independently gated
// too, so a non-admin deep-linking ?tab=health still never mounts it.
// Badges are the live pending counts; OverflowTabs measures them, so a count
// appearing does not make the strip overflow one tab too late.
const visibleTabs = computed(() => [
  { id: 'needs-response', label: 'Needs Response', badge: operatorQueueStore.pendingCount || undefined },
  { id: 'notifications', label: 'Notifications', badge: notificationsStore.pendingCount || undefined },
  ...(isAdmin.value ? [{ id: 'health', label: 'Health' }] : []),
  { id: 'executions', label: 'Executions' },
  { id: 'reports', label: 'Reports' },
  { id: 'resolved', label: 'Resolved' },
])

function switchTab(tab) {
  activeTab.value = tab
  router.replace({ query: { ...route.query, tab } })
}

function refresh() {
  operatorQueueStore.fetchItems()
  notificationsStore.fetchPendingCount()
}

// --- Clear All (#1017) ---
const showClearConfirm = ref(false)
const clearing = ref(false)
// #2915: 'all' = the tab's Clear All; 'closed' = only the pending rows whose
// agent closed them on its side (sync_state closed_by_filer).
const clearMode = ref('all')
const closedByFilerIds = computed(() =>
  operatorQueueStore.openItems.filter(i => i.sync_state === 'closed_by_filer').map(i => i.id)
)
const honestyCounts = computed(() => {
  if (focusId.value) return ''
  if (activeTab.value !== 'needs-response' && activeTab.value !== 'resolved') return ''
  const u = operatorQueueStore.undeliveredCount
  const c = operatorQueueStore.closedByFilerCount
  const parts = []
  if (u > 0) parts.push(`${u} ${u === 1 ? 'item' : 'items'} whose answer or cancellation did not reach the agent`)
  if (c > 0) parts.push(`${c} ${c === 1 ? 'item' : 'items'} closed by the agent, still shown here`)
  return parts.join(' · ')
})
function askCancelClosed() {
  clearMode.value = 'closed'
  showClearConfirm.value = true
}

// What the active tab can clear. For notifications this is only a visibility
// heuristic (pendingCount from the badge poll is effectively 0/1 — #1143 —
// so we also count loaded non-dismissed rows); the dismiss-all endpoint
// itself clears pending + acknowledged beyond the loaded page.
const clearableCount = computed(() => {
  if (activeTab.value === 'needs-response') return operatorQueueStore.openItems.length
  if (activeTab.value === 'resolved') return operatorQueueStore.resolvedItems.length
  if (activeTab.value === 'notifications') {
    const loadedNonDismissed = notificationsStore.notifications
      .filter(n => n.status !== 'dismissed').length
    return Math.max(notificationsStore.pendingCount, loadedNonDismissed)
  }
  return 0
})

const clearConfirmTitle = computed(() => {
  if (clearMode.value === 'closed') return 'Cancel the items the agents closed?'
  if (activeTab.value === 'needs-response') return 'Cancel all pending items?'
  if (activeTab.value === 'notifications') return 'Dismiss all notifications?'
  return 'Clear resolved items?'
})

const clearConfirmMessage = computed(() => {
  if (clearMode.value === 'closed') {
    const k = closedByFilerIds.value.length
    return `This cancels ${k} pending ${k === 1 ? 'item' : 'items'} whose agent already closed ${k === 1 ? 'it' : 'them'} on its side. Nothing is sent to the agents; the items move to Resolved as cancelled. This affects all operators of these agents.`
  }
  const n = clearableCount.value
  if (activeTab.value === 'needs-response') {
    // trinity-enterprise#611: only what the platform actually delivers — the
    // file flip reaches an agent's queue file while it runs (and when it next
    // starts), and only agents set to wake on their asks' endings get a turn.
    return `This cancels ${n} pending ${n === 1 ? 'item' : 'items'} shown here. Each agent's queue file is marked cancelled — it reads that on its next turn — and running agents set to wake when their asks end are woken now, one turn per agent, billed to you. This affects all operators of these agents.`
  }
  if (activeTab.value === 'notifications') {
    return 'This dismisses every non-dismissed notification from your accessible agents — including any not shown by the current filters — for all operators of these agents.'
  }
  return `This permanently deletes ${n === 1 ? 'this resolved item' : 'the resolved items'} for all operators of these agents. Items still awaiting agent confirmation are kept.`
})

async function confirmClearAll() {
  showClearConfirm.value = false
  clearing.value = true
  try {
    if (clearMode.value === 'closed') {
      await operatorQueueStore.bulkCancel(closedByFilerIds.value)
    } else if (activeTab.value === 'needs-response') {
      const ids = operatorQueueStore.openItems.map(i => i.id)
      await operatorQueueStore.bulkCancel(ids)
    } else if (activeTab.value === 'notifications') {
      await notificationsStore.dismissAll()
    } else if (activeTab.value === 'resolved') {
      await operatorQueueStore.clearResolved()
    }
  } catch (err) {
    // Store actions set their own error state; nothing else to do here.
    console.error('Clear All failed:', err)
  } finally {
    clearing.value = false
    clearMode.value = 'all'
  }
}

// If the role resolves asynchronously after mount and confirms non-admin,
// bounce off the Health tab. (For admins deep-linking ?tab=health this
// re-selects health once isAdmin flips true.)
watch(isAdmin, (admin) => {
  if (!admin && activeTab.value === 'health') {
    switchTab('needs-response')
  } else if (admin && route.query.tab === 'health' && activeTab.value !== 'health') {
    activeTab.value = 'health'
  }
})

onMounted(() => {
  // Operator-queue polling runs at the container level (drives both the
  // Needs Response / Resolved feeds and the NavBar Operations badge).
  operatorQueueStore.startPolling(10000)
  // Ensure agent data (including avatars) is available for QueueCard/ResolvedCard
  // and the Executions agent filter. Single fetch here dedupes the panels'
  // own length-guarded fetches.
  if (agentsStore.agents.length === 0) {
    agentsStore.fetchAgents()
  }
})

onUnmounted(() => {
  operatorQueueStore.stopPolling()
})

// #1927: auto-expand is a STORE rule (`maybeAutoExpand` — once per armed
// episode, disarmed by any human toggle, re-armed when the queue drains), so a
// poll delta or WS arrival can never re-expand a card the operator collapsed
// (principle 5: updates preserve expansion). Evaluated immediately so a revisit
// with a warm store still lands expanded, and on every open-set change so a
// 0→N arrival does too. Keyed on the open SET (the computed re-evaluates to a
// new array whenever items change), not its length — an answered item replaced
// by a new one keeps the length and must still be evaluated. The old watcher
// fired `toggleExpand` on EVERY length delta.
watch(() => operatorQueueStore.openItems, () => {
  operatorQueueStore.maybeAutoExpand()
}, { immediate: true })

// OPS-001-LINK: `?item=<id>` (the link in a chat card, an email, a report, or
// an ask's `web_url`) is that item's own page. The list's row wins while it
// holds one (polls keep it fresh, an answer flips it in place); otherwise the
// item is read by id, so an item outside the loaded window still opens.
function focusViewOf(row, state) {
  if (row) return row.status === 'pending' ? 'open' : 'ended'
  if (state === 'missing' || state === 'failed') return state
  return 'waiting'
}

const focusRow = computed(() => {
  const id = focusId.value
  if (!id) return null
  return operatorQueueStore.items.find(i => i.id === id)
    || (operatorQueueStore.focusedItem?.id === id ? operatorQueueStore.focusedItem : null)
})
const focusView = computed(() => focusViewOf(focusRow.value, operatorQueueStore.focusState))

function loadFocus() {
  if (focusId.value) operatorQueueStore.loadItem(focusId.value)
}

watch(focusId, (id) => {
  operatorQueueStore.error = null
  if (id) loadFocus()
  else operatorQueueStore.clearFocus()
}, { immediate: true })

function showAllItems() {
  activeTab.value = 'needs-response'
  router.push({ query: { tab: 'needs-response' } })
}
</script>
