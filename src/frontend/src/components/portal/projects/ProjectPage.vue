<!--
  One project (trinity-enterprise#661): what it is for, where it stands, who is
  on it, and my way back into it.

  Chats are private (ruling 5): only MY linked chats are listed, across every
  agent; other members' chats appear only as a count. "Work on it" reopens my
  newest chat with an agent, or starts one and links it; an agent whose owner
  has not approved it yet, or that is not on my own list, is shown and not
  offered (a hidden agent would be a mystery; a disabled one says why).

  The server answers a missing project and one I can't see identically, so the
  not-found copy never says which it was.

  The Overview is ONE layout (#3694): a main stack spanning two of three
  tracks and a side stack of one, `lg:items-start` on the wrapper (#3574) so
  an opened ask grows only its own column. Cards stack within their column, so
  a short card is simply followed by the next — no row-shaped gaps, and the
  narrow column never switches sides. The assignment is deliberate and pinned
  by `workspaceProjectsV4.mount.spec.js`:

    main: Continue · Where it stands · Work on it · Metrics · My chats
    side: Steward · Health · Needs you · Members · Agents & rooms

  trinity-enterprise#1233: a goal written as milestones gets one row per
  milestone ABOVE that grid, under the goal, with the latest health update
  above the list (ProjectMilestones). A row opens the Tasks tab filtered to
  it. A project without milestones shows exactly the Overview above; a person
  who can change the goal gets "Add milestones" beside Edit.

  trinity-enterprise#896: the Overview leads with Continue (my newest linked
  chat, or Start with the first agent, the others one click away — the first
  focusable control after the tabs), one dismissable line says how a project
  moves, and the Steward card replaces the bare header label. The goal, like
  every other agent-written text in the Workspace, renders as markdown through
  `PortalMarkdown` (#3692).

  trinity-enterprise#1235: a person starts and stops the project (P11). The
  header carries the state (Not started / Running / Stopped / Done / Archived)
  with who changed it and when, Start project / Stop project for edit rights,
  and the mode (Track / Propose / Auto) — a selector for edit rights, read-only
  for everyone else. Stopping asks first and names the runs still finishing;
  a stopped project says so above the tabs. In Propose and Auto the runs the
  steward proposed wait on the Overview, after "Where it stands".
-->
<template>
  <div class="mx-auto w-full max-w-5xl px-4 sm:px-8 py-6" data-testid="project-page">
    <SkeletonLoader v-if="view.state === 'loading'" :count="6" height="3rem" gap="0.75rem" />

    <div v-else-if="page.notFound" class="py-16 text-center" data-testid="project-not-found">
      <p class="text-base font-semibold text-gray-900 dark:text-gray-100">This project isn't available to you</p>
      <p class="mt-1.5 text-sm text-gray-600 dark:text-gray-300">It may have been removed, or you aren't a member. Ask the person who shared the link.</p>
      <BaseButton class="mt-4" variant="secondary" @click="$emit('back')">Back to Projects</BaseButton>
    </div>

    <LoadFailed
      v-else-if="view.state === 'failed'"
      title="Couldn't load this project"
      :message="page.error"
      :retrying="page.loading"
      @retry="load"
    />

    <div v-else class="space-y-6">
      <InlineError v-if="view.stale" :message="page.error" @dismiss="load" />

      <nav class="text-xs text-gray-500 dark:text-gray-400">
        <button type="button" class="hover:underline" @click="$emit('back')">Projects</button>
        <span aria-hidden="true"> / </span><span>{{ p.name }}</span>
      </nav>

      <!-- #4597: the header stacks at every width. Side by side, the action
           group sized to its one-line max-content width and squeezed the
           title and goal into a narrow column; on desktop it is its own
           right-aligned row above the title instead (mobile keeps it last). -->
      <header class="flex flex-col gap-4">
        <div class="min-w-0 flex-1 space-y-2">
          <div class="flex flex-wrap items-center gap-2">
            <h1 class="text-2xl font-bold text-gray-900 dark:text-gray-100 break-words">{{ p.name }}</h1>
            <BaseBadge :variant="STATE_BADGE[state] || 'neutral'" dot data-testid="project-state">{{ stateLabel(state) }}</BaseBadge>
            <BaseBadge v-if="!guest">{{ visibilityLabel(p.visibility) }}</BaseBadge>
            <BaseBadge v-else variant="info">Guest</BaseBadge>
            <BaseBadge v-if="!guest && !canSetMode" data-testid="project-mode">Mode: {{ modeLabel(mode) }}</BaseBadge>
          </div>
          <p v-if="!guest && (stateByWho || modeLine)" class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-500 dark:text-gray-400">
            <span v-if="stateByWho" data-testid="project-state-by">{{ stateByWho }}<template v-if="p.status_at">, <span :title="absolute(p.status_at)">{{ relative(p.status_at) }}</span></template></span>
            <span v-if="modeLine" data-testid="project-mode-hint">{{ modeLine }}</span>
          </p>
          <!-- #3692: the goal is markdown (people and agents write it so);
               the shared renderer sanitizes it the way chat content is. -->
          <div class="max-w-3xl text-sm text-gray-700 dark:text-gray-300" data-testid="project-goal">
            <PortalMarkdown :content="p.goal || ''" />
          </div>
          <p v-if="guest" class="text-xs text-gray-500 dark:text-gray-400" data-testid="project-guest-note">
            You've been invited to this project. You see your own chats and what's been shared with you.
          </p>
          <!-- trinity-enterprise#1132: my role on this project, and what it lets me do. -->
          <p v-if="!guest" class="max-w-3xl text-sm text-gray-600 dark:text-gray-300" data-testid="project-my-role">{{ roleLine(p, myEmail) }}</p>
          <!-- trinity-enterprise#1132 part 2: a company viewer asks the creator to join. -->
          <div v-if="!guest && join" class="flex flex-wrap items-center gap-2 text-sm" data-testid="project-join">
            <template v-if="join.kind === 'pending'">
              <span class="text-gray-700 dark:text-gray-300" data-testid="project-join-pending">Asked to join. Waiting on {{ join.waitingOn === myEmail ? 'you' : join.waitingOn }}.</span>
            </template>
            <template v-else>
              <span v-if="join.kind === 'declined'" class="text-gray-700 dark:text-gray-300" data-testid="project-join-declined">
                {{ p.created_by }} declined your request{{ join.reason ? `: ${join.reason}` : '.' }}
              </span>
              <BaseButton size="sm" variant="secondary" :loading="joining" loading-label="Asking…" data-testid="project-join-ask" @click="askToJoin">
                {{ join.kind === 'declined' ? 'Ask again' : 'Ask to join' }}
              </BaseButton>
            </template>
            <span v-if="joinError" class="text-xs text-status-danger-700 dark:text-status-danger-400" role="alert">{{ joinError }}</span>
          </div>
          <p v-if="!guest" class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-500 dark:text-gray-400">
            <span>Created by {{ p.created_by === myEmail ? 'you' : p.created_by }}</span>
            <a v-if="webLink(p.tracker_url)" :href="webLink(p.tracker_url)" target="_blank" rel="noopener noreferrer" class="text-action-primary-600 dark:text-action-primary-400 hover:underline">Tracker</a>
            <span :title="absolute(p.updated_at)">Updated {{ relative(p.updated_at) }}</span>
          </p>
        </div>
        <!-- #5090: one row from `sm` up, with a counted overflow menu for the
             actions that do not fit, so the name above stays put at every
             width and for every set of actions (ProjectHeaderActions). -->
        <ProjectHeaderActions :actions="headerActions" class="sm:order-first" data-testid="project-actions">
          <template #mode>
            <BaseSelect
              id="project-mode"
              :model-value="mode"
              variant="ghost"
              aria-label="Mode"
              data-testid="project-mode-select"
              @update:model-value="setMode"
            >
              <option v-if="!PROJECT_MODES.includes(mode)" :value="mode" disabled>Mode: Unknown</option>
              <option v-for="m in PROJECT_MODES" :key="m" :value="m">Mode: {{ modeLabel(m) }}</option>
            </BaseSelect>
          </template>
        </ProjectHeaderActions>
      </header>

      <InlineError v-if="actionError" :message="actionError" @dismiss="actionError = ''" />

      <!-- ent#1235: one line, only on a stopped project (T8: a message in an
           existing task chat still reaches its agent — said, not hidden). -->
      <div
        v-if="!guest && state === 'stopped'"
        class="rounded-lg bg-status-warning-100 px-4 py-3 text-sm text-status-warning-700 dark:bg-status-warning-500/16 dark:text-status-warning-300"
        role="status"
        data-testid="project-stopped-banner"
      >
        This project is stopped. Nothing new starts — no task run, and the steward isn't woken for it — until someone with edit rights starts it again. Runs already under way finish, and a message in an existing task chat still reaches its agent.
      </div>

      <!-- A bounded box: OverflowTabs sizes its "More" menu from its own width. -->
      <div v-if="!guest" class="w-full min-w-0">
        <OverflowTabs :tabs="TABS" :model-value="tab" data-testid="project-tabs" @update:model-value="tab = $event" />
      </div>

      <!-- ent#1234: the steward's kickoff plan waiting on a person, previewed whole;
           with an agent steward and no plan yet, how to get one. -->
      <ProjectPlanProposal
        v-if="!guest"
        v-show="tab === 'overview'"
        :project="p"
        :my-email="myEmail"
        @write-plan="editMilestone(null)"
      />

      <!-- ent#1233: the goal's milestones, directly under the goal on the Overview. -->
      <ProjectMilestones
        v-if="!guest && milestones.length"
        v-show="tab === 'overview'"
        :project="p"
        :my-email="myEmail"
        @open-milestone="openMilestone"
        @edit-milestone="editMilestone"
      />

      <ProjectTasks v-if="!guest && tab === 'tasks'" v-model:milestone-filter="taskMilestone" :labels="labels" :project="p" :project-id="p.id" @open-thread="(t) => $emit('open-thread', t)" :can-contribute="p.can?.contribute === true" :archived="Boolean(p.archived_at)" :my-email="myEmail" :members="p.members || []" :is-creator="p.my_role === 'creator'" />
      <ProjectLog v-if="!guest && tab === 'log'" :project="p" :project-id="p.id" :can-contribute="p.can?.contribute === true" :archived="Boolean(p.archived_at)" :my-email="myEmail" />
      <ProjectMaterial v-if="!guest && tab === 'material'" :project="p" :my-email="myEmail" :agents="usableAgents" />
      <ProjectRuns v-if="!guest && tab === 'runs'" :project-id="p.id" :agents="p.agents || []" />

      <div v-show="guest || tab === 'overview'" class="grid grid-cols-1 gap-4 lg:grid-cols-3 lg:items-start" data-testid="project-overview">
        <!-- ===================== main stack ===================== -->
        <div class="min-w-0 space-y-4 lg:col-span-2" data-testid="project-overview-main">
          <BaseCard data-testid="project-continue">
            <h2 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">Continue</h2>
            <template v-if="choice.primary">
              <div class="mt-2 flex flex-wrap items-center gap-3">
                <BaseButton
                  :loading="starting === choice.primary.agent"
                  loading-label="Opening…"
                  data-testid="project-continue-primary"
                  @click="workOn(choice.primary)"
                >{{ choice.primary.kind === 'reopen' ? `Continue with ${choice.primary.agent}` : `Start with ${choice.primary.agent}` }}</BaseButton>
                <p class="min-w-0 text-xs text-gray-500 dark:text-gray-400">{{ optionNote(choice.primary) }}</p>
              </div>
              <p v-if="choice.primary.kind === 'new' && !p.my_chats.length" class="mt-2 text-sm text-gray-600 dark:text-gray-300" data-testid="project-continue-empty">
                Start with {{ choice.primary.agent }}, and it will record what it does here.
              </p>
              <div v-if="choice.others.length" class="mt-3 flex flex-wrap items-center gap-2 text-xs text-gray-500 dark:text-gray-400">
                <span>Or with</span>
                <BaseButton
                  v-for="o in choice.others"
                  :key="o.agent"
                  size="sm"
                  variant="secondary"
                  :loading="starting === o.agent"
                  loading-label="Opening…"
                  :data-testid="`project-continue-other-${o.agent}`"
                  @click="workOn(o)"
                >{{ o.agent }}</BaseButton>
              </div>
            </template>
            <p v-else-if="!options.length" class="mt-2 text-sm text-gray-600 dark:text-gray-300">
              No agent can work on this project yet. {{ p.can?.manage_agents ? 'Add one in Members & access.' : 'Ask its creator to add one.' }}
            </p>
            <p v-else class="mt-2 text-sm text-gray-600 dark:text-gray-300">
              None of this project's agents is available to you yet — Work on it below says why.
            </p>
          </BaseCard>

          <!-- ent#896: how a project moves, said once — below Continue, so Continue stays the first control. -->
          <BaseCard v-if="!guest && !howItMovesDismissed" data-testid="project-how-it-moves">
            <div class="flex items-start gap-3 text-sm text-gray-700 dark:text-gray-300">
              <p class="min-w-0 flex-1">
                Chats linked to this project build it up: every turn tells the agent which project it is in, agents record decisions, deliverables and blockers in the <strong class="font-medium text-gray-900 dark:text-gray-100">Log</strong>, and the steward checks on it.
              </p>
              <BaseButton size="sm" variant="ghost" data-testid="project-how-it-moves-dismiss" @click="dismissHowItMoves">Got it</BaseButton>
            </div>
          </BaseCard>

          <ProjectRollupCard v-if="!guest" :project="p" @open-tasks="tab = 'tasks'" />

          <ProjectRunsWaiting
            v-if="!guest && mode !== 'track'"
            :project-id="p.id"
            :can-contribute="p.can?.contribute === true"
            :archived="Boolean(p.archived_at)"
            :my-email="myEmail"
          />

          <BaseCard data-testid="project-work-on-it">
            <h2 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">Work on it</h2>
            <p v-if="!options.length" class="mt-2 text-sm text-gray-600 dark:text-gray-300">
              No agent can work on this project yet. {{ p.can?.manage_agents ? 'Add one in Members & access.' : 'Ask its creator to add one.' }}
            </p>
            <ul class="mt-2 divide-y divide-gray-100 dark:divide-gray-750">
              <li v-for="o in options" :key="o.agent" class="flex items-center gap-3 py-2.5 text-sm" :data-testid="`work-on-${o.agent}`">
                <PortalAvatar :name="labelFor(o.agent)" :size="24" />
                <div class="min-w-0 flex-1">
                  <p class="font-medium text-gray-900 dark:text-gray-100 truncate">{{ o.agent }}</p>
                  <p class="text-xs text-gray-500 dark:text-gray-400">{{ optionNote(o) }}</p>
                </div>
                <BaseButton
                  v-if="o.kind === 'reopen' || o.kind === 'new'"
                  size="sm"
                  variant="secondary"
                  :loading="starting === o.agent"
                  loading-label="Opening…"
                  @click="workOn(o)"
                >{{ o.kind === 'reopen' ? 'Reopen' : 'New chat' }}</BaseButton>
              </li>
            </ul>
          </BaseCard>

          <ProjectMetricsCard v-if="!guest" :project="p" />

          <BaseCard data-testid="project-my-chats">
            <h2 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">My chats on this project</h2>
            <p v-if="!p.my_chats.length" class="mt-2 text-sm text-gray-600 dark:text-gray-300">
              None yet. Use Continue above, or open a chat and choose "Add to project".
            </p>
            <ul class="mt-2 max-h-80 overflow-y-auto divide-y divide-gray-100 dark:divide-gray-750">
              <li v-for="c in p.my_chats" :key="c.id" class="flex items-center gap-3 py-2 text-sm">
                <div class="min-w-0 flex-1">
                  <p class="truncate text-gray-900 dark:text-gray-100">{{ c.title || 'Untitled chat' }}</p>
                  <p class="text-xs text-gray-500 dark:text-gray-400">
                    {{ c.agent_name }} · <span :title="absolute(c.last_message_at)">{{ relative(c.last_message_at) }}</span>
                  </p>
                </div>
                <BaseButton size="sm" variant="secondary" @click="$emit('open-thread', { id: c.id, agent_name: c.agent_name })">Reopen</BaseButton>
              </li>
            </ul>
            <p v-if="p.others_chat_count" class="mt-3 border-t border-gray-100 dark:border-gray-750 pt-3 text-xs text-gray-500 dark:text-gray-400" data-testid="others-chat-count">
              Other members have <span class="tabular-nums">{{ p.others_chat_count }}</span> {{ p.others_chat_count === 1 ? 'chat' : 'chats' }} on this project. Chats are private: only the person who had a chat can see it.
            </p>
          </BaseCard>
        </div>

        <!-- ===================== side stack ===================== -->
        <div class="min-w-0 space-y-4" data-testid="project-overview-side">
          <ProjectStewardCard v-if="!guest" :project="p" :my-email="myEmail" :steward-outcome="store.stewardOutcomes[p.id] || null" :labels="labels" @open-stewarding="$emit('open-stewarding')" />
          <ProjectHealthCard v-if="!guest" :project="p" :my-email="myEmail" />
          <ProjectNeedsYouCard v-if="!guest" :project="p" @open-thread="(t) => $emit('open-thread', t)" />

          <BaseCard v-if="!guest" data-testid="project-members">
            <h2 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">Members</h2>
            <ul class="mt-2 space-y-1.5 text-sm">
              <li v-for="m in p.members" :key="m.email" class="flex items-center gap-2">
                <span class="min-w-0 flex-1 truncate text-gray-900 dark:text-gray-100">{{ m.email === myEmail ? 'You' : m.email }}</span>
                <BaseBadge>{{ m.role === 'creator' ? 'Creator' : 'Member' }}</BaseBadge>
              </li>
            </ul>
          </BaseCard>

          <BaseCard data-testid="project-agents">
            <h2 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">Agents</h2>
            <p v-if="!p.agents.length" class="mt-1 text-sm text-gray-600 dark:text-gray-300" data-testid="project-agents-empty">No agents yet.</p>
            <ul class="mt-2 space-y-1.5 text-sm">
              <li v-for="a in p.agents" :key="a.agent_name" class="flex items-center gap-2">
                <span class="min-w-0 flex-1 truncate text-gray-900 dark:text-gray-100">{{ a.agent_name }}</span>
                <BaseBadge :variant="AGENT_BADGE[a.state] || 'neutral'">{{ agentStateLabel(a.state) }}</BaseBadge>
              </li>
            </ul>
            <h2 class="mt-4 text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">Rooms I'm in</h2>
            <p v-if="!p.rooms.length" class="mt-1 text-sm text-gray-600 dark:text-gray-300">No rooms linked yet.</p>
            <ul class="mt-1 space-y-1.5 text-sm">
              <li v-for="r in p.rooms" :key="r.id">
                <button type="button" class="text-action-primary-600 dark:text-action-primary-400 hover:underline" @click="$emit('open-room', r.id)">{{ r.name || 'Untitled room' }}</button>
              </li>
            </ul>
          </BaseCard>
        </div>
      </div>

      <!-- A guest's single view carries what was shared with them. -->
      <ProjectMaterial v-if="guest" :project="p" guest :my-email="myEmail" />
    </div>

    <ProjectMembersModal
      v-if="page.data"
      v-model="membersOpen"
      :project="page.data"
      :my-email="myEmail"
      :roster-agents="rosterAgents"
      :owned-agents="ownedAgents"
    />
    <ProjectCreateModal
      v-if="page.data"
      v-model="editOpen"
      :project="page.data"
      :my-email="myEmail"
      :agents="rosterAgents"
    />
    <ProjectMilestoneModal
      v-if="page.data && p.can?.edit"
      v-model="milestoneModal.open"
      :project-id="p.id"
      :milestone="milestoneModal.milestone"
      :count="milestones.length"
    />
    <ConfirmDialog
      v-model:visible="archiveConfirm"
      title="Archive this project?"
      message="It stays readable and its chats stay yours, but nothing new can be linked and agents stop getting its context. You can restore it later."
      confirm-text="Archive"
      cancel-text="Keep it open"
      variant="warning"
      @confirm="archive"
    />
    <ConfirmDialog
      v-model:visible="stopConfirm"
      title="Stop this project?"
      :message="stopMessage(p)"
      confirm-text="Stop project"
      cancel-text="Keep it running"
      variant="warning"
      @confirm="stopProject"
    />
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseSelect from '@/components/base/BaseSelect.vue'
import SkeletonLoader from '@/components/SkeletonLoader.vue'
import LoadFailed from '@/components/LoadFailed.vue'
import InlineError from '@/components/InlineError.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import PortalAvatar from '@/components/portal/PortalAvatar.vue'
import PortalMarkdown from '@/components/portal/PortalMarkdown.vue'
import ProjectMembersModal from './ProjectMembersModal.vue'
import ProjectCreateModal from './ProjectCreateModal.vue'
import ProjectTasks from './ProjectTasks.vue'
import ProjectLog from './ProjectLog.vue'
import ProjectMaterial from './ProjectMaterial.vue'
import ProjectRuns from './ProjectRuns.vue'
import ProjectHealthCard from './ProjectHealthCard.vue'
import ProjectRollupCard from './ProjectRollupCard.vue'
import ProjectMetricsCard from './ProjectMetricsCard.vue'
import ProjectNeedsYouCard from './ProjectNeedsYouCard.vue'
import ProjectStewardCard from './ProjectStewardCard.vue'
import ProjectPlanProposal from './ProjectPlanProposal.vue'
import ProjectRunsWaiting from './ProjectRunsWaiting.vue'
import ProjectMilestones from './ProjectMilestones.vue'
import ProjectMilestoneModal from './ProjectMilestoneModal.vue'
import ProjectHeaderActions from './ProjectHeaderActions.vue'
import OverflowTabs from '@/components/OverflowTabs.vue'
import { useProjectsStore } from '@/stores/projects'
import { useClientPortalStore } from '@/stores/clientPortal'
import { viewState } from '@/utils/loadingState'
import { webLink } from '@/utils/webLink'
import { formatRelativeTime, formatLocalDateTime } from '@/utils/timestamps'
import {
  visibilityLabel, agentStateLabel, workOnItOptions, continueChoice,
  projectErrorMessage, HOW_IT_MOVES_KEY, roleLine, joinRequestState,
  STATE_BADGE, PROJECT_MODES, projectState, stateLabel, stateBy, lifecycleActions, stopMessage,
  projectMode, modeLabel, modeHint,
} from './projectsUtils'
import { agentLabels, agentLabelOf } from '../portalInbox'

const AGENT_BADGE = { active: 'success', pending: 'warning', declined: 'neutral' }

const props = defineProps({
  projectId: { type: String, required: true },
  myEmail: { type: String, default: '' },
})
const emit = defineEmits(['back', 'open-thread', 'open-room', 'open-stewarding'])

const store = useProjectsStore()
const portal = useClientPortalStore()
// #5069: an agent's avatar tile takes its display label, like the sidebar
// and the header (#4518), so one agent draws one tile everywhere.
const labels = computed(() => agentLabels(portal.agents))
const labelFor = (name) => agentLabelOf(labels.value, name)
const membersOpen = ref(false)
const editOpen = ref(false)
const TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'tasks', label: 'Tasks' },
  { id: 'log', label: 'Log' },
  { id: 'material', label: 'Files & reports' },
  { id: 'runs', label: 'Runs' },
]
const tab = ref('overview')
// ent#1233: the Tasks tab's milestone filter ('' all · 'none' · a milestone id).
const taskMilestone = ref('')
const archiveConfirm = ref(false)
const stopConfirm = ref(false)
const lifecycleBusy = ref(false)
const actionError = ref('')
const starting = ref('')

