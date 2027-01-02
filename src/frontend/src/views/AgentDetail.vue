<template>
  <div :class="['bg-gray-100 dark:bg-gray-900', isFullscreenTab ? 'min-h-dvh flex flex-col sm:h-screen sm:min-h-0 sm:overflow-hidden' : isBoundedTab ? 'min-h-dvh flex flex-col' : 'min-h-screen']">
    <NavBar />

    <!-- #954: w-full keeps <main> at its max width in BOTH layout modes. Without it,
         the fullscreen (Chat) mode makes the root a flex column, and `mx-auto`'s auto
         inline margins override align-items:stretch on the flex item — collapsing
         <main> to content width and shifting/narrowing the whole card on tab switch. -->
    <main :class="['w-full max-w-[1400px] mx-auto py-2 sm:px-6 lg:px-8', tabLayoutClass]">
      <div :class="['px-4 sm:px-0 py-2', tabLayoutClass]">
        <!-- Only while there is nothing on screen yet. On an in-app agent
             switch the page is KeepAlive-cached and the previous agent stays
             rendered until the new one lands (ent#955: ~100ms); a spinner
             stacked above it pushed the whole header down 112px for that beat
             and back. The switch is stale-while-loading, like a refresh. -->
        <div v-if="loading && !agent" class="text-center py-8">
          <div class="animate-spin rounded-full h-12 w-12 border-b-2 border-action-primary-500 mx-auto"></div>
        </div>

        <!-- Notification Toast.
             #1953: anchored bottom-right, NOT `top-20 right-4`. `top-20` is exactly
             where AgentHeader's row-1 right cluster starts (NavBar h-16 + main py-2 +
             inner py-2 = 80px), so the toast covered the Running toggle and Delete.
             `bottom-24` clears the global HelpChatWidget FAB (bottom-6 + h-14 = 80px),
             which is why this is not the `bottom-4 right-4` used elsewhere.
             #5568: the ground is opaque in both themes, because the message
             floats over the page's own text. -->
        <div v-if="notification"
          :role="notification.type === 'error' ? 'alert' : 'status'"
          :class="[
            'fixed bottom-24 right-6 z-50 px-4 py-3 rounded-lg shadow-lg transition-all duration-300',
            notification.type === 'success' ? 'bg-status-success-100 dark:bg-status-success-900 border border-status-success-400 dark:border-status-success-700 text-status-success-700 dark:text-status-success-300'
              : notification.type === 'info' ? 'bg-status-info-100 dark:bg-status-info-900 border border-status-info-400 dark:border-status-info-700 text-status-info-700 dark:text-status-info-300'
              : notification.type === 'warning' ? 'max-w-md bg-status-warning-100 dark:bg-status-warning-900 border border-status-warning-400 dark:border-status-warning-700 text-status-warning-700 dark:text-status-warning-300'
              : 'bg-status-danger-100 dark:bg-status-danger-900 border border-status-danger-400 dark:border-status-danger-700 text-status-danger-700 dark:text-status-danger-300'
          ]"
        >
          <span>{{ notification.message }}</span>
          <button
            v-if="notification.type === 'error' || notification.type === 'warning'"
            type="button"
            class="ml-3 font-medium opacity-70 hover:opacity-100 focus:outline-none focus:ring-2 focus:ring-status-danger-500/40 rounded"
            aria-label="Dismiss notification"
            @click="dismissNotification"
          >✕</button>
        </div>

        <!-- #1914: agent 404'd. Deliberately does NOT say whether the agent
             exists — the backend's 404 is uniform for missing vs. inaccessible
             (Invariant #8 / #186) and this copy must not undo that. -->
        <div v-if="notFound && !loading" data-testid="agent-not-found" class="max-w-lg mx-auto text-center py-16">
          <svg class="mx-auto h-12 w-12 text-gray-500 dark:text-gray-400" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
            <path stroke-linecap="round" stroke-linejoin="round" d="M9.75 9.75l4.5 4.5m0-4.5l-4.5 4.5M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
          </svg>
          <h2 class="mt-4 text-lg font-semibold text-gray-900 dark:text-gray-100">Agent not found</h2>
          <p class="mt-2 text-sm text-gray-600 dark:text-gray-400">
            <span class="font-mono text-gray-800 dark:text-gray-200">{{ route.params.name }}</span>
            doesn't exist, or you don't have access to it.
          </p>
          <router-link
            to="/"
            class="mt-6 inline-block px-4 py-2 rounded-lg bg-action-primary-600 hover:bg-action-primary-700 text-white text-sm font-medium transition-colors"
          >
            Back to Dashboard
          </router-link>
        </div>

        <div v-if="error && !agent" data-testid="agent-load-error" class="bg-status-danger-100 dark:bg-status-danger-900/50 border border-status-danger-400 dark:border-status-danger-700 text-status-danger-700 dark:text-status-danger-300 px-4 py-3 rounded mb-4 flex items-center justify-between gap-4">
          <span>{{ error }}</span>
          <button
            @click="loadAgent"
            data-testid="agent-load-retry"
            class="shrink-0 px-3 py-1 rounded border border-status-danger-400 dark:border-status-danger-700 text-sm font-medium hover:bg-status-danger-200 dark:hover:bg-status-danger-900 transition-colors"
          >
            Retry
          </button>
        </div>

        <!-- `sm:ml-16` makes room for the header avatar that hangs off the card's
             left edge. Below `sm` the avatar sits inside the card, so the page
             keeps its full width (#3542). -->
        <div v-if="agent" :class="['sm:ml-16', isFullscreenTab ? 'flex-1 flex flex-col sm:min-h-0' : isBoundedTab ? BOUNDED_LINK : '']">
          <!-- Agent Header Component -->
          <AgentHeader
            :agent="agent"
            :action-loading="actionLoading"
            :autonomy-loading="autonomyLoading"
            :description="agentDescription"
            :emotion-avatar-url="emotionAvatarUrl"
            :brain-available="sessionsStore.brainOrbAvailable && hasBrainOrb"
            :git-status="gitStatus"
            :git-changes-count="gitChangesCount"
            :git-behind="gitBehind"
            :tags="agentTags"
            :all-tags="allTags"
            :slot-stats="headerSlotStats"
            :working="headerWorking"
            :has-avatar-prompt="!!avatarIdentityPrompt"
            :read-only-loading="readOnlyLoading"
            :auth-status="authStatus"
            :subscriptions="availableSubscriptions"
            :subscription-changing="subscriptionChanging"
            :agent-stats="agentStats"
            :cpu-history="cpuHistory"
            :memory-history="memoryHistory"
            :resource-limits="resourceLimits"
            :token-stats="tokenStats"
            @toggle="toggleRunning"
            @toggle-autonomy="toggleAutonomy"
            @toggle-read-only="toggleReadOnly"
            @update-tags="updateTags"
            @add-tag="addTag"
            @remove-tag="removeTag"
            @set-label="setAgentLabel"
            @open-avatar-modal="showAvatarModal = true"
            @cycle-emotion="cycleEmotion"
            @change-subscription="changeSubscription"
          />

          <!-- Tabs -->
          <div :class="['bg-white dark:bg-gray-800 shadow dark:shadow-gray-900 rounded-lg', isFullscreenTab ? PHONE_TAB_CARD : isBoundedTab ? BOUNDED_LINK : '']" data-testid="agent-tabs">
            <!-- #1114: tabs overflow into a "More ▾" dropdown instead of horizontal scroll -->
            <!-- trinity-enterprise#887: Settings is pinned at the end of the
                 strip, outside the overflow — the one configuration home is
                 never a "More ▾" item. Same primitive, a one-tab instance. -->
            <div class="flex">
              <div class="flex-1 min-w-0">
                <OverflowTabs :tabs="workingTabs" v-model="activeTab" />
              </div>
              <div v-if="settingsTab.length" class="shrink-0 w-28">
                <OverflowTabs :tabs="settingsTab" v-model="activeTab" />
              </div>
            </div>

            <!-- Overview Tab Content (#1107 — default landing tab) -->
            <div v-if="activeTab === 'overview'" class="p-6 space-y-6">
              <OverviewPanel :agent="agent" @navigate-tab="handleOverviewNavigate" @open-task="handleOpenTask" />
            </div>

            <!-- Brain Tab Content (#60) — settings + launch, not an auto-jump -->
            <div v-if="activeTab === 'brain'" class="p-6">
              <BrainPanel :name="agent.name" :running="agent.status === 'running'" />
            </div>

            <!-- Tasks Tab Content (#1500: fullscreen flex-fill like Chat; padding
                 lives on TasksPanel's scroll root so content scrolls under it) -->
            <div v-if="activeTab === 'tasks'" class="flex-1 min-h-0 flex flex-col overflow-hidden">
              <TasksPanel :agent-name="agent.name" :agent-status="agent.status" :highlight-execution-id="route.query.execution" :initial-message="taskPrefillMessage" :own-rows-only="!agent.can_share" @create-schedule="handleCreateSchedule" />
            </div>

            <!-- Chat Tab Content.
                 ent#358: the Session-mode toggle is gone — continuous
                 conversation lives in the Workspace now, which resumes the same
                 way this surface used to (see the "Continue in Workspace" link
                 below). What stays here is the stateless per-turn chat, which
                 the Workspace does NOT replace.
                 v-show keeps the surface mounted so state/polling survives tab switches. -->
            <div v-show="activeTab === 'chat'" class="flex-1 overflow-hidden flex flex-col">
              <div class="flex items-center justify-end gap-2 px-3 py-1.5 border-b border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-900/40">
                <span class="text-xs text-gray-500 dark:text-gray-400">
                  Each message runs as a new agent session; the last 20 messages are included for context.
                </span>
                <!-- ent#456: opens a new tab, so the agent page you were on is
                     still here when you come back. The ?tab=session REDIRECT
                     below deliberately stays same-tab — it rewrites a navigation
                     already in flight rather than starting one. -->
                <router-link
                  :to="{ path: '/workspace', query: { agent: agent.name } }"
                  target="_blank"
                  rel="noopener"
                  class="text-xs font-medium text-action-primary-600 hover:text-action-primary-700 dark:text-action-primary-400 dark:hover:text-action-primary-300"
                  title="The Workspace keeps one continuous conversation — memory, tool results and reasoning carry across turns."
                >
                  Continue in Workspace →
                </router-link>
              </div>

              <div class="flex-1 overflow-hidden">
                <ChatPanel
                  :agent-name="agent.name"
                  :agent-status="agent.status"
                  :resume-session-id="resumeSessionId"
                  :resume-execution-id="resumeExecutionId"
                />
              </div>
            </div>

            <!-- Dashboard Tab Content -->
            <div v-if="activeTab === 'dashboard'" class="p-6 space-y-8">
              <!-- ent#479: the declared-metric tiles are a SIBLING of the
                   dashboard panel, not an arm inside it. The panel's state
                   machine ends in "Agent Not Running" / "No Dashboard Defined";
                   the tiles are store-backed and answer for a stopped agent
                   with no `dashboard.yaml`, which is precisely the agent this
                   surface exists for. Mounted first so the declared numbers
                   lead. -->
              <!-- trinity-enterprise#1006: an owner sees the tiles with no
                   metrics declared too — the empty state is where they
                   declare the first one. -->
              <DeclaredMetricsTiles
                v-if="hasDeclaredMetrics || canManageMetrics"
                :agent-name="agent.name"
                :can-manage="canManageMetrics"
              />
              <DashboardPanel
                :agent-name="agent.name"
                :agent-status="agent.status"
                :has-declared-metrics="hasDeclaredMetrics"
                :notify="showNotification"
              />
            </div>

            <!-- DEPRECATED: Terminal tab hidden for all users (candidate for removal) -->

            <!-- Logs Tab Content -->
            <div v-if="activeTab === 'logs'">
              <LogsPanel :agent-name="agent.name" :agent-status="agent.status" />
            </div>

            <!-- Nevermined Payments Tab Content -->
            <div v-if="activeTab === 'nevermined'">
              <NeverminedPanel :agent-name="agent.name" :can-edit="agent.can_share" />
              <NeverminedSpendingPanel :agent-name="agent.name" :can-edit="agent.can_share" :agent-status="agent.status" :notify="showNotification" />
            </div>

            <!-- A2A Tab Content (trinity-enterprise#158) -->
            <div v-if="activeTab === 'a2a' && agent.can_share" class="p-6">
              <A2aPanel :agent-name="agent.name" :notify="showNotification" />
            </div>

            <!-- Permissions Tab Content -->
            <div v-if="activeTab === 'permissions' && agent.can_share">
              <PermissionsPanel :agent-name="agent.name" :agent-status="agent.status" />
            </div>

            <!-- Schedules Tab Content -->
            <div v-if="activeTab === 'schedules'" class="p-6">
              <SchedulesPanel
                :agent-name="agent.name"
                :initial-message="schedulePrefillMessage"
                :autonomy-enabled="!!agent.autonomy_enabled"
                :owner-tier="!!agent.can_share"
                @enable-autonomy="toggleAutonomy"
              />
            </div>

            <!-- Reports Tab Content (#918) -->
            <div v-if="activeTab === 'reports'">
              <ReportsPanel :agent-name="agent.name" :can-delete="agent.can_share" />
            </div>

            <!-- Canvas Tab Content (ent#438) -->
            <div v-if="activeTab === 'canvas'">
              <AgentCanvasTab :agent-name="agent.name" :can-manage="agent.can_share" />
            </div>

            <!-- Loops Tab Content (#1106 / #740 Phase 2) -->
            <div v-if="activeTab === 'loops'">
              <LoopsPanel :agent-name="agent.name" :agent-status="agent.status" />
            </div>

            <!-- Skills Tab Content (trinity-enterprise#754: own + shared skills,
                 Run, Requires approval — it absorbed the Playbooks tab) -->
            <div v-if="activeTab === 'skills'" class="p-6 grow basis-0 flex flex-col">
              <SkillsTab
                :agent-name="agent.name"
                :agent-status="agent.status"
                :can-manage="!!agent.can_share"
                :is-system="!!agent.is_system"
                :is-ephemeral="!!agent.ephemeral"
                :notify="showNotification"
                @run-with-instructions="handlePlaybookRunWithInstructions"
              />
            </div>

            <!-- Git Tab Content -->
            <div v-if="activeTab === 'git'" class="p-6">
              <GitPanel
                :agent-name="agent.name"
                :agent-status="agent.status"
                :git-pulling="gitPulling"
                :git-pushing="gitSyncing"
                :git-behind="gitBehind"
                :git-has-changes="gitHasChanges"
                :git-changes-count="gitChangesCount"
                :git-loading="gitLoading"
                :can-configure="!!agent.can_share"
                @git-pull="pullFromGithub"
                @git-push="syncToGithub"
                @git-refresh="refreshGitStatus"
              />
            </div>

            <!-- Files Tab Content -->
            <div v-if="activeTab === 'files'">
              <FilesPanel :agent-name="agent.name" :agent-status="agent.status" />
            </div>

            <!-- Settings Tab Content — the one configuration home
                 (trinity-enterprise#887, trinity#966): a rail of panes, the
                 pane in `?section=`, one restart banner above it. -->
            <div v-if="activeTab === 'settings' && agent.can_share" class="p-6">
              <AgentSettingsHome
                :agent-name="agent.name"
                :agent-status="agent.status"
                :sections="visibleSettingsSections"
                :restarting="restarting"
                @restart="restartForPendingChanges"
              >
                <template #default="{ section }">
                  <GeneralPane
                    v-if="section === 'general'"
                    :agent="agent"
                    :auth-status="authStatus"
                    :subscriptions="availableSubscriptions"
                    :subscription-changing="subscriptionChanging"
                    :tags="agentTags"
                    :all-tags="allTags"
                    :resource-limits="resourceLimits"
                    :resources-saving="resourceLimitsLoading"
                    :has-avatar-prompt="!!avatarIdentityPrompt"
                    :has-git-sync="hasGitSync"
                    :notify="showNotification"
                    @set-label="setAgentLabel"
                    @rename="renameAgent"
                    @open-avatar-modal="showAvatarModal = true"
                    @cycle-emotion="cycleEmotion"
                    @update-tags="updateTags"
                    @add-tag="addTag"
                    @remove-tag="removeTag"
                    @change-subscription="changeSubscription"
                    @save-resources="saveResourceLimits"
                    @delete="deleteAgent"
                    @navigate-tab="handleOverviewNavigate"
                    @info-item-click="handleInfoItemClick"
                  />
                  <CredentialsPane
                    v-else-if="section === 'credentials'"
                    :agent-name="agent.name"
                    :agent-status="agent.status"
                  />
                  <GuardrailsPane
                    v-else-if="section === 'guardrails'"
                    :agent-name="agent.name"
                    :autonomy-enabled="!!agent.autonomy_enabled"
                    :is-system="!!agent.is_system"
                    :notify="showNotification"
                    :tool-access-profile="agent.tool_access_profile || ''"
                    :runtime="agent.runtime || ''"
                    @navigate-tab="handleOverviewNavigate"
                    @tool-access-saved="onToolAccessSaved"
                  />
                  <PeoplePane v-else-if="section === 'people'" :agent-name="agent.name" :agent-owner="agent.owner" />
                  <ChannelsPane
                    v-else-if="section === 'channels'"
                    :agent-name="agent.name"
                    :shares="agent.shares"
                    @agent-updated="loadAgent"
                  />
                  <IntegrationsPane
                    v-else-if="section === 'integrations'"
                    :agent-name="agent.name"
                    :visible-tab-ids="visibleTabIds"
                    :notify="showNotification"
                    :is-system="!!agent.is_system"
                    :runtime="agent.runtime || ''"
                    @navigate-tab="handleOverviewNavigate"
                  />
                  <StoragePane
                    v-else-if="section === 'storage'"
                    :agent-name="agent.name"
                    :agent-status="agent.status"
                    :notify="showNotification"
                  />
                </template>
              </AgentSettingsHome>
            </div>

          </div>
        </div>
      </div>
    </main>

    <!-- Avatar Generate Modal (AVATAR-001) -->
    <AvatarGenerateModal
      :show="showAvatarModal"
      :agent-name="agent?.name || ''"
      :initial-prompt="avatarIdentityPrompt"
      :current-avatar-url="agent?.avatar_url || null"
      :has-reference="avatarHasReference"
      @close="showAvatarModal = false"
      @updated="onAvatarUpdated"
    />

    <!-- Confirm Dialog -->
    <ConfirmDialog
      v-model:visible="confirmDialog.visible"
      :title="confirmDialog.title"
      :message="confirmDialog.message"
      :confirm-text="confirmDialog.confirmText"
      :variant="confirmDialog.variant"
      @confirm="confirmDialog.onConfirm"
    />

    <!-- Git Conflict Resolution Modal -->
    <GitConflictModal
      :show="showConflictModal"
      :conflict="gitConflict"
      :is-parallel-history="isParallelHistory"
      :pull-branch="pullBranch"
      @resolve="resolveConflict"
      @dismiss="dismissConflict"
    />
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, onActivated, onDeactivated, watch, nextTick } from 'vue'
import { track } from '../utils/productAnalytics'
import { readStoredToken } from '../utils/platformSession'
import { useRoute, useRouter } from 'vue-router'
import axios from 'axios'
import { useAgentsStore } from '../stores/agents'
import { useAuthStore } from '../stores/auth'
import { useSessionsStore } from '../stores/sessions'  // SESSION_TAB_2026-04 Phase 3
import { emotionCacheVersion, emotionAvatarUrl as buildEmotionUrl } from '../utils/avatarEmotion'
import { buildTabs, TAB_ALIASES } from '../utils/agentTabs'
import { settingsSections, hasOwnProviderRow, LEGACY_TAB_SECTIONS } from '../utils/agentSettings'
import { useAgentRestartStore } from '../stores/agentRestart'
import { isStrict, toggleMessage } from '../utils/toolAccess'
import NavBar from '../components/NavBar.vue'

// Component name for KeepAlive matching
defineOptions({
  name: 'AgentDetail'
})

// UI Components
import ConfirmDialog from '../components/ConfirmDialog.vue'
import GitConflictModal from '../components/GitConflictModal.vue'

// Panel Components (existing)
import OverviewPanel from '../components/OverviewPanel.vue'
import SchedulesPanel from '../components/SchedulesPanel.vue'
import LoopsPanel from '../components/LoopsPanel.vue'
import ReportsPanel from '../components/ReportsPanel.vue'
import AgentCanvasTab from '../components/canvas/AgentCanvasTab.vue'
import TasksPanel from '../components/TasksPanel.vue'
import GitPanel from '../components/GitPanel.vue'
import DashboardPanel from '../components/DashboardPanel.vue'
import DeclaredMetricsTiles from '../components/DeclaredMetricsTiles.vue'
// trinity-enterprise#887/#888/#890/#891 — the Settings home and its panes
import AgentSettingsHome from '../components/agent-settings/AgentSettingsHome.vue'
import GeneralPane from '../components/agent-settings/GeneralPane.vue'
import CredentialsPane from '../components/agent-settings/CredentialsPane.vue'
import GuardrailsPane from '../components/agent-settings/GuardrailsPane.vue'
import PeoplePane from '../components/agent-settings/PeoplePane.vue'
import ChannelsPane from '../components/agent-settings/ChannelsPane.vue'
import IntegrationsPane from '../components/agent-settings/IntegrationsPane.vue'
import StoragePane from '../components/agent-settings/StoragePane.vue'

// Panel Components (newly extracted)
import AgentHeader from '../components/AgentHeader.vue'
import BrainPanel from '../components/BrainPanel.vue'
import AvatarGenerateModal from '../components/AvatarGenerateModal.vue'
import LogsPanel from '../components/LogsPanel.vue'
import PermissionsPanel from '../components/PermissionsPanel.vue'
import FilesPanel from '../components/FilesPanel.vue'
import TerminalPanelContent from '../components/TerminalPanelContent.vue'
import SkillsTab from '../components/skills/SkillsTab.vue'  // trinity-enterprise#754
import ChatPanel from '../components/ChatPanel.vue'
import NeverminedPanel from '../components/NeverminedPanel.vue'
import NeverminedSpendingPanel from '../components/NeverminedSpendingPanel.vue'
import A2aPanel from '../components/A2aPanel.vue'  // trinity-enterprise#158: A2A config tab
import OverflowTabs from '../components/OverflowTabs.vue'  // #1114: tab overflow dropdown

// Import composables
import { useNotification } from '../composables'
import { useAgentLifecycle } from '../composables/useAgentLifecycle'
import { useAgentStats } from '../composables/useAgentStats'
import { useAgentTerminal } from '../composables/useAgentTerminal'
import { useGitSync } from '../composables/useGitSync'
import { useAgentContextStats } from '../composables/useAgentContextStats'  // trinity-enterprise#950
import { useNetworkStore } from '../stores/network'
import { useAgentSettings } from '../composables/useAgentSettings'
import { useSessionActivity } from '../composables/useSessionActivity'
import { useTabRoute } from '../composables/useTabRoute'

// Setup
const route = useRoute()
const router = useRouter()
// trinity-enterprise#1872: an agent page opened (which tab, never which agent)
watch(() => String(route.params.name || ''), (name) => { if (name) track('agent_opened', { tab: route.query.tab }) }, { immediate: true })
const agentsStore = useAgentsStore()
const authStore = useAuthStore()
const sessionsStore = useSessionsStore()  // SESSION_TAB_2026-04 Phase 3

// Minimal local state
const agent = ref(null)
const loading = ref(true)
const error = ref('')
const notFound = ref(false)  // #1914: the agent 404'd (missing OR inaccessible — uniform by design)
const activeTab = ref('overview')  // #1107: Overview is the default landing tab
// Tabs reachable via ?tab= deep-link (Timeline / EXEC-023 navigation).
// Single source — referenced in onMounted + onActivated (#1107: dedupe + overview).
// #2153: resolved against every id the page can render (see ALL_TAB_IDS, which
// the tab builder derives), not a hand-maintained subset. The old list omitted
// a2a, loops, playbooks, access and nevermined, so those links died silently.
// Legacy ?tab= ids that moved/renamed — keep old deep-links working (#1108):
// `TAB_ALIASES` (utils/agentTabs.js; trinity-enterprise#754 added
// `playbooks → skills`). ent#358: `session` is no longer an alias — it
// REDIRECTS (see below). The surface it named lives in the Workspace now, so
// resolving it to a local tab would silently land the user on stateless chat
// while their link asked for a continuous conversation.
// Resolve a ?tab= value to a live tab id (applying aliases), or null if unknown.
function resolveDeepLinkTab(requested) {
  const resolved = TAB_ALIASES[requested] || requested
  return ALL_TAB_IDS.includes(resolved) ? resolved : null
}

// #2900: the tab is in the URL. A change to `activeTab` (a tab click, or any
// handler below that assigns it) pushes `?tab=`, so Back steps through tabs and
// a reload keeps the one showing; a Back/Forward step on this page writes the
// ref. `selectTab(…, { replace: true })` and `syncTabUrl()` are for the
// normalising writes, which must not add a history entry. See the composable
// for why this does not reopen #2130.
const { selectTab, syncUrl: syncTabUrl } = useTabRoute({
  activeTab,
  route,
  router,
  routeName: 'AgentDetail',
  defaultTab: 'overview',
  resolveTab: resolveDeepLinkTab,
})

// What the deep link selected, so visibility can be reconciled once the agent
// loads. Null once reconciled or once the user has moved.
let deepLinkedTab = null

// #2198 — first-activation sentinel.
//
// Vue fires onMounted AND onActivated on the FIRST mount of a KeepAlive'd
// component (App.vue wraps <router-view> in `<KeepAlive :include=[…,
// 'AgentDetail']>`), so every data call in both hooks ran twice — measured as
// two /api/agents/{name} requests with an identical timestamp.
//
// It is CONSUMABLE, not one-way. A `let initialLoadDone = true` that nothing
// resets would skip the data half on EVERY later activation, so a KeepAlive
// revisit would never refresh the agent — which is the entire reason
// onActivated exists (#1672) and a strictly worse bug than the one being
// fixed. It is also invisible to a request-count test, which is why
// `agentDetailMountDedupe.spec.js` asserts the clear specifically.
//
// Armed synchronously in onMounted before its first await; read AND cleared
// synchronously as the FIRST statement of onActivated — above
// `redirectRetiredSessionLink()`. Consuming it after that early return would
// leave it armed on a still-cached component, and the next genuine revisit
// would skip its data half.
let skipNextActivation = false
// Apply the ?tab= deep-link landing. Called from BOTH onMounted AND onActivated:
// AgentDetail is KeepAlive-cached (App.vue), so the common path — open agent
// (caches it), click into an execution, "Continue as Chat" back — hits
// onActivated, NOT onMounted. Handling it in onMounted alone silently dropped
// the landing with no error and no banner (EXEC-023 #1672). One shared fn so the
// two hooks can't drift again.
//
function applyDeepLinkRouting() {
  // ent#967 (D30): Nevermined's redirect return carries no `tab` (its returnUrl takes no query).
  const tab = route.query.tab ?? (route.query.delegationId && route.query.state ? 'nevermined' : undefined)
  const resolvedTab = tab ? resolveDeepLinkTab(tab) : null
  // #2900: no tab named (or one that names nothing). The view is KeepAlive-
  // cached, so it may be showing a tab remembered from the last visit — make
  // the URL say so, or a reload would land somewhere else.
  if (!resolvedTab) { syncTabUrl(); return }
  // `brain` is the one id that NAVIGATES when selected (a watcher pushes
  // /agents/:name/brain). Applying it before the agent loads would bounce a
  // caller off the page and back when the capability turns out to be absent, so
  // it waits for the reconcile below, where the answer is known.
  if (resolvedTab === 'brain') { deepLinkedTab = resolvedTab; return }
  activeTab.value = resolvedTab
  deepLinkedTab = resolvedTab
}

// Once the agent has loaded, drop a deep link to a tab this viewer cannot see.
//
// The guard is the whole point: #2130 was a late write to `activeTab` yanking
// users off a tab they had clicked. So this only acts while `activeTab` is still
// exactly what the deep link set — the moment the user moves, the intent is
// theirs and this stops having an opinion. It also runs once and clears.
function reconcileDeepLinkVisibility() {
  const requested = deepLinkedTab
  if (!requested) return
  deepLinkedTab = null
  const visible = visibleTabs.value.some((t) => t.id === requested)
  if (visible) {
    // The deferred `brain` case: apply it now that capability is known.
    if (requested === 'brain' && activeTab.value !== 'brain') activeTab.value = 'brain'
    return
  }
  // Not visible to this viewer — fall back, but never over a later choice.
  // #2900: by `replace`, so Back does not return to a tab that is not there.
  if (activeTab.value === requested) selectTab('overview', { replace: true })
  // The deferred `brain` link never became the tab; stop the URL claiming it.
  else syncTabUrl()
}

// ent#358: a `?tab=session` link (or any older session deep link) asked for the
// continuous-conversation surface. That surface is the Workspace now, so send
// them there — query-preserving, minus the tab key that no longer names
// anything here. `replace`, not `push`: the retired URL should not sit in the
// back stack waiting to bounce them again.
//
// Called FIRST in both lifecycle hooks and returns true when it navigates, so
// the caller can skip setting up a view that is about to unmount.
function redirectRetiredSessionLink() {
  if (route.query.tab !== 'session') return false
  const { tab, ...rest } = route.query
  router.replace({ path: '/workspace', query: { ...rest, agent: route.params.name } })
  return true
}
// Tabs that flex-fill the viewport (page enters h-screen fullscreen layout).
// #1112: Chat (both session and legacy modes render ChatMessages, which depends
// on flex-1 grow). #1500: Tasks (list fills instead of a fixed max-h-96 cap).
// A tab joining this list must render a wrapper that is `flex-1 min-h-0 flex
// flex-col overflow-hidden` and a panel whose root fills it with its own
// `flex-1 min-h-0 overflow-y-auto` scroll region (see TasksPanel).
const FULLSCREEN_TABS = ['chat', 'tasks']
const isFullscreenTab = computed(() => FULLSCREEN_TABS.includes(activeTab.value))
// #4140: below `sm` a fullscreen tab does not lock the page to the screen (the
// root is `min-h-dvh`, `sm:h-screen sm:overflow-hidden`). A phone's header card
// alone is about 500px tall, so a locked page left Chat's composer below the
// bottom edge with nothing to scroll. From `sm` up the card flex-fills the
// locked page as before. Below `sm` the page scrolls, so the card takes a fixed
// height instead:
// one screen less main's and the wrapper's bottom padding (2 x py-2 = 1rem)
// and the same again on top, so scrolled to the end it sits fully on screen.
const PHONE_TAB_CARD = 'flex flex-col overflow-hidden shrink-0 h-[calc(100dvh-2rem)] sm:h-auto sm:shrink sm:flex-1'
// trinity#3448: a tab whose list scrolls in a BoundedRegion that fills the window.
// Unlike a fullscreen tab the page is `min-h-dvh`, so on a short window it scrolls
// by the shortfall rather than clipping the region's 20rem floor. Every element
// from the root down to the region is a flex column growing from a 0px basis:
// never `flex-1`, which regrows the page here (see BoundedRegion).
const BOUNDED_TABS = ['skills']
const BOUNDED_LINK = 'grow basis-0 flex flex-col'
const isBoundedTab = computed(() => BOUNDED_TABS.includes(activeTab.value))
const tabLayoutClass = computed(() => {
  if (isFullscreenTab.value) return 'flex-1 flex flex-col sm:overflow-hidden'
  return isBoundedTab.value ? BOUNDED_LINK : 'overflow-visible'
})
const showAvatarModal = ref(false)
const avatarIdentityPrompt = ref('')
const avatarHasReference = ref(false)
// Emotion avatar cycling state (AVATAR-002)
const availableEmotions = ref([])
const emotionAvatarUrl = ref(null)
const emotionVersion = ref(null)   // #2374: stamp from GET /avatar/emotions
const emotionCycleTimer = ref(null)

const taskPrefillMessage = ref('')
const schedulePrefillMessage = ref('')
const hasDashboard = ref(false)
// ent#479 — the other half of the Dashboard tab's gate. Declared metrics render
// as tiles with no `dashboard.yaml` at all, and both flags arrive from the same
// DB-only /exists probe, so this is never a second request.
const hasDeclaredMetrics = ref(false)
// Owner tier — the same `can_share` flag the owner-only tabs read; the
// declaration routes enforce it server-side (trinity-enterprise#1006).
const canManageMetrics = computed(() => Boolean(agent.value?.can_share) && !agent.value?.is_system)
// #58 (trinity-enterprise) — Brain Orb: per-agent half of the gate. True when the
// agent's template.yaml declares the generalizable `brain-orb` capability token.
const hasBrainOrb = ref(false)
// trinity-enterprise#887: what the agent is, in one line, for the header. Read
// from the same /info answer the brain-orb probe already fetches — no request
// of its own; Settings › General shows the same text.
const agentDescription = ref('')

// Tags state (ORG-001)
const agentTags = ref([])
const allTags = ref([])

// Auth status state
const authStatus = ref(null)
const availableSubscriptions = ref(null)
const subscriptionChanging = ref(false)

// Token usage stats (issue #250) — DB-sourced, persists across restarts
const tokenStats = ref(null)

// Resume mode state (EXEC-023)
const resumeSessionId = computed(() => route.query.resumeSessionId || null)
const resumeExecutionId = computed(() => route.query.executionId || null)

// ent#358: the Chat tab no longer forks between a session surface and a
// stateless one. Continuous conversation moved to the Workspace, which runs the
// same --resume engine; what remains here is the stateless per-turn chat that
// ExecutionDetail's "Continue as Chat" resumes into (EXEC-023 #1672), so the
// mode toggle, its localStorage preference and the transient routing override
// all went with the surface they selected.

// Initialize composables
const { notification, showNotification, dismissNotification } = useNotification()

// Agent lifecycle composable
const {
  actionLoading,
  confirmDialog,
  startAgent,
  stopAgent,
  deleteAgent
} = useAgentLifecycle(agent, agentsStore, router, showNotification)

// Stats composable
const {
  agentStats,
  cpuHistory,
  memoryHistory,
  startStatsPolling,
  stopStatsPolling
} = useAgentStats(agent, agentsStore)

// Terminal composable
const {
  isTerminalFullscreen,
  terminalRef,
  toggleTerminalFullscreen,
  handleTerminalKeydown,
  onTerminalConnected,
  onTerminalDisconnected,
  onTerminalError
} = useAgentTerminal(showNotification)

// Git sync composable
const {
  hasGitSync,
  gitStatus,
  gitLoading,
  gitSyncing,
  gitPulling,
  gitHasChanges,
  gitChangesCount,
  gitBehind,
  gitConflict,
  showConflictModal,
  // S2 (issue #385) parallel-history detection
  isParallelHistory,
  pullBranch,
  refreshGitStatus,
  syncToGithub,
  pullFromGithub,
  resolveConflict,
  dismissConflict,
  startGitStatusPolling,
  stopGitStatusPolling
} = useGitSync(agent, agentsStore, showNotification)

// trinity-enterprise#950: the header's context chart reads the same fleet
// context-stats map the dashboard tile does; this page keeps it fresh while
// the agent runs (start/stop ride startAllPolling/stopAllPolling + the status
// watcher, since KeepAlive means onUnmounted never fires on navigation).
const networkStore = useNetworkStore()
const {
  slots: headerSlotStats,       // ent#955: the capacity indicator
  working: headerWorking,       // ent#955: WS in-flight signal, fills a bar at once
  start: startContextStatsPolling,
  stop: stopContextStatsPolling
} = useAgentContextStats(agent, networkStore)

// Autonomy mode state
const autonomyLoading = ref(false)

// Read-only mode state
const readOnlyLoading = ref(false)

async function toggleAutonomy() {
  if (!agent.value || autonomyLoading.value) return

  autonomyLoading.value = true
  const newState = !agent.value.autonomy_enabled

  try {
    const response = await fetch(`/api/agents/${agent.value.name}/autonomy`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${readStoredToken()}`
      },
      body: JSON.stringify({ enabled: newState })
    })

    if (!response.ok) {
      const error = await response.json()
      throw new Error(error.detail || 'Failed to update autonomy mode')
    }

    const result = await response.json()

    // Update local state
    agent.value.autonomy_enabled = newState

    // #1945: the server authors this line — the toggle no longer "activates"
    // schedules, it gates them, and the message names the case (no schedules /
    // all disabled / N of M will run) that the raw count used to hide.
    showNotification(
      result.message ||
        `Autonomy ${newState ? 'enabled' : 'disabled'}.`,
      'success'
    )
  } catch (error) {
    console.error('Failed to toggle autonomy:', error)
    showNotification(error.message || 'Failed to update autonomy mode', 'error')
  } finally {
    autonomyLoading.value = false
  }
}

// trinity-enterprise#341: the header's Read-only toggle is the shortcut to the
// Strict read-only tool-access profile — ON selects it, OFF returns to the
// profile the agent had before. Through the store (Invariant #7).
async function toggleReadOnly() {
  if (!agent.value || readOnlyLoading.value) return

  readOnlyLoading.value = true
  const name = agent.value.name

  try {
    const result = await agentsStore.setReadOnly(name, !isStrict(agent.value))
    if (agent.value?.name !== name) return
    agent.value.tool_access_profile = result.profile
    agent.value.read_only_enabled = result.read_only_layer
    restartStore.report(name, 'tool-access', 'Tool access', !!result.restart_required)
    showNotification(toggleMessage(result, agent.value.display_label || name), 'success')
  } catch (error) {
    showNotification(error.response?.data?.detail || error.message || 'Failed to update read-only mode', 'error')
  } finally {
    readOnlyLoading.value = false
  }
}

// A Tool access save in Settings: the header's Read-only toggle follows it.
function onToolAccessSaved(view) {
  if (!agent.value || !view || view.agent_name !== agent.value.name) return
  agent.value.tool_access_profile = view.profile
  agent.value.read_only_enabled = view.read_only
}

// Toggle running state (start/stop)
async function toggleRunning() {
  if (!agent.value || actionLoading.value) return

  if (agent.value.status === 'running') {
    await stopAgent()
  } else {
    await startAgent()
  }
}

// Rename agent (RENAME-001)
// ent#181: the pencil edits the LABEL — one column, no restart, no re-key.
// `label === null` clears it and the agent renders under its slug again.
async function setAgentLabel(label) {
  if (!agent.value) return
  try {
    const res = await agentsStore.setAgentLabel(agent.value.name, label)
    // Reflect it locally so the header updates without a refetch; the slug
    // (agent.value.name) is deliberately untouched.
    agent.value.display_label = res.label
  } catch (e) {
    console.error('Failed to set agent label:', e)
    error.value = e.response?.data?.detail || 'Failed to update the label'
  }
}

const renameLoading = ref(false)

async function renameAgent(newName) {
  if (!agent.value || renameLoading.value) return

  renameLoading.value = true

  try {
    const response = await fetch(`/api/agents/${agent.value.name}/rename`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${readStoredToken()}`
      },
      body: JSON.stringify({ new_name: newName })
    })

    if (!response.ok) {
      const error = await response.json()
      throw new Error(error.detail || 'Failed to rename agent')
    }

    const result = await response.json()

    // Navigate to new URL with new agent name
    showNotification(`Agent renamed to '${result.new_name}'${result.note ? `. ${result.note}` : ''}`, 'success')

    // Navigate to the new agent URL
    router.replace({ name: 'AgentDetail', params: { name: result.new_name } })

  } catch (error) {
    console.error('Failed to rename agent:', error)
    showNotification(error.message || 'Failed to rename agent', 'error')
  } finally {
    renameLoading.value = false
  }
}

// Default model based on runtime
const defaultModel = computed(() => {
  const runtime = agent.value?.runtime || 'claude-code'
  if (runtime === 'gemini-cli' || runtime === 'gemini') {
    return 'gemini-2.5-flash'
  }
  if (runtime === 'codex') {
    return 'gpt-5.1-codex' // OpenAI Codex default (#1187)
  }
  return 'sonnet' // Claude default
})

// Agent settings composable
const {
  apiKeySetting,
  apiKeySettingLoading,
  loadApiKeySetting,
  updateApiKeySetting,
  currentModel,
  resourceLimits,
  resourceLimitsLoading,
  loadResourceLimits,
  updateResourceLimits
} = useAgentSettings(agent, agentsStore, showNotification)

// Save resource limits and restart agent if needed
// #1126: poll the agent's real status until it reaches one of `targets`, or
// timeout. Returns true if reached. Tolerates transient fetch errors mid-stop.
async function waitForAgentStatus(targets, timeoutMs = 30000, intervalMs = 1000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const a = await agentsStore.fetchAgent(agent.value.name)
      if (a) {
        agent.value = a
        if (targets.includes(a.status)) return true
      }
    } catch (_) {
      // transient (container mid-teardown) — keep polling
    }
    await new Promise(resolve => setTimeout(resolve, intervalMs))
  }
  return false
}

// trinity-enterprise#887: memory and CPU are edited in Settings › General and
// SAVED, not applied — the container picks them up on its next start. The
// change joins the page's one restart banner instead of restarting the agent
// out from under whatever it is running (the old dialog restarted at once).
async function saveResourceLimits({ memory, cpu }) {
  resourceLimits.value = { ...resourceLimits.value, memory, cpu }
  const saved = await updateResourceLimits()
  // A failed save already surfaced its message; re-read either way so the row
  // shows what is stored, never the draft.
  await loadResourceLimits()
  return saved
}

// The one restart behind the Settings banner. A running agent is stopped and
// started (#1126: the start waits for the container to really be stopped); a
// stopped one is simply started, which applies the same changes.
const restartStore = useAgentRestartStore()
const restarting = ref(false)

async function restartForPendingChanges() {
  if (!agent.value || restarting.value) return
  restarting.value = true
  const name = agent.value.name
  try {
    if (agent.value.status === 'running') {
      await stopAgent()
      const stopped = await waitForAgentStatus(['stopped', 'exited', 'created'])
      if (!stopped) {
        showNotification('The agent did not stop within 30s, so it was not restarted. Try again, or stop and start it from the header.', 'error')
        return
      }
    }
    await startAgent()
    // `startAgent` reports its own failure and returns normally, so only the
    // agent's real status says whether the changes now apply. A start that
    // failed applied nothing: the list stays as it was.
    await loadAgent()
    if (agent.value?.status !== 'running') {
      showNotification('The agent did not start, so the waiting changes are not applied yet. Fix the start, then try again.', 'error')
      return
    }
    showNotification('Agent restarted. The waiting changes now apply.', 'success')
  } catch (err) {
    showNotification(`Restart failed: ${err?.message || err}. The agent may be stopped — start it from the header.`, 'error')
  } finally {
    restarting.value = false
  }
}

// The container now runs what is stored — whichever button started it. The
// banner's restart and a manual stop/start from the header both land here,
// through the status edge: the list is cleared and the rows re-read.
function settleRestart(name) {
  restartStore.restarted(name)
  return Promise.allSettled([loadResourceLimits(), loadApiKeySetting()])
}
watch(
  () => [agent.value?.name, agent.value?.status],
  ([name, status], [prevName, prevStatus] = []) => {
    if (!name || name !== prevName) return
    if (status === 'running' && prevStatus && prevStatus !== 'running') settleRestart(name)
  }
)

// Rows whose state lives in this view report to the banner here; panels that
// own their state (file sharing, folders, guardrails, the GitHub token) report
// from inside themselves.
watch(
  () => [agent.value?.name, resourceLimits.value],
  ([name, r]) => {
    if (!name) return
    const pending = !r.error && ((!!r.memory && r.memory !== r.current_memory) || (!!r.cpu && String(r.cpu) !== String(r.current_cpu)))
    restartStore.report(name, 'resources', 'Memory and CPU', pending)
  },
  { deep: true }
)
watch(
  () => [agent.value?.name, apiKeySetting.value?.restart_required],
  ([name, pending]) => { if (name) restartStore.report(name, 'funding', 'Funding', !!pending) }
)

// Session activity composable
const {
  sessionInfo,
  startActivityPolling,
  stopActivityPolling,
  loadSessionInfo,
  resetSessionActivity
} = useSessionActivity(agent, agentsStore)

// Tab visibility + order live in `utils/agentTabs.js` (ent#479) — a pure,
// importable module so the spec executes the shipped predicate instead of
// re-parsing this file (#2918). `hasDeclaredMetrics` joins `hasDashboardFlag`
// there: the Dashboard tab appears for EITHER.

const visibleTabs = computed(() => buildTabs({
  isSystem: agent.value?.is_system,
  hasDashboardFlag: hasDashboard.value,
  hasDeclaredMetrics: hasDeclaredMetrics.value,
  brainOrbVisible: sessionsStore.brainOrbAvailable && hasBrainOrb.value,
  canShare: agent.value?.can_share,
  a2aVisible: sessionsStore.a2aAvailable,
  gitSync: hasGitSync.value,
}))

const visibleTabIds = computed(() => visibleTabs.value.map((t) => t.id))
// The working strip, and Settings on its own at the end (trinity#966).
const workingTabs = computed(() => visibleTabs.value.filter((t) => t.id !== 'settings'))
const settingsTab = computed(() => visibleTabs.value.filter((t) => t.id === 'settings'))

// The Settings rail's panes for this viewer (trinity-enterprise#887).
const visibleSettingsSections = computed(() => settingsSections({
  isSystem: !!agent.value?.is_system,
  ownProvider: hasOwnProviderRow(agent.value),
}))

// Every id the page can ever render, derived from the builder above rather than
// restated. This is what a `?tab=` value is resolved against BEFORE the agent
// loads (#2130 requires the landing to apply before the first await, so nothing
// permission-dependent is known yet); visibility is reconciled once it does.
const ALL_TAB_IDS = buildTabs({
  isSystem: false, hasDashboardFlag: true, hasDeclaredMetrics: true,
  brainOrbVisible: true,
  canShare: true, a2aVisible: true, gitSync: true,
}).map((t) => t.id)

// Load agent
//
// #1914: a failure here has to reach the template, or the page renders blank —
// `v-if="agent"` and the error banner are both false when `agent` is null and
// `error` is ''. Two distinct failure states:
//   404      -> not-found panel. The backend returns a UNIFORM 404 for both a
//               non-existent agent and one this caller cannot access (an
//               enumeration oracle otherwise — Invariant #8 / #186), so the
//               copy must not claim which of the two it is.
//   anything -> generic "couldn't load" banner with a retry (network blip,
//   else      500, expired token). Retrying a 404 is pointless, so only this
//               branch offers it.
async function loadAgent() {
  // #2198 / design-system-contract:41-43. The skeleton must animate for a FIRST
  // load and stay invisible for a background refresh of the same entity
  // ("Loading means 'no data yet', never 'fetch in flight'"). Gating on
  // IDENTITY, not mere presence, is what encodes that: a plain `!agent.value`
  // would keep `loading` false across an A -> B agent switch, because the
  // `route.params.name` watcher resets hasDashboard/agentTags/authStatus/
  // tokenStats but deliberately never clears `agent.value` — so the user would
  // stare at agent A's data while B loads, where today they correctly see the
  // loading state.
  if (!agent.value || agent.value.name !== route.params.name) loading.value = true
  error.value = ''
  notFound.value = false
  try {
    agent.value = await agentsStore.fetchAgent(route.params.name)
  } catch (err) {
    if (err.response?.status === 404) {
      notFound.value = true
    } else {
      error.value = 'Failed to load agent details'
    }
  } finally {
    loading.value = false
  }
}

// Avatar management (AVATAR-001)
async function loadAvatarIdentity() {
  if (!agent.value?.name) return
  try {
    const response = await axios.get(`/api/agents/${agent.value.name}/avatar/identity`, {
      headers: authStore.authHeader
    })
    avatarIdentityPrompt.value = response.data.identity_prompt || ''
    avatarHasReference.value = response.data.has_reference || false
  } catch (err) {
    // Not critical
  }
}

async function onAvatarUpdated() {
  await loadAgent()
  await loadAvatarIdentity()
  // Stop current cycling — new avatar means old emotions are deleted
  stopEmotionCycling()
  availableEmotions.value = []
  // Poll for new emotions to appear (generated in background, ~15s each)
  let attempts = 0
  const pollInterval = setInterval(async () => {
    attempts++
    await loadAvailableEmotions()
    if (availableEmotions.value.length > 0) {
      startEmotionCycling()
    }
    if (attempts >= 12 || availableEmotions.value.length >= 8) {
      clearInterval(pollInterval)
    }
  }, 15000)
}

// Emotion avatar cycling (AVATAR-002)
async function loadAvailableEmotions() {
  if (!agent.value?.name) return
  try {
    const response = await axios.get(`/api/agents/${agent.value.name}/avatar/emotions`)
    availableEmotions.value = response.data.emotions || []
    // #2374: carried alongside the list, so a regeneration landing between polls
    // re-keys the URLs instead of being masked by the 24h cache.
    emotionVersion.value = response.data.version || null
  } catch (err) {
    availableEmotions.value = []
    emotionVersion.value = null
  }
}

function cycleEmotion() {
  if (availableEmotions.value.length === 0) {
    emotionAvatarUrl.value = null
    return
  }
  const emotion = availableEmotions.value[Math.floor(Math.random() * availableEmotions.value.length)]
  // #2374: the version comes from the emotions endpoint's own stamp (the newest
  // variant file's mtime), not from parsing `avatar_url` with a constant `'1'`
  // fallback. That fallback pinned every emotion URL to ONE cache entry, and
  // the variants are served `max-age=86400` — so a regenerated avatar kept
  // showing the previous face for up to 24 hours.
  emotionAvatarUrl.value = buildEmotionUrl(
    agent.value.name,
    emotion,
    emotionCacheVersion({
      emotionsVersion: emotionVersion.value,
      avatarUrl: agent.value.avatar_url,
    }),
  )
}

function startEmotionCycling() {
  stopEmotionCycling()
  if (availableEmotions.value.length === 0) return
  cycleEmotion()
  emotionCycleTimer.value = setInterval(cycleEmotion, 30000)
}

function stopEmotionCycling() {
  if (emotionCycleTimer.value) {
    clearInterval(emotionCycleTimer.value)
    emotionCycleTimer.value = null
  }
  emotionAvatarUrl.value = null
}

// Tags management (ORG-001)
async function loadTags() {
  if (!agent.value?.name) return
  try {
    const response = await axios.get(`/api/agents/${agent.value.name}/tags`, {
      headers: authStore.authHeader
    })
    agentTags.value = response.data.tags || []
  } catch (err) {
    console.error('Failed to load tags:', err)
  }
}

async function loadAllTags() {
  try {
    const response = await axios.get('/api/tags', {
      headers: authStore.authHeader
    })
    allTags.value = (response.data.tags || []).map(t => t.tag)
  } catch (err) {
    console.error('Failed to load all tags:', err)
  }
}

async function updateTags(newTags) {
  if (!agent.value?.name) return
  try {
    const response = await axios.put(`/api/agents/${agent.value.name}/tags`, { tags: newTags }, {
      headers: authStore.authHeader
    })
    agentTags.value = response.data.tags || []
    showNotification('Tags updated', 'success')
  } catch (err) {
    console.error('Failed to update tags:', err)
    showNotification('Failed to update tags', 'error')
  }
}

async function addTag(tag) {
  if (!agent.value?.name) return
  try {
    const response = await axios.post(`/api/agents/${agent.value.name}/tags/${tag}`, {}, {
      headers: authStore.authHeader
    })
    agentTags.value = response.data.tags || []
    // Refresh all tags to show new tag in autocomplete
    await loadAllTags()
  } catch (err) {
    console.error('Failed to add tag:', err)
    showNotification(err.response?.data?.detail || 'Failed to add tag', 'error')
  }
}

async function removeTag(tag) {
  if (!agent.value?.name) return
  try {
    const response = await axios.delete(`/api/agents/${agent.value.name}/tags/${tag}`, {
      headers: authStore.authHeader
    })
    agentTags.value = response.data.tags || []
  } catch (err) {
    console.error('Failed to remove tag:', err)
    showNotification('Failed to remove tag', 'error')
  }
}

// #2198 — the in-flight dashboard probe, and the key it was started under.
//
// The store-level dedupe in `stores/agents.js` CANNOT collapse this on its own,
// and that is the subtle part: a promise-join only merges requests that are
// concurrent, while the four triggers of checkDashboardExists() fire hundreds
// of milliseconds apart (measured: ladders starting at +0, +326 and +396 ms).
// Each staggered ladder then issues its own three /api/agent-dashboard/{name}
// calls — 9 requests over ~9 s for one page load. The join has to happen at the
// level of the PROBE, not the request.
//
// The key carries the running-ness the ladder branches on, not just the name.
// The ladder early-returns whenever status !== 'running', so a probe started at
// mount while the agent was still `starting` settles on hasDashboard=false; if
// the status watcher — which exists precisely for "just became running" — then
// joined that same settled promise, a slow-booting agent would lose its
// Dashboard tab permanently, with no retry path (its status will not change
// again).
let dashboardProbe = null
let dashboardProbeKey = null

// Check if agent has a dashboard.yaml file.
// Uses lightweight DB-backed /exists endpoint first (no agent call needed).
// On failure, retries with backoff since agents need time to boot.
//
// NOTE: distinct from `agentsStore.checkDashboardExists()`, which is the single
// /exists call this wraps with the boot retry ladder (#2198 E13).
function checkDashboardExists() {
  if (!agent.value?.name) {
    hasDashboard.value = false
    return Promise.resolve()
  }

  const key = `${agent.value.name}:${agent.value.status === 'running'}`
  if (dashboardProbe && dashboardProbeKey === key) return dashboardProbe

  dashboardProbeKey = key
  dashboardProbe = runDashboardProbe().finally(() => {
    // Only clear our own probe — a newer one may already have been registered
    // by the route or status watcher.
    if (dashboardProbeKey === key) {
      dashboardProbe = null
      dashboardProbeKey = null
    }
  })
  return dashboardProbe
}

async function runDashboardProbe() {
  // Fast path: check DB cache (no agent container call)
  //
  // ent#479: the probe answers TWO flags now. `has_declared_metrics` is
  // registry-backed and DB-only, so it is settled here for good — the boot
  // retry ladder below exists for a `dashboard.yaml` the agent has not served
  // yet, and a template.yaml `metrics:` block does not need the container.
  try {
    const exists = await agentsStore.checkDashboardExists(agent.value.name)
    hasDeclaredMetrics.value = exists.hasDeclaredMetrics === true
    if (exists.hasDashboard) {
      hasDashboard.value = true
      return
    }
  } catch {
    // DB check failed — fall through to live check
  }

  // Slow path: try live fetch with retries (agent may still be booting)
  const delays = [0, 3000, 6000]
  for (const delay of delays) {
    if (delay > 0) await new Promise(r => setTimeout(r, delay))
    if (agent.value?.status !== 'running') return
    try {
      const response = await agentsStore.getAgentDashboard(agent.value.name)
      if (response?.has_dashboard === true || response?.stale === true) {
        hasDashboard.value = true
        return
      }
      // #2198: the retries exist for an agent that has not finished booting.
      // `settled` means the agent ran its handler and answered — so "no
      // dashboard" is the real answer and asking twice more changes nothing.
      // Without this the page spent 3 requests over 9 SECONDS on every load of
      // an agent that will never have a dashboard, and #2130 recorded that same
      // ladder as what delayed deep-link landing by ~10s.
      //
      // Absent (an older backend, or a genuinely inconclusive reply) keeps the
      // old behaviour, so this degrades safely rather than turning a transient
      // failure into a permanently missing tab.
      if (response?.settled === true) break
    } catch {
      // Continue to next retry
    }
  }
  // Settled negative, or all retries exhausted — no dashboard found
  hasDashboard.value = false
}

// #2198: drop any in-flight probe so a new agent (or a newly-running one) never
// inherits the previous answer. Both watchers below call this BEFORE their own
// checkDashboardExists(), because the key alone cannot protect the A -> B case:
// a probe for agent A is still keyed `A:true` and would simply linger, and the
// `finally` above would then be racing a probe the page no longer wants.
function resetDashboardProbe() {
  dashboardProbe = null
  dashboardProbeKey = null
}

// #58 — detect the per-agent Brain Orb capability from template.yaml's
// `capabilities:` list (surfaced by GET /api/agents/{name}/info). Generalizable:
// any agent declaring the `brain-orb` token qualifies — never a hardcoded name.
async function checkBrainOrbCapability() {
  if (!agent.value?.name || agent.value?.status !== 'running') {
    hasBrainOrb.value = false
    return
  }
  try {
    const info = await agentsStore.getAgentInfo(agent.value.name)
    const caps = Array.isArray(info?.capabilities) ? info.capabilities : []
    hasBrainOrb.value = caps.includes('brain-orb')
    agentDescription.value = info?.tagline || info?.description || ''
  } catch {
    hasBrainOrb.value = false
  }
}

// #60: the Brain tab is now an in-page settings panel (BrainPanel) with a launch
// button — no longer an auto-jump to the full-page orb (that was confusing). The
// header brain logo and the panel's "Open Brain Orb" button do the route hop.

// Load auth status (subscription vs API key)
async function loadAuthStatus() {
  if (!agent.value?.name) return
  try {
    const response = await axios.get(`/api/subscriptions/agents/${agent.value.name}/auth`, {
      headers: authStore.authHeader
    })
    authStatus.value = response.data
  } catch (err) {
    // Non-critical - just don't show badge
    authStatus.value = null
  }
}

async function loadAvailableSubscriptions() {
  try {
    const response = await axios.get('/api/subscriptions', {
      headers: authStore.authHeader
    })
    availableSubscriptions.value = response.data || []
  } catch (err) {
    // Non-admin users get 403 - just hide the dropdown
    availableSubscriptions.value = null
  }
}

async function loadTokenStats() {
  if (!agent.value?.name) return
  try {
    tokenStats.value = await agentsStore.getAgentTokenStats(agent.value.name)
  } catch (err) {
    // Non-critical — don't block render
    tokenStats.value = null
  }
}

async function changeSubscription(subscriptionName) {
  if (!agent.value?.name) return
  subscriptionChanging.value = true
  try {
    if (subscriptionName) {
      await axios.put(
        `/api/subscriptions/agents/${encodeURIComponent(agent.value.name)}?subscription_name=${encodeURIComponent(subscriptionName)}`,
        {},
        { headers: authStore.authHeader }
      )
    } else {
      await axios.delete(`/api/subscriptions/agents/${encodeURIComponent(agent.value.name)}`, {
        headers: authStore.authHeader
      })
    }
    await loadAuthStatus()
  } catch (err) {
    showNotification(err.response?.data?.detail || 'Failed to update subscription', 'error')
  } finally {
    subscriptionChanging.value = false
  }
}

// Watch for route changes (when navigating to a different agent)
watch(() => route.params.name, async (newName, oldName) => {
  if (newName && newName !== oldName) {
    // Stop polling for old agent
    stopAllPolling()
    // Reset dashboard state for new agent
    hasDashboard.value = false
    hasDeclaredMetrics.value = false
    // #2198: and drop A's in-flight probe, so B does not join it and inherit
    // A's answer.
    resetDashboardProbe()
    // Reset tags for new agent
    agentTags.value = []
    // ent#950: the header shows the repo on every tab now, so agent A's git
    // status must not render under agent B's name until B's first poll lands.
    gitStatus.value = null
    // Reset auth status for new agent
    authStatus.value = null
    tokenStats.value = null
    agentDescription.value = ''
    // DEPRECATED: Terminal tab hidden (candidate for removal)
    // if (terminalRef.value?.disconnect) {
    //   terminalRef.value.disconnect()
    // }
    // Load new agent data
    await loadAgent()
    await loadSessionInfo()
    await loadApiKeySetting()
    await loadResourceLimits()
    await loadTags()
    await loadAuthStatus()
    await loadTokenStats()
    // Load avatar identity for new agent (AVATAR-001)
    await loadAvatarIdentity()
    // Probe the Dashboard tab's two gates. ent#479 dropped the running-only
    // condition: `has_declared_metrics` is registry-backed and DB-only, and a
    // stopped agent's recorded numbers are exactly what an operator wants to
    // see. The ladder inside still early-returns on a stopped agent, so this
    // costs one cached request, not a container round trip.
    await checkDashboardExists()
    // Reset activeTab if current tab is not valid for new agent
    // Must use nextTick to ensure visibleTabs has recomputed
    nextTick(() => {
      const validTabIds = visibleTabs.value.map(t => t.id)
      if (!validTabIds.includes(activeTab.value)) {
        selectTab('overview', { replace: true })  // #2900: a correction, not a step
      }
    })
    startAllPolling()
    // DEPRECATED: Terminal tab hidden (candidate for removal)
    // if (activeTab.value === 'terminal' && agent.value?.status === 'running') {
    //   nextTick(() => {
    //     if (terminalRef.value?.connect) {
    //       terminalRef.value.connect()
    //     }
    //   })
    // }
  }
})

// Watch agent status for stats, activity, git polling, and dashboard check
watch(() => agent.value?.status, async (newStatus) => {
  if (newStatus === 'running') {
    startStatsPolling()
    startActivityPolling()
    startContextStatsPolling()
    if (hasGitSync.value) {
      startGitStatusPolling()
    }
    // #2198: this is the "just became running" path, and it must NOT join a
    // probe that ran while the agent was still booting — the ladder early-
    // returns on `status !== 'running'`, so such a probe settles without ever
    // having asked, and joining it would strand a slow-starting agent without
    // its Dashboard tab forever (its status will not change again).
    //
    // The probe KEY carries running-ness for exactly this reason, so that case
    // is already a different key and gets its own ladder. Deliberately no
    // reset here: on the common path — a mount where the agent is already
    // running — this watcher and onMounted fire microseconds apart with the
    // SAME key, and resetting would defeat the dedupe this commit exists for
    // (measured: it is the difference between one ladder and two).
    await checkDashboardExists()
  } else {
    stopStatsPolling()
    stopActivityPolling()
    stopGitStatusPolling()
    stopContextStatsPolling()
    // ent#950: loadGitStatus no-ops for a stopped agent and would leave the
    // last running snapshot in the header (and its counts on the Git tab).
    gitStatus.value = null
    resetSessionActivity()
    // Don't reset hasDashboard — DB cache keeps the tab visible
    // so users can still see the last known dashboard state
  }
})

// Initialize model to default when agent is loaded and model is not set
watch(() => agent.value?.runtime, (newRuntime) => {
  if (newRuntime && !currentModel.value) {
    currentModel.value = defaultModel.value
  }
}, { immediate: true })

// Start all polling (used on mount and activation)
function startAllPolling() {
  if (agent.value?.status === 'running') {
    startStatsPolling()
    startActivityPolling()
    startContextStatsPolling()
    if (hasGitSync.value) {
      startGitStatusPolling()
    }
  }
}

// Stop all polling (used on deactivation and unmount)
function stopAllPolling() {
  stopStatsPolling()
  stopActivityPolling()
  stopGitStatusPolling()
  stopContextStatsPolling()
}

// Initialize on mount
onMounted(async () => {
  // ent#358: a retired session deep-link navigates away — don't spend a mount's
  // worth of requests on a view that is unmounting.
  if (redirectRetiredSessionLink()) return

  // #2198: arm the first-activation sentinel. AFTER the early return above (a
  // mount that navigates away does no loading, so the activation that follows
  // must not be told to skip) and BEFORE the first await, because onActivated
  // runs in the same flush and reads it synchronously.
  skipNextActivation = true

  // #2130: apply the ?tab=/resume landing BEFORE any await. It reads only
  // route.query and writes local refs — nothing in it needs loaded agent data,
  // and the whole tab area sits behind `v-if="agent"`, so writing activeTab
  // early just makes the FIRST render land on the requested tab. Running it
  // after the awaits below meant the deep-link waited on the slowest unrelated
  // mount call: on a RUNNING agent that batch also holds the
  // checkDashboardExists/checkBrainOrbCapability container round-trips (~10s
  // measured), so the page showed Overview for that window and then stole a tab
  // the user had clicked in the meantime.
  applyDeepLinkRouting()

  // Load agent first (other calls may depend on agent data)
  await loadAgent()

  // PERF-269: Parallelize independent mount calls
  await Promise.allSettled([
    loadSessionInfo(),
    loadApiKeySetting(),
    loadResourceLimits(),
    loadTags(),
    loadAllTags(),
    loadAvatarIdentity(),
    loadAvailableEmotions(),
    loadAuthStatus(),
    loadAvailableSubscriptions(),
    sessionsStore.loadFeatureFlags(),  // SESSION_TAB_2026-04 Phase 3
    loadTokenStats(),
    // ent#479: the dashboard probe is DB-only on its fast path and carries the
    // declared-metrics flag, so it runs for a stopped agent too. The brain-orb
    // capability read does hit the container and stays gated.
    checkDashboardExists(),
    ...(agent.value?.status === 'running' ? [checkBrainOrbCapability()] : [])
  ])
  // #2153: only now is it known which tabs this viewer can see. Drops a deep
  // link to one they cannot — and does nothing if they have already clicked.
  reconcileDeepLinkVisibility()
  startEmotionCycling()
  startAllPolling()
})

// onActivated fires when component is shown (after being cached by KeepAlive)
onActivated(async () => {
  // #2198: consume the sentinel as the VERY FIRST statement — above the
  // redirect guard below. If it were read after that early return, the
  // retired-link path would leave the flag armed on a still-cached component
  // and the next genuine revisit would silently skip its refresh.
  const isInitialActivation = skipNextActivation
  skipNextActivation = false

  // ent#358: same guard as onMounted — AgentDetail is KeepAlive-cached, so a
  // session deep-link opened on an already-visited agent lands here instead.
  if (redirectRetiredSessionLink()) return

  // EXEC-023 (#1672): re-apply the full tab + resume landing here, not just the
  // tab — onMounted does NOT fire for a KeepAlive-cached instance, so this is
  // the path the common "Continue as Chat" navigation actually takes.
  // #2130: and apply it BEFORE the awaits below, for the same reason as
  // onMounted — this hook re-awaits loadAgent() plus, on a running agent, the
  // two container round-trips.
  applyDeepLinkRouting()

  // Restart polling when returning to this view
  startAllPolling()

  // #2198: on the INITIAL activation onMounted is running the same work in the
  // same flush, so everything below would be a duplicate. Stop here — but note
  // what has already run above: redirectRetiredSessionLink, applyDeepLinkRouting
  // and startAllPolling are idempotent, data-free and still unconditional in
  // BOTH hooks, which is the #1672 / #2130 / #2153 / ent#358 contract.
  //
  // reconcileDeepLinkVisibility() and startEmotionCycling() are deliberately
  // BELOW this line and NOT in that set. Both are *consuming*:
  // reconcileDeepLinkVisibility reads `deepLinkedTab`, acts, and clears it — so
  // running it here, before onMounted's awaits have loaded the agent, would
  // evaluate `visibleTabs` against `agent.value === null`, decide that
  // ?tab=permissions / ?tab=brain are "not visible", fall back to Overview, and
  // clear the flag so onMounted's own later call becomes a no-op. That
  // regresses #2130 and #2153 and no request-count assertion would see it.
  if (isInitialActivation) return

  // Refresh agent data
  await loadAgent()
  // Reload emotions and restart cycling (AVATAR-002)
  await loadAvailableEmotions()
  startEmotionCycling()
  // Re-check the Dashboard gates (DB-only on the fast path, so unconditional —
  // ent#479) and the brain-orb capability (a container read, still gated).
  await checkDashboardExists()
  if (agent.value?.status === 'running') {
    await checkBrainOrbCapability()
  }
  // #2153: same reconcile as onMounted — this hook is the KeepAlive path, and
  // handling it in one hook only is the #1672 bug class.
  reconcileDeepLinkVisibility()

  // DEPRECATED: Terminal tab hidden (candidate for removal)
  // if (activeTab.value === 'terminal') {
  //   nextTick(() => {
  //     if (terminalRef.value?.fit) {
  //       terminalRef.value.fit()
  //     }
  //   })
  // }
})

// onDeactivated fires when navigating away (component is cached, not destroyed)
onDeactivated(() => {
  // Stop polling when navigating away (but keep WebSocket connection alive)
  stopAllPolling()
  stopEmotionCycling()
})

// onUnmounted fires when component is actually destroyed
onUnmounted(() => {
  stopAllPolling()
  stopEmotionCycling()
})

// Overview tab (#1107): navigate to another tab, or open a specific execution
// in the Tasks tab (deep-link via ?execution= which TasksPanel consumes).
const handleOverviewNavigate = (tabId) => {
  // trinity-enterprise#887: a tab that became a Settings pane (info,
  // credentials, folders, access, guardrails) opens that pane, in one
  // navigation so the section rides with the tab.
  const target = TAB_ALIASES[tabId] || tabId
  if (!visibleTabs.value.some(t => t.id === target)) return
  if (target === 'settings' && LEGACY_TAB_SECTIONS[tabId]) {
    selectTab('settings', { query: { section: LEGACY_TAB_SECTIONS[tabId] } })
  } else {
    activeTab.value = target
  }
}

const handleOpenTask = (executionId) => {
  // #2900: one navigation for both keys — a tab write and a separate
  // `execution` write would cancel each other.
  selectTab('tasks', { query: { execution: executionId } })
}

// Handle item click from Info tab - switch to Tasks tab with prefilled message
const handleInfoItemClick = ({ type, text }) => {
  // Set the prefill message and switch to Tasks tab
  taskPrefillMessage.value = text
  activeTab.value = 'tasks'
  // Clear the prefill after a short delay so it can be used again
  nextTick(() => {
    setTimeout(() => {
      taskPrefillMessage.value = ''
    }, 100)
  })
}

// Handle create schedule from Tasks tab - switch to Schedules tab with prefilled message
const handleCreateSchedule = (message) => {
  // Set the prefill message and switch to Schedules tab
  schedulePrefillMessage.value = message
  activeTab.value = 'schedules'
  // Clear the prefill after a short delay so it can be used again
  nextTick(() => {
    setTimeout(() => {
      schedulePrefillMessage.value = ''
    }, 100)
  })
}

// Handle run-with-instructions from the Skills tab (Run / Edit & Run)
const handlePlaybookRunWithInstructions = (prefillText) => {
  // Check if this is a navigation request (one-click run completed)
  if (prefillText.startsWith('__NAVIGATE_TASKS__:')) {
    const executionId = prefillText.replace('__NAVIGATE_TASKS__:', '')
    // Navigate to Tasks tab with execution highlighted via query param
    // The TasksPanel will pick up the execution via the highlight-execution-id prop
    // (#2900: tab and execution in one navigation, as in handleOpenTask).
    selectTab('tasks', { query: { execution: executionId } })
    return
  }

  // Normal case: prefill the task input and switch to Tasks tab
  taskPrefillMessage.value = prefillText
  activeTab.value = 'tasks'
  // Clear the prefill after a short delay so it can be used again
  nextTick(() => {
    setTimeout(() => {
      taskPrefillMessage.value = ''
    }, 100)
  })
}
</script>

<style scoped>
/* Animated progress bar pulse effect */
@keyframes progress-pulse {
  0%, 100% {
    opacity: 1;
  }
  50% {
    opacity: 0.7;
  }
}

.animate-progress-pulse {
  animation: progress-pulse 2s ease-in-out infinite;
}

/* Shimmer effect for progress bars */
@keyframes shimmer {
  0% {
    background-position: -200% 0;
  }
  100% {
    background-position: 200% 0;
  }
}

.animate-shimmer {
  background: linear-gradient(
    90deg,
    transparent 0%,
    rgba(255, 255, 255, 0.3) 50%,
    transparent 100%
  );
  background-size: 200% 100%;
  animation: shimmer 2s ease-in-out infinite;
}
</style>
