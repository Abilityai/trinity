<script setup>
/**
 * Enterprise › Workflows › New workflow / Change a workflow
 * (trinity-enterprise#1655; mockups v2 "7-new-workflow" and
 * "8-new-workflow-ready").
 *
 * A name, the steps as a plain numbered list that runs top to bottom (each a
 * closed row that opens in place), an "add a step" field, and a right rail
 * with who must agree and the limits. Create is the existing declare, a change
 * the existing save-version, and on a change the limits go through the limits
 * act first (a save never changes limits). Create stays disabled until the
 * check read says the workflow would be accepted; every refusal that names a
 * step or field is shown beside it (in the form's words, else the server's
 * sentence without its "Station <key>:" lead), and only one that names neither
 * goes to the top. "Who can start a run" names agents beside the people who
 * can open the workflow (sent as `starters`). No key, id, slug or JSON is drawn.
 */
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import NavBar from '@/components/NavBar.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import BaseCard from '@/components/base/BaseCard.vue'
import WorkflowFormStep from '@/components/workflows/WorkflowFormStep.vue'
import WorkflowFormRail from '@/components/workflows/WorkflowFormRail.vue'
import WorkflowStepPicker from '@/components/workflows/WorkflowStepPicker.vue'
import WorkflowKindIcon from '@/components/workflows/WorkflowKindIcon.vue'
import WorkflowFormStarters from '@/components/workflows/WorkflowFormStarters.vue'
import { useWorkflowsStore } from '@/stores/workflows'
import { viewState } from '@/utils/loadingState'
import WorkflowPageState from './WorkflowPageState.vue'
import {
  approvalStep,
  approverAgent,
  assignKeys,
  deciderGap,
  fromDefinition,
  fromExample,
  needsApprovalAbove,
  placeOf,
  plainRefusal,
  placeDeciders,
  playbookStep,
  refusalWords,
  stepsComplete,
  toDefinition,
} from './workflowForm'
import { scheduleBlock, scheduleState, startConflictText } from './workflowSchedule'
import { starterChoices, startersBlock } from './workflowStarters'

const CHECK_DEBOUNCE_MS = 500

const route = useRoute()
const router = useRouter()
const store = useWorkflowsStore()

const editSlug = computed(() => (route.params?.slug ? String(route.params.slug) : null))
const isEdit = computed(() => Boolean(editSlug.value))

// The edit's read starts here, before the prefill watch below is set up: `loadForm` blanks the
// slot synchronously, so the watch's first (immediate) run never sees an earlier visit's data.
if (isEdit.value) store.loadForm(editSlug.value)
onMounted(() => {
  store.loadCatalog()
})

const catalog = computed(() => store.catalog.data)
const formRead = computed(() => (isEdit.value ? store.form.data : null))
const slot = computed(() => (isEdit.value ? store.form : store.catalog))
const view = computed(() => viewState({ ...slot.value, count: slot.value.data ? 1 : 0 }))
const editable = computed(() => !isEdit.value || formRead.value?.editable !== false)

// --- the draft -------------------------------------------------------------
const name = ref('')
const steps = ref([])
const openUid = ref(null)
const limits = reactive({ open_runs: null, waiting_approvals: null, starts: { count: null, per: 'hour' } })
let standing = null
let prefilled = false
// How a run starts: "By hand" until an edit's saved version says otherwise.
const schedule = reactive(scheduleState(null))
const baseSchedule = computed(() => (isEdit.value ? formRead.value?.definition?.schedule || null : null))
// Who can start a run: the agents named, by name; an edit starts from the saved list.
const starters = reactive([])
const baseStarters = computed(() => (isEdit.value ? formRead.value?.definition?.starters || null : null))
const starterOptions = computed(() => starterChoices(catalog.value, formRead.value?.starters || []))
const starterLabels = computed(() => starterOptions.value.filter((o) => starters.includes(o.agent)).map((o) => o.label))
const now = ref(new Date())
const clock = setInterval(() => (now.value = new Date()), 60_000)
onUnmounted(() => clearInterval(clock))