const page = computed(() => store.pageState(props.projectId))
const view = computed(() => viewState({
  hasLoaded: page.value.loaded, error: page.value.error, count: page.value.data ? 1 : 0,
}))
const p = computed(() => page.value.data || { members: [], agents: [], my_chats: [], rooms: [] })
const rosterAgents = computed(() => portal.agents.map((a) => a.name))
const guest = computed(() => p.value.guest === true)
// ent#1235: the lifecycle and the mode, read tolerantly (an unknown value offers nothing).
const state = computed(() => projectState(p.value))
const stateByWho = computed(() => stateBy(p.value, props.myEmail))
const lifecycle = computed(() => lifecycleActions(p.value))
const mode = computed(() => projectMode(p.value))
const canSetMode = computed(() => !guest.value && p.value.can?.edit === true && !p.value.archived_at)
const modeLine = computed(() => modeHint(mode.value))
// trinity-enterprise#1233: the goal's milestones, and the one dialog that edits them.
const milestones = computed(() => (guest.value ? [] : p.value.milestones || []))
const milestoneModal = ref({ open: false, milestone: null })
function editMilestone(m) { milestoneModal.value = { open: true, milestone: m || null } }
function openMilestone(id) {
  taskMilestone.value = id
  tab.value = 'tasks'
}
// trinity-enterprise#1132 part 2: Ask to join.
const join = computed(() => joinRequestState(p.value))
const joining = ref(false)
const joinError = ref('')
async function askToJoin() {
  joining.value = true
  joinError.value = ''
  try {
    await store.requestToJoin(p.value.id)
  } catch (err) {
    joinError.value = projectErrorMessage(err)
  } finally {
    joining.value = false
  }
}
// The project's active agents this person can use — where "Add from…" looks.
const usableAgents = computed(() => (p.value.agents || [])
  .filter((a) => a.state === 'active' && rosterAgents.value.includes(a.agent_name)).map((a) => a.agent_name))
