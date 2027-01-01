<template>
  <!-- trinity-enterprise#810: who this agent serves — its primary human and its
       stakeholders (ent#500 assignments). Enterprise-gated like the endpoints
       it reads: on an install without the module the section is absent. -->
  <section v-if="entitled" class="space-y-3" data-testid="agent-assignments">
    <div>
      <h4 class="text-sm font-semibold text-gray-900 dark:text-gray-100">People this agent serves</h4>
      <!-- ent#817: the seats this agent's canon defines, offered on every seat
           field. A typed id is still accepted. -->
      <datalist :id="roleListId">
        <option v-for="r in canonList" :key="r.id" :value="r.id">{{ r.title || r.id }}</option>
      </datalist>
      <p class="mt-0.5 text-xs text-gray-600 dark:text-gray-300" data-testid="assignments-seat">
        <!-- Until the roster is in, the seat is unknown — not "no seat". -->
        <span v-if="view.state === 'loading'" class="inline-block h-3 w-72 max-w-full rounded bg-gray-100 dark:bg-gray-750 align-middle animate-pulse motion-reduce:animate-none" aria-hidden="true"></span>
        <template v-else-if="seat.form === 'holds'">
          Holds the seat: <span :class="seatTitleClass">{{ seatName(seat.roleId) }}</span>
        </template>
        <template v-else-if="seat.form === 'serves'">
          Serves the seat of its primary: <span :class="seatTitleClass">{{ seatName(seat.roleId) }}</span> ({{ seat.person }})
        </template>
        <template v-else>No seat yet</template>
        <span v-if="seat.form !== 'none' && seatUpdated(canon, seat.roleId)" data-testid="assignments-seat-updated">
          · updated {{ seatUpdated(canon, seat.roleId) }}
        </span>
      </p>
    </div>

    <!-- first load: the loaded section's own shape — the admin's seat bar, a
         primary and one stakeholder, the add form for whoever may seat — so
         arrival moves little. -->
    <div v-if="view.state === 'loading'" class="space-y-3" aria-busy="true" data-testid="assignments-skeleton">
      <span class="sr-only">Loading who this agent serves…</span>
      <div v-if="isAdmin" class="h-8 w-44 rounded-md bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
      <div class="divide-y divide-gray-200 dark:divide-gray-750 rounded-lg border border-gray-200 dark:border-gray-750">
        <div v-for="n in 2" :key="n" class="px-4 py-3 space-y-2">
          <div class="h-4 w-1/3 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
          <div class="h-3 w-1/2 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
        </div>
      </div>
      <div v-if="canSeat" class="space-y-1">
        <div class="h-4 w-24 rounded bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
        <div class="h-10 rounded-md bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none"></div>
      </div>
    </div>

    <LoadFailed
      v-else-if="view.state === 'failed'"
      title="Couldn't load who this agent serves"
      :message="current.error || 'The request failed. Try again.'"
      @retry="reload"
    />

    <template v-else>
      <InlineError v-if="view.stale" :message="current.error" retryable @retry="reload" />

      <!-- A caller who is not the owner or an admin gets their own row and the
           primary's name only (ent#500); say exactly that. -->
      <div v-if="limited" class="text-sm text-gray-700 dark:text-gray-300 space-y-1" data-testid="assignments-limited">
        <p>Primary: {{ roster.primary || 'nobody yet' }}</p>
        <p v-if="roster.mine">You are {{ article(roster.mine.kind) }} {{ kindLabel(roster.mine.kind).toLowerCase() }} on this agent.</p>
        <p v-else>You have no assignment on this agent.</p>
      </div>

      <template v-else>
        <!-- ent#811 (R50a): the agent itself holding a seat — the autonomous
             player. A companion serves its primary's seat instead. -->
        <div v-if="isAdmin" class="flex flex-wrap items-center gap-2" data-testid="assignments-holder">
          <template v-if="!editingHolder">
            <BaseButton variant="secondary" size="sm" data-testid="holder-edit" @click="startHolder">
              {{ roster.held_seat ? 'Change the seat it holds' : 'This agent holds a seat' }}
            </BaseButton>
            <BaseButton v-if="roster.held_seat" variant="ghost" size="sm" :loading="savingHolder"
                        loading-label="Clearing…" data-testid="holder-clear" @click="clearHolder">Clear the seat</BaseButton>
            <span v-else class="text-xs text-gray-600 dark:text-gray-300">
              For an agent that works a seat itself, such as an orchestrator. A companion serves its primary's seat.
            </span>
          </template>
          <form v-else class="flex flex-wrap items-end gap-2" data-testid="holder-form" @submit.prevent="saveHolder">
            <BaseInput v-model="holderForm" label="Seat this agent holds (role id)" :list="roleListId" data-testid="holder-role" />
            <BaseButton type="submit" size="sm" :disabled="!holderForm.trim()" :loading="savingHolder"
                        loading-label="Saving…" data-testid="holder-save">Save</BaseButton>
            <BaseButton variant="ghost" size="sm" :disabled="savingHolder" @click="editingHolder = false">Cancel</BaseButton>
          </form>
        </div>
        <InlineError v-if="isAdmin && holderError" :message="holderError" data-testid="holder-error" @dismiss="holderError = ''" />

        <p
          v-if="answers"
          class="rounded-md px-3 py-2 text-sm bg-status-warning-50 dark:bg-status-warning-900/30 text-status-warning-800 dark:text-status-warning-300"
          data-testid="assignments-no-primary"
        >
          {{ answers }}
        </p>

        <p
          v-if="rows.length === 0"
          class="rounded-md border border-dashed border-gray-300 dark:border-gray-700 px-3 py-4 text-sm text-gray-600 dark:text-gray-300"
          data-testid="assignments-empty"
        >
          Nobody is assigned yet. {{ canSeat ? 'Add the person this agent coaches first.' : '' }}
        </p>

        <ul v-else class="divide-y divide-gray-200 dark:divide-gray-750 rounded-lg border border-gray-200 dark:border-gray-750 overflow-hidden">
          <li
            v-for="row in rows"
            :key="row.id"
            class="px-4 py-3 bg-white dark:bg-gray-800"
            :data-testid="row.kind === 'primary' ? 'assignment-primary' : 'assignment-row'"
          >
            <div class="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between sm:gap-3">
              <div class="min-w-0 space-y-1">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="text-sm font-medium text-gray-900 dark:text-gray-100 truncate">{{ row.display_name }}</span>
                  <BaseBadge v-if="row.kind === 'primary' || !canSeat" :variant="row.kind === 'primary' ? 'primary' : 'neutral'">
                    {{ kindLabel(row.kind) }}
                  </BaseBadge>
                  <!-- ent#837: the person's platform role — it applies on every agent;
                       it is changed on their row in the list below. -->
                  <BaseBadge v-if="roleOf(row)" :variant="roleOf(row) === 'user' ? 'info' : 'neutral'"
                             data-testid="assignment-platform-role">{{ platformRoleLabel(roleOf(row)) }}</BaseBadge>
                  <span v-if="row.role_id" class="text-xs text-gray-600 dark:text-gray-300" :title="row.role_id"
                        data-testid="assignment-seat">{{ seatName(row.role_id) }}</span>
                  <BaseButton
                    v-if="canSeat && roleEdit.id !== row.id"
                    variant="ghost"
                    size="sm"
                    data-testid="assignment-edit-role"
                    @click="startRoleEdit(row)"
                  >{{ row.role_id ? 'Change seat' : 'Add seat' }}</BaseButton>
                </div>
                <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                  <span class="text-gray-600 dark:text-gray-300" data-testid="assignment-consent">{{ consentLabel(row) }}</span>
                  <span v-if="driftNote(row)" :class="driftClass(row)" data-testid="assignment-drift">{{ driftNote(row).text }}</span>
                </div>
                <!-- ent#837 D4: an assignment is not access (ent#500) — the Inbox
                     shows this agent's asks only to people it is shared with. -->
                <div v-if="notShared(row)" class="flex flex-wrap items-center gap-2 text-xs" data-testid="assignment-not-shared">
                  <span class="font-medium text-status-warning-700 dark:text-status-warning-300">
                    Not shared with {{ row.display_name }}: they can't see this agent or its asks in the Workspace.<template
                      v-if="shareFail[row.user_id]"> {{ shareFail[row.user_id] }}</template>
                  </span>
                  <BaseButton variant="ghost" size="sm" :loading="sharingId === row.user_id" loading-label="Sharing…"
                              data-testid="assignment-share" @click="shareRow(row)">Share with them</BaseButton>
                </div>
              </div>

              <!-- #3663: below sm the strip spans the row and wraps. The select gives
                   way from 9.5rem to a floor still wider than "Collaborator", and
                   only then does Remove go under it, never off the card's edge.
                   sm and up: today's row. -->
              <div v-if="canSeat && row.kind !== 'primary'" class="flex flex-wrap items-center gap-2 shrink-0 sm:flex-nowrap sm:self-start">
                <BaseSelect
                  :model-value="row.kind"
                  size="sm"
                  class="flex-1 min-w-[8.5rem] max-w-[9.5rem] sm:flex-none sm:min-w-[9.5rem] sm:max-w-none"
                  :aria-label="`Kind for ${row.display_name}`"
                  :disabled="busyId === row.id"
                  data-testid="assignment-kind"
                  @update:model-value="(k) => changeKind(row, k)"
                >
                  <option v-for="k in STAKEHOLDER_KINDS" :key="k" :value="k">{{ kindLabel(k) }}</option>
                </BaseSelect>
                <BaseButton
                  variant="ghost"
                  size="sm"
                  :loading="busyId === row.id && busyVerb === 'remove'"
                  loading-label="Removing…"
                  data-testid="assignment-remove"
                  @click="askRemove(row)"
                >Remove</BaseButton>
              </div>
              <!-- ent#1626: the primary can be removed without naming a new one. -->
              <div v-else-if="canSeat && row.kind === 'primary' && !replacing" class="flex flex-wrap items-center gap-2 self-start shrink-0">
                <BaseButton
                  variant="secondary"
                  size="sm"
                  data-testid="assignment-replace"
                  @click="startReplace"
                >Replace primary</BaseButton>
                <BaseButton
                  variant="ghost"
                  size="sm"
                  :loading="busyId === row.id && busyVerb === 'remove'"
                  loading-label="Removing…"
                  data-testid="assignment-remove"
                  @click="askRemove(row)"
                >Remove</BaseButton>
              </div>
            </div>
            <!-- ent#811: the seat this person holds — optional, and clearable. -->
            <form
              v-if="roleEdit.id === row.id"
              class="mt-2 flex flex-wrap items-end gap-2"
              data-testid="assignment-role-form"
              @submit.prevent="saveRole(row)"
            >
              <BaseInput v-model="roleEdit.value" :label="`Seat ${row.display_name} holds (role id)`" :list="roleListId" data-testid="assignment-role-input" />
              <BaseButton type="submit" size="sm" :disabled="!roleEdit.value.trim()"
                          :loading="busyId === row.id && busyVerb === 'role'" loading-label="Saving…"
                          data-testid="assignment-role-save">Save</BaseButton>
              <BaseButton v-if="row.role_id" variant="ghost" size="sm" :disabled="busyId === row.id"
                          data-testid="assignment-role-clear" @click="clearRole(row)">Clear seat</BaseButton>
              <BaseButton variant="ghost" size="sm" :disabled="busyId === row.id" @click="roleEdit = { id: null, value: '' }">Cancel</BaseButton>
            </form>
            <InlineError
              v-if="rowError.id === row.id && rowError.message"
              class="mt-2"
              :message="rowError.message"
              @dismiss="rowError = { id: null, message: '' }"
            />
          </li>
        </ul>

        <!-- Replace the primary: one flow, the old row leaves before the new one lands. -->
        <form
          v-if="canSeat && replacing"
          class="rounded-lg border border-gray-200 dark:border-gray-750 bg-gray-50 dark:bg-gray-900 p-4 space-y-3"
          data-testid="assignment-replace-form"
          @submit.prevent="confirmReplace"
        >
          <p class="text-sm font-medium text-gray-900 dark:text-gray-100">Replace the primary</p>
          <div class="grid gap-3 sm:grid-cols-3">
            <!-- ent#1154: a person picked from the scoped candidate read; the select
                 over the users list is only the fallback when that read is down. -->
            <BasePeopleInput
              v-if="!pickerDown"
              v-model="replaceForm.text"
              v-model:picked="replaceForm.person"
              mode="pick"
              label="New primary"
              placeholder="Name or email"
              :fetch="(q) => assignments.fetchCandidates(agentName, q, 'primary')"
              :no-match="inviteHint"
              data-testid="replace-user"
              @unavailable="pickerDown = true"
            />
            <BaseSelect v-else-if="isAdmin" v-model="replaceForm.userId" label="New primary" data-testid="replace-user-select">
              <option value="" disabled>Pick a person</option>
              <option v-for="u in replaceCandidates" :key="u.id" :value="String(u.id)">{{ userLabel(u) }}</option>
            </BaseSelect>
            <!-- ent#1626: the account list is an admin's; an owner gets a retry. -->
            <InlineError v-else :message="LOOKUP_DOWN" retryable data-testid="replace-lookup-down"
                         @retry="pickerDown = false" @dismiss="pickerDown = false" />
            <BaseSelect v-model="replaceForm.oldBecomes" :label="`${primary.display_name} becomes`" data-testid="replace-old-becomes">
              <option v-for="k in STAKEHOLDER_KINDS" :key="k" :value="k">{{ kindLabel(k) }}</option>
              <option value="remove">Removed from this agent</option>
            </BaseSelect>
            <BaseInput v-model="replaceForm.roleId" label="Seat (role id, optional)" help="The canon role id the new primary holds." :list="roleListId" data-testid="replace-role" />
          </div>
          <InlineError v-if="replaceError" :message="replaceError" @dismiss="replaceError = ''" />
          <div class="flex gap-2">
            <BaseButton type="submit" size="sm" :disabled="!replaceUserId"
                        :loading="savingReplace" loading-label="Replacing…" data-testid="replace-confirm">Replace primary</BaseButton>
            <BaseButton variant="ghost" size="sm" :disabled="savingReplace" @click="replacing = false">Cancel</BaseButton>
          </div>
        </form>

        <!-- Add a person: an instance user picked by name, never a typed email.
             ent#1626: the agent's owner too, when the server says they may. -->
        <!-- Top-aligned (ent#1154): the person field may carry a line under it — who
             was chosen, or why the text is nobody — and the row must not jump. -->
        <form
          v-if="canSeat"
          class="grid gap-3 sm:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_minmax(0,1.5fr)_auto] sm:items-start"
          data-testid="assignment-add-form"
          @submit.prevent="addPerson"
        >
          <BasePeopleInput
            v-if="!pickerDown"
            v-model="addForm.text"
            v-model:picked="addForm.person"
            mode="pick"
            label="Person"
            placeholder="Name or email"
            :fetch="(q) => assignments.fetchCandidates(agentName, q, addForm.kind)"
            :no-match="inviteHint"
            data-testid="add-user"
            @unavailable="pickerDown = true"
          />
          <BaseSelect v-else-if="isAdmin" v-model="addForm.userId" label="Person" data-testid="add-user-select">
            <option value="" disabled>{{ assignments.usersLoaded ? 'Pick a person' : 'Loading people…' }}</option>
            <option v-for="u in assignments.users" :key="u.id" :value="String(u.id)">{{ userLabel(u) }}</option>
          </BaseSelect>
          <InlineError v-else :message="LOOKUP_DOWN" retryable data-testid="assignments-lookup-down"
                       @retry="pickerDown = false" @dismiss="pickerDown = false" />
          <BaseSelect v-model="addForm.kind" label="Kind" data-testid="add-kind">
            <option v-for="k in addKinds" :key="k" :value="k">{{ kindLabel(k) }}</option>
          </BaseSelect>
          <BaseInput v-model="addForm.roleId" label="Seat (role id, optional)" :list="roleListId" data-testid="add-role" />
          <!-- The fields' height (13.5px × 1.5 + py-2 + border), so the row reads as one
               line; the hidden label puts it level with the fields from sm up. -->
          <div>
            <span :class="[LABEL_CLASS, 'mb-1 hidden sm:block invisible']" aria-hidden="true">Add</span>
            <BaseButton type="submit" class="h-[38px]" :disabled="!addUserId"
                        :loading="savingAdd" loading-label="Adding…" data-testid="add-submit">Add</BaseButton>
          </div>
        </form>
        <InlineError v-if="canSeat && (addError || (isAdmin && assignments.usersError))" :message="addError || assignments.usersError" @dismiss="addError = ''" />
        <p v-if="canSeat && shareNote" class="text-xs text-gray-600 dark:text-gray-300" role="status" data-testid="assignments-share-note">{{ shareNote.text }}</p>
        <!-- ent#1626: what a seat gives, said where a seat is given. -->
        <p v-if="canSeat" class="text-xs text-gray-600 dark:text-gray-300" data-testid="assignments-seat-gives">
          Primary, approver and collaborator get this agent in full: it can run commands for them. A viewer gets nothing extra. Settings › Guardrails turns this off.
        </p>
        <p v-if="canSeat" class="text-xs text-gray-600 dark:text-gray-300" data-testid="assignments-share-hint">
          Adding someone this agent isn't shared with also shares it with them, so they can use it in the
          Workspace (operators and above, in the operator UI too).
        </p>
        <p v-if="canSeat && notOffered" class="text-xs text-gray-600 dark:text-gray-300" data-testid="assignments-not-offered">
          Not offered: {{ notOffered }} (no platform account yet).
        </p>
        <p v-if="canSeat && canonNote" class="text-xs text-gray-600 dark:text-gray-300" data-testid="assignments-canon-note">
          No seats to suggest: {{ canonNote }}. A typed role id still works.
        </p>

        <p v-if="!canSeat" class="text-xs text-gray-600 dark:text-gray-300" data-testid="assignments-readonly-note">
          Only the agent's owner or an instance admin can change who this agent serves.
        </p>
      </template>
    </template>

    <!-- ent#1626: every Remove asks first, and says what it does to that person. -->
    <ConfirmDialog
      :visible="!!pendingRemove"
      :title="pendingRemove ? pendingRemove.title : ''"
      :message="pendingRemove ? pendingRemove.message : ''"
      confirm-text="Remove"
      cancel-text="Cancel"
      variant="warning"
      @confirm="confirmRemove"
      @cancel="pendingRemove = null"
    />
  </section>
</template>

<script setup>
import { computed, ref, watch, onMounted } from 'vue'
import BaseBadge from './base/BaseBadge.vue'
import BaseButton from './base/BaseButton.vue'
import BaseInput from './base/BaseInput.vue'
import BasePeopleInput from './base/BasePeopleInput.vue'
import { LABEL_CLASS } from './base/fieldClasses'
import BaseSelect from './base/BaseSelect.vue'
import ConfirmDialog from './ConfirmDialog.vue'
import InlineError from './InlineError.vue'
import LoadFailed from './LoadFailed.vue'
import { useAssignmentsStore } from '../stores/assignments'
import { useAuthStore } from '../stores/auth'
import { useEnterpriseStore } from '../stores/enterprise'
import { viewState } from '../utils/loadingState'
import { platformRoleLabel, platformRoleShort } from '../utils/workspaceOnly'
import { useAgentsStore } from '../stores/agents'
import {
  KIND_LABELS, STAKEHOLDER_KINDS, REACH_KINDS, primaryOf, stakeholdersOf, seatLine,
  consentLabel, driftNote, writeError, withRole, seatTitle, seatUpdated, removeConfirm, answerNote,
} from '../utils/assignments'

const FEATURE_ID = 'assignments'

const props = defineProps({
  agentName: { type: String, required: true },
  // ent#837: the owner's username — the agent is never shared with its owner.
  agentOwner: { type: String, default: null },
  // AccessPanel's people list (`GET /access` rows); null until it has loaded.
  people: { type: Array, default: null },
  // Re-reads that list after a share; awaited, so the warnings move with it.
  reloadPeople: { type: Function, default: null },
})

const assignments = useAssignmentsStore()
const auth = useAuthStore()
const enterprise = useEnterpriseStore()
const agentsStore = useAgentsStore()

const entitled = computed(() => enterprise.isEntitled(FEATURE_ID))
// #2198: a role gate reads the SERVER-verified profile, never the stored one.
const isAdmin = computed(() => auth.profileVerified && auth.role === 'admin')

const current = computed(() => assignments.peek(props.agentName))
const roster = computed(() => current.value.roster || {})
// ent#1626: who may change people's seats here — an admin, or whoever the
// server says may (the agent's owner, signed in). Read from the roster, so a
// page newer than the module never offers a control the module refuses. The
// seat the agent itself holds, and the account list, stay an admin's.
const canSeat = computed(() => isAdmin.value || roster.value.can_seat === true)
const limited = computed(() => current.value.hasLoaded && !Array.isArray(roster.value.assignments))
const list = computed(() => roster.value.assignments || [])
const primary = computed(() => primaryOf(list.value))
const answers = computed(() => answerNote(!!primary.value, assignments.answerers[props.agentName]))
// A share changes who can open the agent, and so who can answer.
watch(() => props.people, (now, was) => { if (was && entitled.value) assignments.loadAnswerer(props.agentName) })
const rows = computed(() => [primary.value, ...stakeholdersOf(list.value)].filter(Boolean))
const seat = computed(() => seatLine(roster.value))
const view = computed(() => viewState({
  hasLoaded: current.value.hasLoaded,
  error: current.value.error,
  count: 1,
}))

// ent#817: the canon's seats — titles for the header and rows, and suggestions.
const canon = computed(() => assignments.canonRoles[props.agentName] || null)
const canonList = computed(() => (canon.value?.roles || []).filter((r) => !r.error))
const roleListId = computed(() => `canon-roles-${props.agentName}`)
const canonNote = computed(() => (canon.value && !canonList.value.length ? canon.value.message : ''))
const seatTitleClass = computed(() => 'font-medium text-gray-900 dark:text-gray-100')
function seatName(roleId) {
  const title = seatTitle(canon.value, roleId)
  return title ? `${title} (${roleId})` : roleId
}

const addKinds = computed(() => (primary.value ? STAKEHOLDER_KINDS : ['primary', ...STAKEHOLDER_KINDS]))

function kindLabel(k) { return KIND_LABELS[k] || k }
function article(k) { return /^[aeiou]/i.test(k || '') ? 'an' : 'a' }
function userLabel(u) {
  // A name, never a bare address where a name exists — and its platform role
  // (ent#837): `Ann · Workspace only`.
  const name = u.name || u.username || u.email || `User ${u.id}`
  return u.role ? `${name} · ${platformRoleShort(u.role)}` : name
}
function driftClass(row) {
  const tone = driftNote(row).tone
  if (tone === 'warning') return 'font-medium text-status-warning-700 dark:text-status-warning-300'
  return 'text-gray-600 dark:text-gray-300'
}

// ---- add -------------------------------------------------------------------
// `text` + `person` drive the picker; `userId` is the fallback select's (ent#1154).
const addForm = ref({ text: '', person: null, userId: '', kind: 'approver', roleId: '' })
// The candidate read refused (403) or could not be reached: both fields fall
// back to the select over the users list, so an admin is never left blank.
const pickerDown = ref(false)
const addUserId = computed(() => (pickerDown.value ? Number(addForm.value.userId) : addForm.value.person?.user_id) || 0)
function inviteHint(text) {
  if (!isAdmin.value) return `No account on this instance matches “${text}”. Ask an admin to give them one, then add them here.`
  return `No one on this instance matches “${text}”. Invite them with Add person on this tab; you can assign them once they have signed in.`
}
// ent#1626: an owner has no account list to fall back on when the lookup is down.
const LOOKUP_DOWN = "Couldn't look people up. Try again."
/** The person a write is about, for the share after it: the users list first, else the picked row. */
function personFor(id, picked) {
  return usersById.value.get(id)
    || (picked && picked.user_id === id
      ? { id, username: picked.username, email: picked.email, name: picked.label, role: picked.role }
      : null)
}
const savingAdd = ref(false)
const addError = ref('')

// With no primary yet, the next person added is most likely the one the agent
// coaches — the empty state says so — so the form starts there.
watch(addKinds, (kinds) => {
  if (kinds[0] === 'primary') addForm.value.kind = 'primary'
  else if (!kinds.includes(addForm.value.kind)) addForm.value.kind = kinds[0]
}, { immediate: true })
// No prefill (ent#814): each person holds their own seat, and a run for them
// serves it — starting from the primary's would stamp everyone with that role.

async function addPerson() {
  // Pinned before the first await: Agent Detail is kept alive, so the page can
  // move to another agent while this write is in flight (ent#837).
  const agent = props.agentName
  const userId = addUserId.value
  if (!userId) return
  const person = personFor(userId, addForm.value.person)
  addError.value = ''
  shareNote.value = null
  savingAdd.value = true
  if (!isAdmin.value) {
    try {
      await ownerAdd(agent, userId, person)
    } finally {
      savingAdd.value = false
    }
    return
  }
  try {
    await assignments.add(agent, withRole({
      user_id: userId,
      kind: addForm.value.kind,
    }, addForm.value.roleId))
    // The seat goes with the person: a seat left in the field would be given
    // to whoever is added next (ent#814 — each person holds their own).
    addForm.value = { ...addForm.value, text: '', person: null, userId: '', roleId: '' }
    await shareAfterAssign(agent, person)
  } catch (err) {
    addError.value = writeError(err, "Couldn't add that person.")
  } finally {
    savingAdd.value = false
  }
}

/**
 * ent#1626: an owner who is not an admin seats only a person the agent is
 * shared with, so the page shares FIRST, then seats — one click, as for an
 * admin. A failed share seats nobody; a seat refused after the share says both.
 */
async function ownerAdd(agent, userId, person) {
  const name = person?.name || person?.username || person?.email || 'them'
  let shared
  try {
    shared = await shareWith(agent, person)
  } catch (err) {
    addError.value = writeError(err, "Couldn't share this agent with them.")
    return
  }
  try {
    await assignments.add(agent, withRole({
      user_id: userId,
      kind: addForm.value.kind,
    }, addForm.value.roleId))
  } catch (err) {
    const reason = writeError(err, "Couldn't add that person.")
    addError.value = shared === 'shared' ? `Shared with ${name}, but not added: ${reason}` : reason
    if (shared === 'shared' && props.reloadPeople) await props.reloadPeople()
    return
  }
  addForm.value = { ...addForm.value, text: '', person: null, userId: '', roleId: '' }
  if (shared !== 'shared' || agent !== props.agentName) return
  noteShare(person.id, person.email, name)
  if (props.reloadPeople) await props.reloadPeople()
}

// ---- row actions -------------------------------------------------------------
const busyId = ref(null)
const busyVerb = ref('')
const rowError = ref({ id: null, message: '' })

async function changeKind(row, kind) {
  if (kind === row.kind) return
  busyId.value = row.id
  busyVerb.value = 'kind'
  rowError.value = { id: null, message: '' }
  try {
    await assignments.setKind(props.agentName, row.id, kind)
  } catch (err) {
    rowError.value = { id: row.id, message: writeError(err, "Couldn't change the kind.") }
  } finally {
    busyId.value = null
    busyVerb.value = ''
  }
}

// ent#1626: every Remove asks first. The line about commands is said only when
// it is true for that person: not for the owner, an admin, or someone who holds
// another such seat here.
const pendingRemove = ref(null)

function isOwnerRow(row) {
  if (!props.agentOwner) return false
  const u = usersById.value.get(row.user_id)
  if (u) return u.username === props.agentOwner
  // The owner, looking at their own agent, without the account list.
  return auth.principalId === props.agentOwner && !!lower(row.user_email)
    && lower(row.user_email) === lower(auth.userEmail)
}

function keepsReach(row) {
  return isOwnerRow(row) || roleOf(row) === 'admin'
    || list.value.some((r) => r.user_id === row.user_id && r.id !== row.id && REACH_KINDS.includes(r.kind))
}

function askRemove(row) {
  // The row's own "Not shared with …" decides it, so the dialog and the row agree.
  pendingRemove.value = { row, ...removeConfirm(row, { keepsReach: keepsReach(row), notShared: notShared(row) }) }
}

function confirmRemove() {
  const pending = pendingRemove.value
  pendingRemove.value = null
  if (pending) removeRow(pending.row)
}

async function removeRow(row) {
  busyId.value = row.id
  busyVerb.value = 'remove'
  rowError.value = { id: null, message: '' }
  try {
    await assignments.remove(props.agentName, row.id)
  } catch (err) {
    rowError.value = { id: row.id, message: writeError(err, `Couldn't remove ${row.display_name}.`) }
  } finally {
    busyId.value = null
    busyVerb.value = ''
  }
}

// ---- a row's seat (ent#811) ---------------------------------------------------
const roleEdit = ref({ id: null, value: '' })

function startRoleEdit(row) {
  rowError.value = { id: null, message: '' }
  roleEdit.value = { id: row.id, value: row.role_id || seat.value.roleId || '' }
}

async function writeRole(row, roleId) {
  busyId.value = row.id
  busyVerb.value = 'role'
  rowError.value = { id: null, message: '' }
  try {
    await assignments.setRole(props.agentName, row.id, roleId)
    roleEdit.value = { id: null, value: '' }
  } catch (err) {
    rowError.value = { id: row.id, message: writeError(err, "Couldn't change the seat.") }
  } finally {
    busyId.value = null
    busyVerb.value = ''
  }
}

function saveRole(row) { return writeRole(row, roleEdit.value.value.trim()) }
function clearRole(row) { return writeRole(row, null) }

// ---- the seat the agent itself holds (ent#811, R50a) -------------------------
const editingHolder = ref(false)
const holderForm = ref('')
const savingHolder = ref(false)
const holderError = ref('')

function startHolder() {
  holderError.value = ''
  holderForm.value = roster.value.held_seat || ''
  editingHolder.value = true
}

async function saveHolder() {
  holderError.value = ''
  savingHolder.value = true
  try {
    await assignments.setSeatHolder(props.agentName, holderForm.value.trim())
    editingHolder.value = false
  } catch (err) {
    holderError.value = writeError(err, "Couldn't record the seat this agent holds.")
  } finally {
    savingHolder.value = false
  }
}

async function clearHolder() {
  holderError.value = ''
  savingHolder.value = true
  try {
    await assignments.clearSeatHolder(props.agentName)
  } catch (err) {
    holderError.value = writeError(err, "Couldn't clear the seat this agent holds.")
  } finally {
    savingHolder.value = false
  }
}

// ---- replace the primary ---------------------------------------------------
const replacing = ref(false)
const savingReplace = ref(false)
const replaceError = ref('')
const replaceForm = ref({ text: '', person: null, userId: '', oldBecomes: 'viewer', roleId: '' })
const replaceUserId = computed(() => (pickerDown.value ? Number(replaceForm.value.userId) : replaceForm.value.person?.user_id) || 0)
const replaceCandidates = computed(() => assignments.users.filter((u) => u.id !== primary.value?.user_id))

function startReplace() {
  replaceError.value = ''
  addError.value = ''
  replaceForm.value = { text: '', person: null, userId: '', oldBecomes: 'viewer', roleId: primary.value?.role_id || '' }
  replacing.value = true
}

async function confirmReplace() {
  const agent = props.agentName
  const newUserId = replaceUserId.value
  if (!newUserId) return
  const person = personFor(newUserId, replaceForm.value.person)
  replaceError.value = ''
  shareNote.value = null
  savingReplace.value = true
  // ent#1626: an owner shares first, as on Add — the new primary must be able
  // to open the agent before the server seats them.
  let sharedFirst = null
  if (!isAdmin.value) {
    try {
      sharedFirst = await shareWith(agent, person)
    } catch (err) {
      replaceError.value = writeError(err, "Couldn't share this agent with them.")
      savingReplace.value = false
      return
    }
  }
  try {
    await assignments.replacePrimary(agent, {
      newUserId,
      oldBecomes: replaceForm.value.oldBecomes,
      roleId: replaceForm.value.roleId.trim(),
    })
    replacing.value = false
    if (isAdmin.value) {
      await shareAfterAssign(agent, person)
    } else if (sharedFirst === 'shared' && agent === props.agentName) {
      noteShare(person.id, person.email, person.name || person.username || person.email)
      if (props.reloadPeople) await props.reloadPeople()
    }
  } catch (err) {
    // The store has rolled back and re-read the roster: say where that left
    // the agent, from the fresh read, not from what we hoped happened.
    const now = primary.value
      ? `${primary.value.display_name} is still the primary.`
      : 'This agent has no primary now — add one below.'
    const reason = writeError(err, "Couldn't replace the primary.").trim()
    replaceError.value = `${/[.!?]$/.test(reason) ? reason : `${reason}.`} ${now}`
  } finally {
    savingReplace.value = false
  }
}

// ---- who can see the agent (trinity-enterprise#837, D4) ----------------------
// An assignment is a relationship, not access (ent#500): the Inbox shows an
// agent's asks only to people it is shared with, or who own it. So assigning
// someone shares the agent with them — AFTER the assignment is written, so a
// failed assignment grants nothing and a failed share lands in the row's
// warning below. The route's 409 means "already shared" and is not news.
const usersById = computed(() => new Map(assignments.users.map((u) => [u.id, u])))
const lower = (v) => String(v || '').trim().toLowerCase()
const peopleByEmail = computed(() => new Map((props.people || []).map((p) => [lower(p.email), p])))

/**
 * A person's platform role: the people list first — it is re-read on every
 * visit and after every change, and it is the list shown right below — else
 * the users list (admins). The other way round, a role changed in Settings
 * showed below but not on the row (#3664).
 */
function roleOf(row) {
  return peopleByEmail.value.get(lower(row.user_email))?.role || usersById.value.get(row.user_id)?.role || null
}

// The people the picker cannot offer: shared, but with no account yet.
const notOffered = computed(() => {
  const pending = (props.people || []).filter((p) => p.status === 'pending').map((p) => p.email)
  if (pending.length <= 3) return pending.join(', ')
  return `${pending.slice(0, 3).join(', ')} and ${pending.length - 3} more`
})

// The last share this section made: { userId, email, text }, or null.
const shareNote = ref(null)
const shareFail = ref({})   // user_id -> why the share after an assignment failed
const sharingId = ref(null)

// The note confirms a fact, so it goes when the fact does (#3664): that
// person's row is removed, or the people list, re-read after an unshare below,
// no longer has them.
watch(rows, (now) => {
  if (shareNote.value && !now.some((r) => r.user_id === shareNote.value.userId)) shareNote.value = null
})
watch(() => props.people, (now) => {
  if (shareNote.value && now && !now.some((p) => lower(p.email) === shareNote.value.email)) shareNote.value = null
})

function noteShare(userId, email, name) {
  shareNote.value = { userId, email: lower(email), text: `Shared with ${name} so they can use it in the Workspace.` }
}

/** No share for the owner, for yourself (the route refuses a self-share), or for an account with no address. */
function reachesWithoutShare(u) {
  return !lower(u?.email)
    || (!!props.agentOwner && u.username === props.agentOwner)
    || (!!auth.principalId && u.username === auth.principalId)
}

/** 'shared' | 'already' | 'skipped'; throws the route's refusal otherwise. */
async function shareWith(agent, u) {
  if (!u || reachesWithoutShare(u)) return 'skipped'
  try {
    await agentsStore.shareAgent(agent, lower(u.email))
    return 'shared'
  } catch (err) {
    if (err?.response?.status === 409) return 'already'
    throw err
  }
}

/** After an assignment: share, never throwing — a failure is the row's warning. */
async function shareAfterAssign(agent, person) {
  try {
    const outcome = await shareWith(agent, person)
    if (outcome !== 'shared' || agent !== props.agentName) return
    noteShare(person.id, person.email, person.name || person.username || person.email)
    if (props.reloadPeople) await props.reloadPeople()
  } catch (err) {
    if (agent !== props.agentName) return
    const reason = writeError(err, "Couldn't share this agent with them.")
    shareFail.value = { ...shareFail.value, [person.id]: reason }
    // Without the people list there is no row warning to carry it.
    if (!props.people) addError.value = `Added, but not shared with them, so they can't see this agent in the Workspace: ${reason}`
  }
}

/**
 * A row's person can't see the agent. ent#1626: the server says so per row
 * (`shared`, the owner counting as shared), for whoever may seat; the people
 * list, re-read after a share, overrides a roster read before it. A module
 * that predates the flag: the admin's own check against the people list.
 */
function notShared(row) {
  if (!canSeat.value) return false
  const u = usersById.value.get(row.user_id)
  if (u && reachesWithoutShare(u)) return false   // the owner, or yourself
  const email = lower(row.user_email || u?.email)
  if (typeof row.shared === 'boolean') {
    return !row.shared && !(email && props.people && peopleByEmail.value.has(email))
  }
  if (!isAdmin.value || !props.people || !u) return false   // unknown yet
  return !!email && !peopleByEmail.value.has(email)
}

async function shareRow(row) {
  const agent = props.agentName
  // The account list is an admin's; an owner shares with the row's own address.
  const person = usersById.value.get(row.user_id)
    || (row.user_email ? { id: row.user_id, username: null, email: row.user_email, name: row.display_name } : null)
  if (!person) return
  sharingId.value = row.user_id
  try {
    const outcome = await shareWith(agent, person)
    const { [row.user_id]: _done, ...rest } = shareFail.value
    shareFail.value = rest
    if (outcome === 'shared' && agent === props.agentName) {
      noteShare(row.user_id, person.email, row.display_name)
    }
    if (props.reloadPeople) await props.reloadPeople()
  } catch (err) {
    shareFail.value = { ...shareFail.value, [row.user_id]: writeError(err, "Couldn't share this agent with them.") }
  } finally {
    sharingId.value = null
  }
}

// ---- loading ---------------------------------------------------------------
function reload() { return assignments.load(props.agentName) }

async function start() {
  shareNote.value = null
  shareFail.value = {}
  await enterprise.loadFeatureFlags()
  if (!entitled.value) return
  // The canon read is a container read; it never blocks the roster.
  assignments.loadCanonRoles(props.agentName)
  await reload()
  // Re-read on every visit, not once a session: a role changed in Settings
  // since then would stay stale on the rows and in the pickers (#3664). The
  // list on screen stays until the new one lands.
  if (isAdmin.value) await assignments.loadUsers()
}

onMounted(start)
watch(() => props.agentName, start)
</script>