function setLimits(l) {
  if (!l) return
  limits.open_runs = l.open_runs ?? null
  limits.waiting_approvals = l.waiting_approvals ?? null
  limits.starts = { count: l.starts?.count ?? null, per: l.starts?.per || 'hour' }
}
// Prefill once: a new workflow takes the server's default limits; an edit the latest saved version.
watch(
  [() => store.catalog.hasLoaded || store.catalog.error, () => store.form.data],
  () => {
    if (prefilled) return
    if (!isEdit.value) {
      if (!catalog.value) return
      setLimits(catalog.value.limits?.defaults)
      prefilled = true
      return
    }
    const f = formRead.value
    if (!f || !(store.catalog.hasLoaded || store.catalog.error)) return
    name.value = f.workflow?.name || f.definition?.name || ''
    if (f.editable !== false) steps.value = fromDefinition(f.definition, catalog.value)
    Object.assign(schedule, scheduleState(f.definition?.schedule || null))
    starters.splice(0, starters.length, ...(Array.isArray(f.definition?.starters) ? f.definition.starters : []))
    setLimits(f.limits)
    standing = JSON.parse(JSON.stringify(f.limits || {}))
    prefilled = true
  },
  { immediate: true }
)

const limitsPlain = computed(() => ({
  open_runs: limits.open_runs,
  waiting_approvals: limits.waiting_approvals,
  starts: { count: limits.starts.count, per: limits.starts.per },
}))
const limitsChanged = computed(() => {
  if (!standing) return false
  const a = limitsPlain.value
  return a.open_runs !== standing.open_runs || a.waiting_approvals !== standing.waiting_approvals ||
    a.starts.count !== standing.starts?.count || a.starts.per !== standing.starts?.per
})

const body = computed(() =>
  toDefinition({
    name: name.value,
    steps: steps.value,
    catalog: catalog.value,
    base: isEdit.value ? formRead.value?.definition || null : null,
    limits: isEdit.value ? null : limitsPlain.value,
    schedule: scheduleBlock(schedule, baseSchedule.value),
    starters: startersBlock(starters, baseStarters.value),
  })
)
// A custom schedule's words are the server's own (the form read carries them), only for that very cron
// and that very switch: the server's sentence says on or off, so a moved switch has the form's own (ent#1655 F1).
const customText = computed(() => {
  const f = formRead.value
  const saved = f?.definition?.schedule
  if (!schedule.custom || saved?.cron !== schedule.custom) return ''
  return (saved.enabled !== false) === (schedule.enabled !== false) ? f.schedule_text || '' : ''
})
// A scheduled run starts with nothing given: the steps that take a value from the start, named.
const startConflict = computed(() => (schedule.mode === 'schedule' ? startConflictText(steps.value) : ''))
const bodyJson = computed(() => JSON.stringify(body.value))
const ready = computed(() => Boolean(name.value.trim()) && steps.value.length > 0 && stepsComplete(steps.value))
const keyToUid = computed(() => Object.fromEntries(Object.entries(assignKeys(steps.value)).map(([u, k]) => [k, u])))

// --- adding, moving, removing ----------------------------------------------
function addStep(choice) {
  const s = choice.kind === 'approval' ? approvalStep() : playbookStep(choice.agent, choice.playbook)
  steps.value.push(s)
  placeDeciders(steps.value, catalog.value)
  openUid.value = s.uid
}
function moveStep(i, by) {
  const j = i + by
  if (j < 0 || j >= steps.value.length) return
  const [s] = steps.value.splice(i, 1)
  steps.value.splice(j, 0, s)
}
function removeStep(i) {
  const [s] = steps.value.splice(i, 1)
  if (s && openUid.value === s.uid) openUid.value = null
}
const dragFrom = ref(-1)
function dropAt(i) {
  if (dragFrom.value < 0 || dragFrom.value === i) return
  moveStep(dragFrom.value, i - dragFrom.value)
  dragFrom.value = -1
}
const toggle = (uid) => (openUid.value = openUid.value === uid ? null : uid)
// A step added, removed, moved or re-picked (here or inside the step): an
// approval with no decider, or one on an agent the workflow no longer uses, is
// placed again. The shape counts playbook agents by position, not deciders.
watch(
  [() => steps.value.map((s) => (s.kind === 'playbook' ? `p:${s.agent || ''}` : `a:${s.uid}`)).join('|'), catalog],
  () => placeDeciders(steps.value, catalog.value)
)

// --- examples ----------------------------------------------------------------
const examples = computed(() => (Array.isArray(catalog.value?.examples) ? catalog.value.examples.slice(0, 2) : []))
const showExamples = computed(() => !isEdit.value && steps.value.length === 0 && examples.value.length > 0)
function useExample(ex) {
  steps.value = placeDeciders(fromExample(ex, catalog.value), catalog.value)
  if (!name.value.trim()) name.value = ex.name || ''
  openUid.value = steps.value.find((s) => s.note)?.uid || null
}
const exampleKind = (s) => (s.kind === 'approval' || s.resolved === 'person' ? 'person' : 'ai')