const ownedAgents = computed(() => portal.agents.filter((a) => a.owned).map((a) => a.name))
const options = computed(() => workOnItOptions(p.value, rosterAgents.value))
const choice = computed(() => continueChoice(options.value))

// A per-browser convenience, never state: the line is explanation, not data.
function readDismissed() {
  try { return localStorage.getItem(HOW_IT_MOVES_KEY) === '1' } catch { return false }
}
const howItMovesDismissed = ref(readDismissed())
function dismissHowItMoves() {
  howItMovesDismissed.value = true
  try { localStorage.setItem(HOW_IT_MOVES_KEY, '1') } catch { /* private window: shown again next time */ }
}

function load() { return store.fetchProject(props.projectId) }
watch(() => props.projectId, load, { immediate: true })

const relative = (t) => (t ? formatRelativeTime(t) : '')
const absolute = (t) => (t ? formatLocalDateTime(t) : '')

function optionNote(o) {
  if (o.kind === 'reopen') return `Your chat "${o.chat.title || 'Untitled chat'}" · ${relative(o.chat.last_message_at)}`
  if (o.kind === 'new') return 'Starts a new chat in this project'
  if (o.kind === 'pending') return 'Waiting for its owner to approve'
  if (o.kind === 'archived') return 'The project is archived, so new chats can’t be added'
  return 'Not on your list, so you can’t chat with it. Ask its owner for access.'
}

