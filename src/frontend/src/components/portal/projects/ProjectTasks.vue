<!--
  A project's task list (trinity-enterprise#661 v2.1).

  The ent#673 task fields, grouped the way the steward reads them: open,
  awaiting verification, done. Members add tasks and change them; agents do
  the same through their tools. The rules are the server's — this surface only
  offers what makes sense: a done task offers "Reopen" and nothing else.

  trinity-enterprise#896: the verification rule is stated where it applies —
  an agent's completion claim waits in "Awaiting verification" until a person
  (or the steward agent) confirms it — and each such row carries Confirm for
  people who may (contributors on a live project). Objectives and task-log
  bodies render as markdown through the shared renderer (#3692).

  trinity-enterprise#1133: contributors edit the title, objective and
  definition of done in the same form, with one Save and one dirty path; each
  change leaves a line in the task's log. The read-only objective / DoD blocks
  show only when those fields are not offered (a viewer, an archived project,
  or a done task), so a contributor never reads the same text twice.

  trinity-enterprise#957: the same tasks as a board — List | Board, remembered
  per person. The board is a second VIEW: it opens the same task dialog, sends
  the same status change and obeys the same rules; a move is one gesture. Under
  the width the columns need, the list renders and the choice is kept. The
  tasks are re-read while the tab is looked at (every 20 s, and when the window
  comes back), in both views, without a re-draw.

  #867: contributors change a task's owner here — blank clears it.
  trinity-enterprise#1240: the GitHub issues and PRs the work happens in sit
  under the objective (ProjectTaskRefs); a row shows a ref count only.
  trinity-enterprise#1155: the owner is picked from the project's own people
  (must-pick, over `GET /projects/{id}/people?purpose=owner`); a `role:<id>`
  owner and the owner already on the task are still taken as typed. Rows and
  the detail name the owner.

  trinity-enterprise#1232: a task's shape. A subtask sits under its parent, a
  parent shows its done/total, and a task that waits on other tasks says
  "Waiting on T-NNN" — derived, never the Blocked status. Rows and the detail
  name who created the task and who it is for. A task for a person offers no
  Start. The form edits the parent (blank clears it) and the tasks it waits on;
  the server's refusal, a circle with its path included, lands under the field.

  trinity-enterprise#1235: "Needs my go" holds a task, so the steward's start
  becomes a proposal a person approves — any contributor sets or clears it.
  A task the steward rejected twice says it needs a decision, and why. A run
  under way on a task is named on its row and in its detail, and Start says
  why it is not offered on a project that isn't running.

  trinity-enterprise#1233: on a project whose goal has milestones, a Milestone
  filter (v-model `milestoneFilter`, set by a milestone row on the Overview)
  narrows both views, the board can be grouped by milestone (one lane per
  milestone, status columns in each), and the forms set a task's milestone.
-->
<template>
  <div ref="rootEl" class="space-y-4" data-testid="project-tasks">
    <div class="flex items-center gap-3">
      <h2 class="text-base font-semibold text-gray-900 dark:text-gray-100">Tasks</h2>
      <!-- Kept in the row when the board does not fit, so nothing beside it moves. -->
      <BaseSegmented
        :model-value="tasksView"
        :options="VIEW_OPTIONS"
        aria-label="Tasks view"
        :class="fits ? '' : 'invisible'"
        data-testid="project-tasks-view"
        @update:model-value="setView"
      />
      <span class="flex-1"></span>
      <BaseSelect
        v-if="showBoard && milestones.length && !milestoneFilter"
        id="project-tasks-group"
        v-model="groupBy"
        size="sm"
        aria-label="Group the board by"
        data-testid="project-tasks-group"
      >
        <option value="status">Group: status</option>
        <option value="milestone">Group: milestone</option>
      </BaseSelect>
      <BaseSelect
        v-if="milestones.length"
        id="project-tasks-milestone"
        :model-value="milestoneFilter"
        size="sm"
        aria-label="Milestone"
        data-testid="project-tasks-milestone"
        @update:model-value="$emit('update:milestoneFilter', $event)"
      >
        <option value="">All milestones</option>
        <option v-for="m in milestones" :key="m.id" :value="m.id">{{ m.name }}</option>
        <option value="none">No milestone</option>
      </BaseSelect>
      <BaseButton v-if="canContribute && !archived" size="sm" data-testid="project-task-new" @click="openCreate">New task</BaseButton>
    </div>
    <!-- trinity-enterprise#1132: the withheld control, said where it would be. -->
    <p v-if="withheld" class="text-xs text-gray-600 dark:text-gray-300" data-testid="project-tasks-withheld">{{ withheld }}</p>

    <SkeletonLoader v-if="view.state === 'loading'" :count="4" height="3rem" gap="0.5rem" />
    <LoadFailed
      v-else-if="view.state === 'failed'"
      title="Couldn't load the tasks"
      :message="state.error"
      dense
      @retry="load"
    />
    <template v-else>
      <InlineError v-if="view.stale && !quietMiss" :message="state.error" @dismiss="load" />
      <template v-if="showBoard">
        <template v-if="lanes">
          <section v-for="lane in lanes" :key="lane.key" class="space-y-2" :data-testid="`project-board-lane-${lane.key}`">
            <h3 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">
              {{ lane.label }} <span class="tabular-nums">· {{ lane.rows.length }}</span>
            </h3>
            <ProjectTaskBoard
              :columns="lane.columns"
              :can-move="canConfirm"
              :can-confirm="canConfirm"
              :can-create="canConfirm"
              :hints="lane === lanes[0] ? boardHints : {}"
              :labels="labels"
              @open="openTask"
              @move="onBoardMove"
              @set-status="onSetStatus"
              @confirm="onBoardConfirm"
              @new="openCreate"
              @busy="boardBusy = $event"
            />
          </section>
        </template>
        <ProjectTaskBoard
          v-else
          :columns="columns"
          :can-move="canConfirm"
          :can-confirm="canConfirm"
          :can-create="canConfirm"
          :hints="boardHints"
          :labels="labels"
          @open="openTask"
          @move="onBoardMove"
          @set-status="onSetStatus"
          @confirm="onBoardConfirm"
          @new="openCreate"
          @busy="boardBusy = $event"
        />
        <!-- One reserved line: what the last move wrote. Failures are below, and stay. -->
        <p class="flex min-h-[1.75rem] items-center gap-2 text-xs text-gray-600 dark:text-gray-300" role="status" data-testid="project-board-status">
          <template v-if="moveNotice">
            <span>{{ moveNotice.text }}</span>
            <BaseButton v-if="moveNotice.evidence" size="sm" variant="ghost" data-testid="project-board-evidence" @click="openTask(moveNotice.taskId)">Add evidence</BaseButton>
          </template>
          <template v-else-if="canConfirm">Drag a card to a column, or focus its title and press ← → then Enter.</template>
        </p>
      </template>
      <template v-else>
      <p v-if="view.state === 'empty'" class="rounded-lg border border-dashed border-gray-300 dark:border-gray-700 p-6 text-center text-sm text-gray-600 dark:text-gray-300" data-testid="project-tasks-empty">
        No tasks yet. Add the first one, or ask an agent on the project to break the goal into tasks.
      </p>
      <p v-else-if="milestoneFilter && !visibleRows.length" class="rounded-lg border border-dashed border-gray-300 dark:border-gray-700 p-6 text-center text-sm text-gray-600 dark:text-gray-300" data-testid="project-tasks-milestone-empty">
        {{ milestoneFilter === 'none' ? 'Every task belongs to a milestone.' : 'No tasks under this milestone yet. Add one, or move a task here from its detail.' }}
      </p>
      <section v-for="g in groups" v-show="g.rows.length" :key="g.key" class="space-y-1.5">
        <h3 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">
          {{ g.label }} <span class="tabular-nums">· {{ g.rows.length }}</span>
        </h3>
        <p v-if="g.key === 'verifying' && g.rows.length" class="text-xs text-gray-600 dark:text-gray-300" data-testid="project-tasks-verification-rule">
          {{ rule }} Open a task to see its evidence{{ canConfirm ? ', then Confirm' : '' }}.
        </p>
        <ul class="divide-y divide-gray-100 dark:divide-gray-750 rounded-lg border border-gray-200 dark:border-gray-750 bg-white dark:bg-gray-800">
          <li v-for="t in g.rows" :key="t.id" class="flex items-center gap-2 pr-2">
            <button
              type="button"
              class="flex min-w-0 flex-1 items-center gap-3 py-2.5 text-left hover:bg-gray-50 dark:hover:bg-gray-750 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
              :class="t.parent ? 'pl-8 pr-3' : 'px-3'"
              :data-testid="`project-task-${t.id}`"
              @click="openTask(t.id)"
            >
              <span class="font-mono text-xs text-gray-500 dark:text-gray-400 tabular-nums">{{ t.id }}</span>
              <span v-if="t.parent" class="sr-only">Subtask of {{ t.parent }}</span>
              <span class="min-w-0 flex-1 truncate text-sm text-gray-900 dark:text-gray-100">{{ t.title }}</span>
              <span
                v-if="t.refs && t.refs.length"
                class="inline-flex items-center gap-0.5 text-xs text-gray-500 dark:text-gray-400 tabular-nums"
                :title="`${t.refs.length} GitHub ${t.refs.length === 1 ? 'issue or PR' : 'issues and PRs'}`"
                :data-testid="`project-task-refs-${t.id}`"
              ><svg class="h-3.5 w-3.5" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M8.5 11.5a3 3 0 0 0 4.2 0l2.6-2.6a3 3 0 0 0-4.2-4.2l-.9.9M11.5 8.5a3 3 0 0 0-4.2 0l-2.6 2.6a3 3 0 0 0 4.2 4.2l.9-.9" stroke-linecap="round" /></svg>{{ t.refs.length }}</span>
              <BaseBadge v-if="t.priority === 'p1'" variant="urgent">P1</BaseBadge>
              <BaseBadge v-if="subtaskLabel(t)" size="sm" variant="neutral">{{ subtaskLabel(t) }}</BaseBadge>
              <BaseBadge v-if="waitingLabel(t)" size="sm" variant="neutral">{{ waitingLabel(t) }}</BaseBadge>
              <BaseBadge v-if="t.needs_go" size="sm" variant="warning" :data-testid="`project-task-needs-go-${t.id}`">Needs a go</BaseBadge>
              <BaseBadge v-if="liveRun(t)" size="sm" :variant="RUN_BADGE[liveRun(t).state] || 'neutral'" :data-testid="`project-task-run-${t.id}`">{{ runLabel(liveRun(t)) }}</BaseBadge>
              <BaseBadge v-if="t.closed_without_claim" size="sm" variant="warning">Done without a done claim</BaseBadge>
              <span v-if="assignedLabel(t)" class="hidden sm:inline max-w-[10rem] truncate text-xs text-gray-500 dark:text-gray-400">{{ assignedLabel(t, ownerLabel) }}</span>
              <span v-if="creatorOf(t)" class="hidden md:inline max-w-[10rem] truncate text-xs text-gray-500 dark:text-gray-400">by {{ creatorOf(t) }}</span>
              <span v-if="!milestoneFilter && milestoneName(milestones, t.milestone)" class="hidden lg:inline max-w-[10rem] truncate text-xs text-gray-500 dark:text-gray-400" :data-testid="`project-task-milestone-${t.id}`">{{ milestoneName(milestones, t.milestone) }}</span>
              <BaseBadge :variant="TASK_STATUS_BADGE[t.status] || 'neutral'">{{ taskStatusLabel(t.status) }}</BaseBadge>
            </button>
            <BaseButton
              v-if="g.key === 'verifying' && canConfirm"
              size="sm"
              variant="secondary"
              :loading="t.id in inflight"
              loading-label="Confirming…"
              :data-testid="`project-task-confirm-${t.id}`"
              @click="confirmDone(t)"
            >Confirm</BaseButton>
          </li>
        </ul>
      </section>
      </template>
      <InlineError v-if="moveError" :message="moveError" data-testid="project-task-move-error" @dismiss="moveError = ''" />
    </template>

    <!-- Done without a wait for verification: asked first, by mouse and keyboard
         alike, and the reason is required. Nothing checked this work, and an
         agent reading the project sees only the log — so the log must say why. -->
    <BaseModal :model-value="Boolean(askDone)" labelledby="task-done-title" :close-on-backdrop="false" @update:model-value="(v) => { if (!v) askDone = null }">
      <form v-if="askDone" class="space-y-4" data-testid="project-task-done-ask" @submit.prevent="confirmAskDone">
        <h2 id="task-done-title" class="text-lg font-semibold text-gray-900 dark:text-gray-100">Mark {{ askDone.id }} done?</h2>
        <p class="text-sm text-gray-600 dark:text-gray-300">
          “{{ askDone.title }}” has not waited for verification, so nothing has checked the work.
          {{ askDone.agent ? `It is assigned to the agent ${askDone.agent}, which will treat it as finished.` : 'Agents on the project will treat it as finished.' }}
        </p>
        <BaseTextarea
          id="task-done-note"
          v-model="doneNote"
          label="Why is it done?"
          :rows="3"
          :error="doneNoteError"
          placeholder="Where the result is, or why the task is no longer needed"
          help="Added to the task's log with the change, where the agents on the project read it."
          data-testid="project-task-done-note"
        />
        <div class="flex justify-end gap-2">
          <BaseButton variant="secondary" data-testid="project-task-done-cancel" @click="askDone = null">Cancel</BaseButton>
          <BaseButton type="submit" data-testid="project-task-done-confirm">Mark done</BaseButton>
        </div>
      </form>
    </BaseModal>

    <!-- New task -->
    <BaseModal v-model="createOpen" labelledby="task-create-title" :close-on-backdrop="false">
      <form class="space-y-4" @submit.prevent="create">
        <h2 id="task-create-title" class="text-lg font-semibold text-gray-900 dark:text-gray-100">New task</h2>
        <BaseInput id="task-title" v-model="form.title" label="Title" :error="formError.title" placeholder="Draft the launch brief" />
        <BaseTextarea id="task-objective" v-model="form.objective" label="Objective (optional)" :rows="2" :error="formError.objective" />
        <BaseTextarea id="task-dod" v-model="form.done_definition" label="Definition of done (optional)" :rows="3" mono placeholder="- [ ] Brief reviewed by two leads" :error="formError.done_definition" />
        <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <BasePeopleInput
            id="task-owner"
            ref="createOwnerField"
            v-model="form.owner"
            v-model:picked="createPicked"
            mode="pick"
            label="Owner (optional)"
            placeholder="Type a name or email"
            :fetch="ownerLookup"
            :no-match="noOwnerMatch"
            :accept-text="isRoleOwner"
          />
          <BaseSelect id="task-priority" v-model="form.priority" label="Priority">
            <option value="p1">P1 — high</option>
            <option value="p2">P2 — normal</option>
            <option value="p3">P3 — low</option>
          </BaseSelect>
        </div>
        <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <BaseInput id="task-parent-new" v-model="form.parent" label="Subtask of (optional)" placeholder="T-001" :error="formError.parent" help="One level deep." data-testid="project-task-parent-new" />
          <BaseInput id="task-blocked-by-new" v-model="form.blocked_by" label="Waits on (optional)" placeholder="T-002, T-004" :error="formError.blocked_by" help="Tasks that must be done first." data-testid="project-task-blocked-by-new" />
        </div>
        <BaseSelect v-if="milestones.length" id="task-milestone-new" v-model="form.milestone" label="Milestone (optional)" :error="formError.milestone" data-testid="project-task-milestone-new">
          <option value="">No milestone</option>
          <option v-for="m in milestones" :key="m.id" :value="m.id">{{ m.name }}</option>
        </BaseSelect>
        <BaseToggle v-model="form.for_person" label="A person does this task, not an agent (pick its owner)" data-testid="project-task-for-person-new" />
        <InlineError v-if="actionError" :message="actionError" @dismiss="actionError = ''" />
        <div class="flex justify-end gap-2">
          <BaseButton variant="secondary" @click="createOpen = false">Cancel</BaseButton>
          <BaseButton type="submit" :loading="busy" loading-label="Adding…" data-testid="project-task-create">Add task</BaseButton>
        </div>
      </form>
    </BaseModal>

    <!-- One task -->
    <BaseModal
      v-model="taskOpen"
      labelledby="task-detail-title"
      panel-class="relative w-full max-w-2xl rounded-lg bg-white p-6 shadow-xl dark:bg-gray-800 max-h-[90vh] overflow-y-auto"
    >
      <div v-if="task" class="space-y-4" data-testid="project-task-detail">
        <div class="flex flex-wrap items-center gap-2">
          <span class="font-mono text-sm text-gray-500 dark:text-gray-400">{{ task.id }}</span>
          <h2 id="task-detail-title" class="min-w-0 flex-1 text-lg font-semibold text-gray-900 dark:text-gray-100 break-words">{{ task.title }}</h2>
          <BaseBadge :variant="TASK_STATUS_BADGE[task.status] || 'neutral'">{{ taskStatusLabel(task.status) }}</BaseBadge>
        </div>
        <dl class="grid grid-cols-2 gap-x-4 gap-y-1 text-sm sm:grid-cols-4">
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Owner</dt><dd class="truncate text-gray-900 dark:text-gray-100">{{ task.owner ? ownerLabel(task.owner) : '—' }}</dd></div>
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Agent</dt><dd class="truncate text-gray-900 dark:text-gray-100">{{ task.agent || '—' }}</dd></div>
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Priority</dt><dd class="uppercase text-gray-900 dark:text-gray-100">{{ task.priority }}</dd></div>
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Updated</dt><dd class="text-gray-900 dark:text-gray-100" :title="formatLocalDateTime(task.updated_at)">{{ formatRelativeTime(task.updated_at) }}</dd></div>
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Created by</dt><dd class="truncate text-gray-900 dark:text-gray-100" data-testid="project-task-creator">{{ creatorOf(task) || '—' }}</dd></div>
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Subtask of</dt><dd class="font-mono text-gray-900 dark:text-gray-100">{{ task.parent || '—' }}</dd></div>
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Subtasks</dt><dd class="tabular-nums text-gray-900 dark:text-gray-100">{{ subtaskLabel(task) || '—' }}</dd></div>
          <div><dt class="text-xs text-gray-500 dark:text-gray-400">Waits on</dt><dd class="truncate font-mono text-gray-900 dark:text-gray-100">{{ (task.blocked_by || []).join(', ') || '—' }}</dd></div>
          <div v-if="milestones.length"><dt class="text-xs text-gray-500 dark:text-gray-400">Milestone</dt><dd class="truncate text-gray-900 dark:text-gray-100" data-testid="project-task-milestone">{{ milestoneName(milestones, task.milestone) || '—' }}</dd></div>
        </dl>
        <p v-if="waitingLabel(task)" class="text-sm text-gray-600 dark:text-gray-300" data-testid="project-task-waiting">
          {{ waitingLabel(task) }} — it is ready once {{ task.waiting_for.length === 1 ? 'that task is' : 'those tasks are' }} done.
        </p>
        <!-- ent#1235: rejected twice — a person decides, and the page says why. -->
        <p v-if="task.needs_decision" class="text-sm text-status-warning-700 dark:text-status-warning-400" data-testid="project-task-needs-decision">
          Needs a decision. {{ needsDecisionReason(task) }}
        </p>
        <p v-if="task.run" class="text-sm text-gray-600 dark:text-gray-300" data-testid="project-task-live-run">
          Run {{ task.run.id }}<template v-if="task.run.agent_name"> on {{ task.run.agent_name }}</template>: {{ runLabel(task.run) }}<template v-if="task.run.started_at">, started <span :title="formatLocalDateTime(task.run.started_at)">{{ formatRelativeTime(task.run.started_at) }}</span></template>.
        </p>
        <div v-if="canContribute && !archived && !task.for_person && task.status !== 'done'" class="space-y-1" data-testid="project-task-needs-go">
          <BaseToggle
            :model-value="Boolean(task.needs_go)"
            :disabled="holding"
            label="Needs my go"
            aria-label="Needs my go before an agent starts this task"
            @update:model-value="setNeedsGo"
          />
          <p class="text-xs text-gray-500 dark:text-gray-400">When the steward starts this task, the run waits for a person's go first.</p>
        </div>
        <p v-if="task.closed_without_claim" class="text-sm text-gray-600 dark:text-gray-300" data-testid="project-task-closed-without-claim">
          Done without its agent's done claim: {{ UNCLAIMED_MEANING }}
        </p>
        <p v-if="(task.blockers_closed_without_claim || []).length" class="text-sm text-gray-600 dark:text-gray-300" data-testid="project-task-blockers-unclaimed">
          {{ task.blockers_closed_without_claim.join(', ') }} {{ task.blockers_closed_without_claim.length === 1 ? 'was' : 'were' }} done without a done claim: {{ UNCLAIMED_MEANING }}
        </p>
        <p v-if="subtaskLabel(task)" class="text-xs text-gray-600 dark:text-gray-300">Finishing every subtask does not finish this task: mark it done yourself.</p>
        <div v-if="task.objective && showRead">
          <h3 class="text-xs font-semibold text-gray-500 dark:text-gray-400">Objective</h3>
          <div class="mt-1 text-sm text-gray-800 dark:text-gray-200" data-testid="project-task-objective"><PortalMarkdown :content="task.objective" /></div>
        </div>
        <div v-if="task.done_definition && showRead"><h3 class="text-xs font-semibold text-gray-500 dark:text-gray-400">Definition of done</h3><p class="mt-1 whitespace-pre-line font-mono text-xs text-gray-800 dark:text-gray-200">{{ task.done_definition }}</p></div>

        <!-- trinity-enterprise#1240: the GitHub issues and PRs this work happens in. -->
        <ProjectTaskRefs
          :project-id="projectId"
          :task-id="task.id"
          :refs="task.refs || []"
          :evidence="task.evidence || []"
          :can-edit="canContribute && !archived && !locked"
          :verifying="task.status === 'pending-verification'"
          @changed="onRefsChanged"
        />

        <!-- trinity-enterprise#1193: this task's briefs, for the agent working it. -->
        <ProjectContext
          :project-id="projectId"
          :task-id="task.id"
          :items="(task.context || []).filter((c) => c.kind === 'project-file')"
          :can-contribute="canContribute"
          :archived="archived"
          :my-email="myEmail"
          :is-creator="isCreator"
          :limits="project?.context_limits || null"
          @changed="refreshTask"
        />

        <!-- trinity-enterprise#1195: pick the agent, see what it gets, start the task's chat. -->
        <p v-if="task.for_person" class="text-sm text-gray-600 dark:text-gray-300" data-testid="project-task-for-person">
          This task is for a person: {{ task.owner ? ownerLabel(task.owner) : 'its owner' }} does it, so no agent is started for it.
        </p>
        <ProjectTaskStart
          v-if="canContribute && !task.for_person"
          :project-id="projectId"
          :task-id="task.id"
          :can-contribute="canContribute"
          :archived="archived"
          :project-state="project ? projectState(project) : ''"
          @open-thread="openThread"
        />

        <form v-if="canContribute && !archived" class="space-y-2 rounded-lg border border-gray-200 dark:border-gray-750 p-3" @submit.prevent="saveTask">
          <BaseInput
            id="task-title-edit"
            v-model="edit.title"
            label="Title"
            :disabled="locked"
            :error="editError.title"
            :help="locked ? 'Reopen the task to change its title.' : ''"
            data-testid="project-task-title-edit"
          />
          <BaseTextarea
            id="task-objective-edit"
            v-model="edit.objective"
            label="Objective (optional)"
            :rows="4"
            :disabled="locked"
            :error="editError.objective"
            :help="locked ? 'Reopen the task to change its objective.' : ''"
            data-testid="project-task-objective-edit"
          />
          <BaseTextarea
            id="task-dod-edit"
            v-model="edit.done_definition"
            label="Definition of done (optional)"
            :rows="5"
            mono
            :disabled="locked"
            :error="editError.done_definition"
            :help="locked ? 'Reopen the task to change its definition of done.' : ''"
            data-testid="project-task-dod-edit"
          />
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <BaseSelect id="task-status" v-model="edit.status" label="Status">
              <option v-for="s in taskStatusOptions(task)" :key="s" :value="s">{{ s === 'active' && task.status === 'done' ? 'Reopen (active)' : taskStatusLabel(s) }}</option>
            </BaseSelect>
            <BaseSelect id="task-priority-edit" v-model="edit.priority" label="Priority" :disabled="task.status === 'done'">
              <option value="p1">P1</option><option value="p2">P2</option><option value="p3">P3</option>
            </BaseSelect>
          </div>
          <BasePeopleInput
            id="task-owner-edit"
            ref="editOwnerField"
            v-model="edit.owner"
            v-model:picked="editPicked"
            mode="pick"
            label="Owner"
            placeholder="Type a name or email"
            maxlength="320"
            :fetch="ownerLookup"
            :no-match="noOwnerMatch"
            :accept-text="isKeptOwner"
            :disabled="task.status === 'done'"
            :help="task.status === 'done' ? 'Reopen the task to change its owner.' : 'Leave blank for no owner.'"
            data-testid="project-task-owner"
          />
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <BaseInput
              id="task-parent-edit"
              v-model="edit.parent"
              label="Subtask of"
              placeholder="T-001"
              :disabled="locked"
              :error="editError.parent"
              help="Blank: a top-level task. One level deep."
              data-testid="project-task-parent-edit"
            />
            <BaseInput
              id="task-blocked-by-edit"
              v-model="edit.blocked_by"
              label="Waits on"
              placeholder="T-002, T-004"
              :disabled="locked"
              :error="editError.blocked_by"
              help="Tasks that must be done first."
              data-testid="project-task-blocked-by-edit"
            />
          </div>
          <BaseSelect
            v-if="milestones.length"
            id="task-milestone-edit"
            v-model="edit.milestone"
            label="Milestone"
            :disabled="locked"
            :error="editError.milestone"
            data-testid="project-task-milestone-edit"
          >
            <option value="">No milestone</option>
            <option v-for="m in milestones" :key="m.id" :value="m.id">{{ m.name }}</option>
          </BaseSelect>
          <BaseTextarea
            id="task-note"
            v-model="edit.note"
            :label="needsNote ? 'Note (required — its agent never claimed it done; say how it was finished)' : 'Note (optional — added to the task\'s log)'"
            :rows="2"
            :error="editError.note"
          />
          <InlineError v-if="actionError" :message="actionError" @dismiss="actionError = ''" />
          <div class="flex justify-end">
            <BaseButton type="submit" size="sm" :loading="busy" loading-label="Saving…" :disabled="!dirty" data-testid="project-task-save">Save</BaseButton>
          </div>
        </form>

        <div>
          <h3 class="text-xs font-semibold text-gray-500 dark:text-gray-400">Log</h3>
          <p v-if="!task.log.length" class="mt-1 text-sm text-gray-500 dark:text-gray-400">Nothing logged yet.</p>
          <ol class="mt-2 max-h-72 space-y-2 overflow-y-auto">
            <li v-for="l in task.log" :key="l.id" class="rounded-md bg-gray-50 dark:bg-gray-900 px-3 py-2 text-sm">
              <p class="text-xs text-gray-500 dark:text-gray-400">
                <span class="font-medium text-gray-700 dark:text-gray-300">{{ taskLogKindLabel(l.kind) }}</span> ·
                {{ authorLabel(l.author, myEmail) }} · <span :title="formatLocalDateTime(l.created_at)">{{ formatRelativeTime(l.created_at) }}</span>
              </p>
              <div class="mt-0.5 text-gray-800 dark:text-gray-200"><PortalMarkdown :content="l.body || ''" /></div>
            </li>
          </ol>
        </div>
      </div>
      <SkeletonLoader v-else :count="3" height="2.5rem" gap="0.5rem" />
    </BaseModal>
  </div>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import BaseSegmented from '@/components/base/BaseSegmented.vue'
import ProjectTaskBoard from './ProjectTaskBoard.vue'
import { useContainerWidth } from '@/composables/useContainerWidth'
import { useTaskBoardMoves } from '@/composables/useTaskBoardMoves'
import { useVisiblePolling } from '@/composables/useVisiblePolling'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import BaseInput from '@/components/base/BaseInput.vue'
import BasePeopleInput from '@/components/base/BasePeopleInput.vue'
import BaseModal from '@/components/base/BaseModal.vue'
import BaseSelect from '@/components/base/BaseSelect.vue'
import BaseTextarea from '@/components/base/BaseTextarea.vue'
import BaseToggle from '@/components/base/BaseToggle.vue'
import SkeletonLoader from '@/components/SkeletonLoader.vue'
import LoadFailed from '@/components/LoadFailed.vue'
import InlineError from '@/components/InlineError.vue'
import PortalMarkdown from '@/components/portal/PortalMarkdown.vue'
import { useProjectsStore } from '@/stores/projects'
import ProjectContext from './ProjectContext.vue'
import ProjectTaskStart from './ProjectTaskStart.vue'
import ProjectTaskRefs from './ProjectTaskRefs.vue'
import { viewState } from '@/utils/loadingState'
import { formatRelativeTime, formatLocalDateTime } from '@/utils/timestamps'
import {
  TASK_FIELD_ERROR_CODES, TASK_STATUS_BADGE, assignedLabel, authorLabel, creatorLabel, groupTasks, parseTaskIds,
  projectErrorMessage, subtaskLabel, taskLogKindLabel, taskStatusLabel, taskStatusOptions, validateTaskFields,
  verificationRule, waitingLabel, withheldLine,
  RUN_BADGE, liveRun, needsDecisionReason, projectState, runLabel,
  doneWithoutClaim, UNCLAIMED_MEANING,
  boardColumns, boardMinWidth, boardMove, readTasksView, writeTasksView, TASK_TEXT_MAX,
  milestoneLanes, milestoneName, tasksForMilestone } from './projectsUtils'

const props = defineProps({
  // #5069: agent slug → display label, for the board's agent tile.
  labels: { type: Object, default: () => ({}) },
  // trinity-enterprise#1132: the page read, for the withheld line and the rule.
  project: { type: Object, default: null },
  projectId: { type: String, required: true },
  canContribute: { type: Boolean, default: false },
  archived: { type: Boolean, default: false },
  myEmail: { type: String, default: '' },
  // The project's members `{email, label}` — names an owner on a row.
  members: { type: Array, default: () => [] },
  // trinity-enterprise#1193: the viewer holds the creator role (may change anyone's brief).
  isCreator: { type: Boolean, default: false },
  // trinity-enterprise#1233: '' every task · 'none' under no milestone · a milestone id.
  milestoneFilter: { type: String, default: '' },
})

const emit = defineEmits(['open-thread', 'update:milestoneFilter'])
const store = useProjectsStore()
const createOpen = ref(false)
const taskOpen = ref(false)
const task = ref(null)
const busy = ref(false)
const actionError = ref('')
const EMPTY_FORM = { title: '', objective: '', done_definition: '', owner: '', priority: 'p2', parent: '', blocked_by: '', for_person: false, milestone: '' }
const form = reactive({ ...EMPTY_FORM })
const formError = ref({})
const edit = reactive({ status: '', priority: 'p2', owner: '', note: '', title: '', objective: '', done_definition: '', parent: '', blocked_by: '', milestone: '' })
const editError = ref({})
// The three editable text fields, and the key each one sends.
const EDIT_TEXT = ['title', 'objective', 'done_definition']
const createPicked = ref(null)
const editPicked = ref(null)
const createOwnerField = ref(null)
const editOwnerField = ref(null)

const ownerLookup = (q) => store.fetchProjectPeople(props.projectId, q, 'owner')
const noOwnerMatch = (t) => `No one on this project matches “${t}”. Add them as a member first.`
const isRoleOwner = (t) => /^role:\S+$/i.test(t)
const isKeptOwner = (t) => isRoleOwner(t) || (!!task.value?.owner && t === task.value.owner)
const member = (email) => props.members.find((m) => m.email === String(email || '').toLowerCase())
const ownerLabel = (owner) => member(owner)?.label || owner
const creatorOf = (t) => creatorLabel(t?.creator, props.myEmail, ownerLabel)
// The owner a task opens with, as a chosen person when they are on the project.
function ownerPerson(owner) {
  const m = owner && member(owner)
  return m ? { email: m.email, label: m.label || m.email } : null
}

const state = computed(() => store.tasks[props.projectId] || { rows: [], loaded: false, error: null })
const view = computed(() => viewState({ hasLoaded: state.value.loaded, error: state.value.error, count: state.value.rows.length }))
// ent#1233: the goal's milestones, and the rows the milestone filter leaves.
const milestones = computed(() => props.project?.milestones || [])
const visibleRows = computed(() => tasksForMilestone(state.value.rows, props.milestoneFilter))
const groups = computed(() => {
  const g = groupTasks(visibleRows.value)
  return [
    { key: 'open', label: 'Open', rows: g.open },
    { key: 'verifying', label: 'Awaiting verification', rows: g.verifying },
    { key: 'done', label: 'Done', rows: g.done },
  ]
})
const canConfirm = computed(() => props.canContribute && !props.archived)
const withheld = computed(() => withheldLine({ project: props.project, myEmail: props.myEmail, canContribute: props.canContribute, archived: props.archived }, 'tasks'))
const rule = computed(() => verificationRule(props.project))

// --- ent#957: List | Board ---------------------------------------------------------
const VIEW_OPTIONS = [{ value: 'list', label: 'List' }, { value: 'board', label: 'Board' }]
const rootEl = ref(null)
const width = useContainerWidth(rootEl)
const tasksView = ref(readTasksView(props.myEmail))
watch(() => props.myEmail, (email) => { tasksView.value = readTasksView(email) })
function setView(v) {
  tasksView.value = v
  writeTasksView(props.myEmail, v)
}
// A drag or a keyboard pick in progress on the board. While it lasts the board
// is not swapped for the list and fresh rows are held — they would otherwise
// re-draw the card out from under the gesture.
const boardBusy = ref(false)
// Width 0 is "not measured" (no observer): the board is allowed.
const fits = ref(true)
watch([width, boardBusy], ([w, busy]) => { if (!busy) fits.value = !w || w >= boardMinWidth() }, { immediate: true })
const showBoard = computed(() => tasksView.value === 'board' && fits.value)

const { inflight, error: moveError, notice: moveNotice, move: sendMove, confirm: sendConfirm, refuse } =
  useTaskBoardMoves(() => props.projectId, store)
const boardRows = ref([])
watch([visibleRows, boardBusy], ([rows, busy]) => { if (!busy) boardRows.value = rows }, { immediate: true })
const columns = computed(() => boardColumns(boardRows.value, { inflight: inflight.value, members: props.members, myEmail: props.myEmail }))
// ent#1233: Group by milestone — one lane per milestone (the goal's order), then none.
const groupBy = ref('status')
const lanes = computed(() => {
  if (groupBy.value !== 'milestone' || !milestones.value.length || props.milestoneFilter) return null
  return milestoneLanes(boardRows.value, milestones.value).map((lane) => ({
    ...lane,
    columns: boardColumns(lane.rows, { inflight: inflight.value, members: props.members, myEmail: props.myEmail }),
  }))
})
const boardHints = computed(() => ({ 'pending-verification': rule.value }))
const askDone = ref(null)
const taskById = (id) => state.value.rows.find((t) => t.id === id)

function onBoardMove({ id, to }) {
  const t = taskById(id)
  const verdict = boardMove(t, to)
  if (verdict.kind === 'refused') return refuse(verdict.reason)
  if (verdict.kind !== 'move') return
  if (verdict.confirm) { askDone.value = t; return }
  void sendMove(t, verdict.status)
}
const doneNote = ref('')
const doneNoteError = ref('')
watch(askDone, () => { doneNote.value = ''; doneNoteError.value = '' })
function confirmAskDone() {
  const t = askDone.value
  const note = doneNote.value.trim()
  if (!note) {
    doneNoteError.value = 'Say why it is done, e.g. "Published at docs/launch.md" or "No longer needed: the launch moved".'
    return
  }
  if (note.length > TASK_TEXT_MAX) {
    doneNoteError.value = `Keep the note to ${TASK_TEXT_MAX} characters or fewer.`
    return
  }
  askDone.value = null
  if (t) void sendMove(t, 'done', note)
}
function onSetStatus({ id, status }) {
  const t = taskById(id)
  if (t) void sendMove(t, status)
}
function onBoardConfirm(id) {
  const t = taskById(id)
  if (t) void sendMove(t, 'done')
}
// A done task is frozen until it is reopened — the server refuses every other
// key with 409 `task_done`, so the form says so rather than letting a save fail.
const locked = computed(() => task.value?.status === 'done')
const needsNote = computed(() => doneWithoutClaim(task.value, edit.status))
// The rendered objective / DoD show only when the editable fields do not.
const showRead = computed(() => !(props.canContribute && !props.archived) || locked.value)

/** The text fields this save changes, trimmed, with blank meaning "cleared". */
function changedText() {
  const out = {}
  if (!task.value || locked.value) return out
  for (const f of EDIT_TEXT) {
    const next = edit[f].trim()
    if (next !== (task.value[f] || '')) out[f] = next
  }
  return out
}

/** ent#1232: the parent and blocked-by change this save sends, or the bad ids. */
function changedShape() {
  const out = {}
  const errors = {}
  if (!task.value || locked.value) return { out, errors }
  const parent = parseTaskIds(edit.parent)
  if (parent.bad.length || parent.ids.length > 1) errors.parent = `Give one task id, like T-001 (not “${edit.parent.trim()}”).`
  else if ((parent.ids[0] || null) !== (task.value.parent || null)) out.parent = parent.ids[0] || null
  const blockers = parseTaskIds(edit.blocked_by)
  if (blockers.bad.length) errors.blocked_by = `“${blockers.bad.join('”, “')}” isn't a task id; use ids like T-004.`
  else {
    const before = task.value.blocked_by || []
    const add = blockers.ids.filter((b) => !before.includes(b))
    const remove = before.filter((b) => !blockers.ids.includes(b))
    if (add.length) out.blocked_by_add = add
    if (remove.length) out.blocked_by_remove = remove
  }
  return { out, errors }
}

const dirty = computed(() => task.value && (
  edit.status !== task.value.status || edit.priority !== task.value.priority || edit.note.trim() !== ''
  || (task.value.status !== 'done' && edit.owner.trim() !== (task.value.owner || ''))
  || Object.keys(changedText()).length > 0
  || edit.parent.trim() !== (task.value.parent || '') || edit.blocked_by.trim() !== (task.value.blocked_by || []).join(', ')
  || (task.value.status !== 'done' && edit.milestone !== (task.value.milestone || ''))))

// One missed background read is not worth a banner that shifts the page: the
// rows on screen are at most one interval old. A second miss in a row, or a
// read the person asked for, says so.
const misses = ref(0)
const quietMiss = computed(() => misses.value === 1)
async function load() {
  misses.value = 0
  await store.fetchTasks(props.projectId)
}
async function poll() {
  await store.fetchTasks(props.projectId)
  misses.value = state.value.error ? misses.value + 1 : 0
}
watch(() => props.projectId, load, { immediate: true })
// Not while a gesture or a write is in progress, and not into a refusal that a
// retry cannot change (signed out, no longer a member, project gone).
useVisiblePolling(poll, {
  paused: () => boardBusy.value || Object.keys(inflight.value).length > 0
    || [401, 403, 404].includes(state.value.errorStatus),
})

function openCreate() {
  // ent#1233: a task added while one milestone is shown starts under it.
  Object.assign(form, EMPTY_FORM, { milestone: milestones.value.some((m) => m.id === props.milestoneFilter) ? props.milestoneFilter : '' })
  createPicked.value = null
  formError.value = {}
  actionError.value = ''
  createOpen.value = true
}

async function create() {
  // The same limits as an edit, from the one validator (ent#1133).
  formError.value = validateTaskFields(form)
  const parent = parseTaskIds(form.parent)
  const blockers = parseTaskIds(form.blocked_by)
  if (parent.bad.length || parent.ids.length > 1) formError.value.parent = 'Give one task id, like T-001.'
  if (blockers.bad.length) formError.value.blocked_by = `“${blockers.bad.join('”, “')}” isn't a task id; use ids like T-004.`
  const ownerOk = !!createOwnerField.value?.validate()
  if (Object.keys(formError.value).length || !ownerOk) return
  busy.value = true
  actionError.value = ''
  try {
    const body = { title: form.title.trim(), priority: form.priority }
    for (const f of ['objective', 'done_definition', 'owner']) if (form[f].trim()) body[f] = form[f].trim()
    if (parent.ids.length) body.parent = parent.ids[0]
    if (blockers.ids.length) body.blocked_by = blockers.ids
    if (form.for_person) body.for_person = true
    if (form.milestone) body.milestone = form.milestone
    await store.createTask(props.projectId, body)
    createOpen.value = false
  } catch (err) {
    const field = TASK_FIELD_ERROR_CODES[err?.response?.data?.detail?.code]
    if (field === 'parent' || field === 'blocked_by' || field === 'milestone') formError.value = { [field]: projectErrorMessage(err) }
    else actionError.value = projectErrorMessage(err)
  } finally {
    busy.value = false
  }
}

// ent#896: a person's confirmation of an agent's claim — the one transition
// the rule reserves for people (and the steward agent, through its tools).
function confirmDone(t) {
  return sendConfirm(t)
}

// ent#1235: hold or release the task for a person's go — saved at once.
const holding = ref(false)
async function setNeedsGo(on) {
  if (!task.value || holding.value) return
  holding.value = true
  actionError.value = ''
  try {
    await store.updateTask(props.projectId, task.value.id, { needs_go: on })
    // The form keeps what is typed in it: only the task read is refreshed.
    task.value = await store.fetchTask(props.projectId, task.value.id)
  } catch (err) {
    actionError.value = projectErrorMessage(err)
  } finally {
    holding.value = false
  }
}

async function refreshTask() {
  if (!task.value) return
  try {
    task.value = await store.fetchTask(props.projectId, task.value.id)
  } catch (err) {
    actionError.value = projectErrorMessage(err)
  }
}

// ent#1240: the refs answer is the full list; evidence is re-read with the task.
function onRefsChanged(refs) {
  if (!task.value) return
  task.value = { ...task.value, refs }
  refreshTask()
}

// ent#1195: the task's chat opens in the Workspace; the task dialog closes first.
function openThread(t) {
  taskOpen.value = false
  emit('open-thread', t)
}

async function openTask(id) {
  task.value = null
  actionError.value = ''
  taskOpen.value = true
  try {
    task.value = await store.fetchTask(props.projectId, id)
    resetEdit()
  } catch (err) {
    taskOpen.value = false
    actionError.value = projectErrorMessage(err)
  }
}

function resetEdit() {
  editPicked.value = ownerPerson(task.value.owner)
  editError.value = {}
  Object.assign(edit, {
    status: task.value.status, priority: task.value.priority, owner: task.value.owner || '', note: '',
    title: task.value.title || '', objective: task.value.objective || '',
    done_definition: task.value.done_definition || '',
    parent: task.value.parent || '', blocked_by: (task.value.blocked_by || []).join(', '),
    milestone: task.value.milestone || '',
  })
}

async function saveTask() {
  if (editOwnerField.value && !editOwnerField.value.validate()) return
  // Only the fields this save sends are checked: a legacy stored value over
  // the limit must not block a status, owner or note change.
  const text = changedText()
  const shape = changedShape()
  editError.value = { ...validateTaskFields(edit, Object.keys(text)), ...shape.errors }
  if (needsNote.value && !edit.note.trim()) {
    editError.value.note = "Add a note: its agent never claimed this task done, so say how it was finished."
  }
  if (Object.keys(editError.value).length) return
  const body = {}
  if (edit.status !== task.value.status) body.status = edit.status
  if (edit.priority !== task.value.priority && task.value.status !== 'done') body.priority = edit.priority
  const owner = edit.owner.trim()
  if (task.value.status !== 'done' && owner !== (task.value.owner || '')) body.owner = owner || null
  if (edit.note.trim()) body.note = edit.note.trim()
  // Blank clears a long field; a title is required, so it is never sent blank.
  for (const [f, v] of Object.entries(text)) body[f] = f === 'title' ? v : (v || null)
  Object.assign(body, shape.out)
  if (task.value.status !== 'done' && edit.milestone !== (task.value.milestone || '')) body.milestone = edit.milestone || null
  busy.value = true
  actionError.value = ''
  try {
    await store.updateTask(props.projectId, task.value.id, body)
    task.value = await store.fetchTask(props.projectId, task.value.id)
    resetEdit()
  } catch (err) {
    // A refusal that names a field belongs under it; anything else is the
    // form's own error, and what was typed is kept either way.
    const field = TASK_FIELD_ERROR_CODES[err?.response?.data?.detail?.code]
    if (field) editError.value = { [field]: projectErrorMessage(err) }
    else actionError.value = projectErrorMessage(err)
  } finally {
    busy.value = false
  }
}
</script>