// --- the check read ------------------------------------------------------------
const check = ref(null) // { for: bodyJson, data }
const checking = ref(false)
const checkFailed = ref(null) // { text, title }
let timer = null
async function runCheck() {
  if (!ready.value) {
    check.value = null
    return null
  }
  const json = bodyJson.value
  checking.value = true
  const res = await store.checkDeclaration(JSON.parse(json), formRead.value?.workflow?.id || null)
  checking.value = false
  if (json !== bodyJson.value) return null // the draft moved on; the next check answers
  if (!res.ok) {
    checkFailed.value = res.message ? awayText(res.message) : null
    check.value = null
    return null
  }
  checkFailed.value = null
  check.value = { for: json, data: res.data }
  saveRefusal.value = null
  return res.data
}
watch(bodyJson, () => {
  if (timer) clearTimeout(timer)
  timer = setTimeout(runCheck, CHECK_DEBOUNCE_MS)
})
onUnmounted(() => timer && clearTimeout(timer))
const current = computed(() => (check.value && check.value.for === bodyJson.value ? check.value.data : null))
const canSave = computed(() => editable.value && ready.value && !startConflict.value && current.value?.ok === true && !saving.value)
// An approval step with no decider yet: its quiet sentence is why Create waits.
const saveReason = computed(() => startConflict.value || steps.value.map((_, i) => deciderGap(steps.value, i)).find(Boolean) || '')

// --- refusals, where they are shown ------------------------------------------
const saveRefusal = ref(null)
const refusals = computed(() => {
  if (saveRefusal.value) return [saveRefusal.value]
  return Array.isArray(current.value?.refusals) ? current.value.refusals : []
})
// A sentence shown away from its step leads with the step's number and name, never its key.
// A code is never shown: a text that does not read as a sentence is the plain fallback.
const awayText = (m) => refusalWords(m, { steps: steps.value, keys: assignKeys(steps.value) })
const placed = computed(() => {
  const out = { top: [], name: [], limits: [], starters: [], steps: {} }
  for (const r of refusals.value) {
    const at = placeOf(r, keyToUid.value)
    if (at === 'top') out.top.push(awayText(r.message))
    else if (at === 'name' || at === 'limits' || at === 'starters') out[at].push(awayText(r.message))
    else {
      const i = steps.value.findIndex((s) => s.uid === at)
      const st = steps.value[i]
      const agent = st?.kind === 'approval' ? approverAgent(steps.value, i) : st?.agent
      const plain = plainRefusal(r, st && { ...st, agent })
      ;(out.steps[at] ||= []).push(plain ? { text: plain, title: '' } : refusalWords(r.message))
    }
  }
  // "Cannot be undone" with no approval directly above: said at once, not after the check read.
  steps.value.forEach((s, i) => {
    if (!needsApprovalAbove(steps.value, i) || out.steps[s.uid]?.length) return
    out.steps[s.uid] = [{ text: plainRefusal({ code: 'irreversible_without_approval' }, s), title: '' }]
  })
  return out
})

// --- who must agree ------------------------------------------------------------
const agreements = computed(() => {
  const posOf = (keys) => (keys || []).map((k) => steps.value.findIndex((s) => s.uid === keyToUid.value[k]) + 1).filter((n) => n > 0)
  if (current.value && Array.isArray(current.value.agents) && current.value.agents.length) {
    return current.value.agents.map((a) => ({ ...a, positions: a.agreement === 'yours' ? [] : posOf(a.steps) }))
  }
  const seen = new Map()
  steps.value.forEach((s, i) => {
    if (s.kind !== 'playbook' || !s.agent) return
    const a = (catalog.value?.agents || []).find((x) => x.name === s.agent)
    if (!seen.has(s.agent)) {
      seen.set(s.agent, {
        agent: s.agent,
        agreement: a?.agreement || 'asked',
        decider: a?.decider || null,
        message: a?.agreement_message || '',
        positions: [],
      })
    }
    const row = seen.get(s.agent)
    if (row.agreement !== 'yours') row.positions.push(i + 1)
  })
  return [...seen.values()]
})