async function workOn(o) {
  actionError.value = ''
  if (o.kind === 'reopen') {
    emit('open-thread', { id: o.chat.id, agent_name: o.agent })
    return
  }
  starting.value = o.agent
  try {
    const session = await portal.createSession(o.agent)
    const sid = session.id || session.session_id
    await store.link(props.projectId, 'thread', sid)
    emit('open-thread', { id: sid, agent_name: o.agent })
  } catch (err) {
    actionError.value = projectErrorMessage(err)
  } finally {
    starting.value = ''
  }
}

async function guarded(fn) {
  actionError.value = ''
  try { await fn() } catch (err) { actionError.value = projectErrorMessage(err) }
}
async function lifecycleVerb(fn) {
  lifecycleBusy.value = true
  try { await guarded(fn) } finally { lifecycleBusy.value = false }
}
const startProject = () => lifecycleVerb(() => store.startProject(props.projectId))
const stopProject = () => lifecycleVerb(() => store.stopProject(props.projectId))
const markDone = () => guarded(() => store.update(props.projectId, { status: 'done' }))
const setMode = (m) => guarded(() => store.setMode(props.projectId, m))
const archive = () => guarded(() => store.setArchived(props.projectId, true))
const restore = () => guarded(() => store.setArchived(props.projectId, false))