// --- save ----------------------------------------------------------------------
const saving = ref(false)
const outcomes = ref([]) // on an edit: one card per act
async function save() {
  if (!canSave.value) return
  saving.value = true
  outcomes.value = []
  const data = await runCheck()
  if (!data?.ok) {
    saving.value = false
    return
  }
  const sent = JSON.parse(bodyJson.value)
  if (!isEdit.value) {
    const res = await store.createWorkflow(sent)
    saving.value = false
    if (!res.ok) {
      saveRefusal.value = res.refusal
      return
    }
    router.push(`/enterprise/workflows/${encodeURIComponent(res.workflow?.slug || sent.slug)}`)
    return
  }
  const id = formRead.value?.workflow?.id
  if (limitsChanged.value) {
    const l = await store.setLimits(id, limitsPlain.value)
    outcomes.value.push({ what: 'limits', ok: l.ok, ...(l.ok ? { text: 'The new limits are saved.', title: '' } : awayText(l.refusal.message)) })
    if (l.ok) standing = JSON.parse(JSON.stringify(limitsPlain.value))
  }
  const v = await store.saveVersion(id, sent)
  outcomes.value.push({ what: 'version', ok: v.ok, ...(v.ok ? { text: 'The change is saved as a new version.', title: '' } : awayText(v.refusal.message)) })
  if (!v.ok) saveRefusal.value = v.refusal
  saving.value = false
}
const backTo = computed(() => (isEdit.value ? `/enterprise/workflows/${encodeURIComponent(editSlug.value)}` : '/enterprise/workflows'))
const crumb = computed(() => (isEdit.value ? name.value || formRead.value?.workflow?.name || 'Workflow' : 'New workflow'))
</script>

<template>
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <div class="p-4 sm:p-6 max-w-6xl mx-auto">
      <nav class="mb-2 text-[12.5px] text-gray-600 dark:text-gray-300" aria-label="Breadcrumb">
        <router-link to="/enterprise/workflows" class="hover:underline">Workflows</router-link> / {{ crumb }}<template v-if="isEdit"> / Change</template>
      </nav>
      <WorkflowPageState
        :state="view.state"
        :stale="view.stale"
        :subject="isEdit ? 'this workflow' : 'your playbooks'"
        :error="slot.error || ''"
        :retrying="slot.loading"
        @retry="isEdit ? store.loadForm(editSlug) : store.loadCatalog()"
      >
        <BaseCard v-if="!editable" data-testid="wf-form-readonly">
          <p class="text-sm text-gray-800 dark:text-gray-200">{{ formRead?.message || "This workflow can't be changed here." }}</p>
          <router-link :to="backTo" class="mt-2 inline-block text-sm text-action-primary-700 hover:underline dark:text-action-primary-300">Back to the workflow</router-link>
        </BaseCard>
        <template v-else>
          <div class="mb-6 flex flex-wrap items-start justify-between gap-3">
            <div class="w-full max-w-md">
              <input
                v-model="name"
                type="text"
                maxlength="200"
                aria-label="Workflow name"
                placeholder="Name this workflow"
                class="w-full rounded-lg border bg-white px-4 py-2.5 text-xl font-bold text-gray-900 placeholder:font-normal placeholder:text-gray-400 focus:outline-none focus:ring-2 focus:ring-action-primary-500/40 dark:bg-gray-800 dark:text-gray-100 dark:placeholder:text-gray-500"
                :class="placed.name.length ? 'border-status-danger-500' : 'border-gray-300 dark:border-gray-700'"
                data-testid="wf-form-name"
              />
              <p v-for="(m, i) in placed.name" :key="i" role="alert" class="mt-1 text-[12.5px] text-status-danger-700 dark:text-status-danger-400" data-testid="wf-form-name-refusal" :title="m.title || undefined">{{ m.text }}</p>
            </div>
            <div class="flex flex-col items-end gap-1">
              <div class="flex gap-2">
                <BaseButton variant="secondary" data-testid="wf-form-cancel" @click="router.push(backTo)">Cancel</BaseButton>
                <BaseButton :disabled="!canSave" :loading="saving" :title="saveReason || undefined" data-testid="wf-form-save" @click="save()">{{ isEdit ? 'Save changes' : 'Create workflow' }}</BaseButton>
              </div>
              <p v-if="saveReason" class="max-w-xs text-right text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-save-reason">{{ saveReason }}</p>
            </div>
          </div>

          <div v-if="placed.top.length || checkFailed" role="alert" class="mb-4 rounded-lg border border-status-danger-500/40 bg-status-danger-50 px-4 py-3 text-sm text-status-danger-700 dark:bg-status-danger-500/10 dark:text-status-danger-300" data-testid="wf-form-refusal">
            <p v-for="(m, i) in placed.top" :key="i" :title="m.title || undefined">{{ m.text }}</p>
            <p v-if="checkFailed" :title="checkFailed.title || undefined">{{ checkFailed.text }}</p>
          </div>

          <div class="grid grid-cols-1 gap-6 lg:grid-cols-[1fr_20rem]">
            <section aria-labelledby="wf-form-steps-title">
              <div class="mb-2 flex items-baseline justify-between">
                <h2 id="wf-form-steps-title" class="text-base font-[650] text-gray-900 dark:text-gray-100">Steps</h2>
                <span class="text-[12.5px] text-gray-500 dark:text-gray-400">They run in this order, top to bottom</span>
              </div>

              <div v-if="showExamples" class="mb-4" data-testid="wf-form-examples">
                <p class="mb-2 text-[12.5px] text-gray-600 dark:text-gray-400">Start from an example, or add your first step below.</p>
                <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <button
                    v-for="ex in examples"
                    :key="ex.id"
                    type="button"
                    class="rounded-lg border border-gray-200 bg-white p-4 text-left hover:border-action-primary-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:border-gray-700 dark:bg-gray-800 dark:hover:border-action-primary-400"
                    data-testid="wf-form-example"
                    @click="useExample(ex)"
                  >
                    <p class="font-[650] text-gray-900 dark:text-gray-100">{{ ex.name }}</p>
                    <p class="mt-1 text-[12.5px] text-gray-600 dark:text-gray-400">{{ ex.description }}</p>
                    <span class="mt-3 flex items-center gap-1" aria-hidden="true">
                      <template v-for="(s, i) in ex.steps || []" :key="i">
                        <span v-if="i" class="h-px w-1.5 bg-gray-300 dark:bg-gray-600" />
                        <WorkflowKindIcon :kind="exampleKind(s)" size="sm" :label="s.name" />
                      </template>
                    </span>
                  </button>
                </div>
              </div>

              <ol class="space-y-2" data-testid="wf-form-steps">
                <WorkflowFormStep
                  v-for="(s, i) in steps"
                  :key="s.uid"
                  :step="s"
                  :index="i"
                  :steps="steps"
                  :catalog="catalog"
                  :scheduled="schedule.mode === 'schedule'"
                  :open="openUid === s.uid"
                  :refusal="(placed.steps[s.uid] || []).map((m) => m.text).join(' ')"
                  :refusal-title="(placed.steps[s.uid] || []).map((m) => m.title).filter(Boolean).join(' ')"
                  @toggle="toggle(s.uid)"
                  @remove="removeStep(i)"
                  @move="moveStep(i, $event)"
                  @dragstart="dragFrom = i"
                  @drop="dropAt(i)"
                />
              </ol>
              <div class="mt-2 flex items-center gap-3">
                <span class="w-[4.25rem] flex-none text-right text-sm tabular-nums text-gray-500 dark:text-gray-400" aria-hidden="true">{{ steps.length + 1 }}</span>
                <div class="min-w-0 flex-1"><WorkflowStepPicker :catalog="catalog" @pick="addStep" /></div>
              </div>
            </section>

            <aside>
              <WorkflowFormRail
                :agreements="agreements"
                :limits="limits"
                :numbers="catalog?.limits || formRead?.limit_numbers || null"
                :limits-refusal="placed.limits.map((m) => m.text).join(' ')"
                :checking="checking"
                :schedule="schedule"
                :now="now"
                :schedule-text="customText"
                :schedule-conflict="startConflict"
                :starter-labels="starterLabels"
              />
              <WorkflowFormStarters
                class="mt-4"
                :picked="starters"
                :choices="starterOptions"
                :refusal="placed.starters.map((m) => m.text).join(' ')"
              />
              <div v-if="outcomes.length" class="mt-4 space-y-2">
                <BaseCard v-for="o in outcomes" :key="o.what" :data-testid="`wf-form-outcome-${o.what}`">
                  <p class="text-sm" :class="o.ok ? 'text-status-success-700 dark:text-status-success-300' : 'text-status-danger-700 dark:text-status-danger-400'" :title="o.title || undefined">{{ o.text }}</p>
                  <router-link v-if="o.what === 'version' && o.ok" :to="backTo" class="mt-1 inline-block text-[12.5px] text-action-primary-700 hover:underline dark:text-action-primary-300">Open the workflow</router-link>
                </BaseCard>
              </div>
            </aside>
          </div>
        </template>
      </WorkflowPageState>
    </div>
  </div>
</template>