// #5090: the header's actions in row order, each with the handler its button
// always had. Ids name slots, not verbs (Start/Stop, Archive/Restore), so a
// state flip patches the focused button in place. The lifecycle verb is the
// view's primary action, so it is `pinned` and never moves to the overflow
// menu; the Mode select is `keep`, the last to move — only when it does not
// fit even beside the primary and the trigger, and then the same select sits
// in the menu.
const headerActions = computed(() => {
  const list = []
  const primary = lifecycle.value.primary
  if (primary) {
    const stop = primary.verb === 'stop'
    list.push({
      id: 'lifecycle', pinned: true, label: primary.label, variant: stop ? 'secondary' : 'primary',
      loading: lifecycleBusy.value, loadingLabel: stop ? 'Stopping…' : 'Starting…', testid: `project-${primary.verb}`,
      run: () => (stop ? (stopConfirm.value = true) : startProject()),
    })
  }
  if (lifecycle.value.markDone) list.push({ id: 'mark-done', label: 'Mark done', variant: 'ghost', testid: 'project-mark-done', run: markDone })
  if (canSetMode.value) list.push({ id: 'mode', slot: true, keep: true })
  const editable = p.value.can?.edit && !p.value.archived_at
  if (editable) list.push({ id: 'edit', label: 'Edit', variant: 'ghost', testid: 'project-edit', run: () => { editOpen.value = true } })
  if (!guest.value && editable && !milestones.value.length && p.value.steward?.kind !== 'agent') {
    list.push({ id: 'milestones', label: 'Add milestones', variant: 'ghost', testid: 'project-milestones-start', run: () => editMilestone(null) })
  }
  if (!guest.value) list.push({ id: 'members', label: 'Members & access', variant: 'secondary', testid: 'project-members-open', run: () => { membersOpen.value = true } })
  if (p.value.can?.archive) {
    const archived = Boolean(p.value.archived_at)
    list.push({
      id: 'archive', label: archived ? 'Restore' : 'Archive', variant: 'ghost',
      testid: archived ? 'project-restore' : 'project-archive',
      run: () => (archived ? restore() : (archiveConfirm.value = true)),
    })
  }
  return list
})
</script>
