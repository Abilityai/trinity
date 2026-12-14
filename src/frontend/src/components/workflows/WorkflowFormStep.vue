<script setup>
/**
 * One step of the create-and-change form (trinity-enterprise#1655, mockups v2
 * "7-new-workflow" / "8-new-workflow-ready"). Closed: one row — drag handle,
 * number, kind icon, name, one quiet line, the playbook and its agent. Open, in
 * place: the name, the playbook's declared parameters as labelled fields (or
 * free "add a value" rows with the argument hint as placeholder), each value
 * typed or taken from an earlier step's result (a chip "Step name · result"),
 * optional instructions (not for a script), and the "Cannot be undone" and
 * "Only when…" switches. An approval step: who decides, in plain words.
 * No key, id or code is drawn.
 */
import { computed, ref, watch } from 'vue'
import { ChevronDownIcon, LockClosedIcon, XMarkIcon, PlusIcon } from '@heroicons/vue/20/solid'
import BaseToggle from '@/components/base/BaseToggle.vue'
import WorkflowKindIcon from './WorkflowKindIcon.vue'
import WorkflowPerson from './WorkflowPerson.vue'
import WorkflowStepPicker from './WorkflowStepPicker.vue'
import { FIELD_CLASS, FIELD_VALID_CLASS, LABEL_CLASS } from '@/components/base/fieldClasses'
import { START_OFF } from '@/views/enterprise/workflows/workflowSchedule'
import { APPROVER_ROLES, approvalChoices, approverAgent, choiceOf, deciderGap, fieldName, findPlaybook, resultsOf, roleWords, words } from '@/views/enterprise/workflows/workflowForm'

const props = defineProps({
  step: { type: Object, required: true },
  index: { type: Number, required: true },
  steps: { type: Array, required: true },
  catalog: { type: Object, default: null },
  open: { type: Boolean, default: false },
  refusal: { type: String, default: '' },
  refusalTitle: { type: String, default: '' },
  scheduled: { type: Boolean, default: false }, // "On a schedule" is chosen: no value from the start
})
const emit = defineEmits(['toggle', 'remove', 'move', 'dragstart', 'drop'])

// A setup alias: the step is the page's reactive draft, edited in place.
const s = computed(() => props.step)
const kind = computed(() => (s.value.kind === 'approval' ? 'person' : s.value.script ? 'script' : 'ai'))
const playbook = computed(() => findPlaybook(props.catalog, s.value.agent, s.value.playbook))
const params = computed(() => (Array.isArray(playbook.value?.parameters) ? playbook.value.parameters.filter((p) => p?.name) : []))
const hint = computed(() => playbook.value?.argument_hint || '')
const deciderAgent = computed(() => approverAgent(props.steps, props.index))
// Who decides, from the catalog (null when the catalog does not say).
const choices = computed(() => approvalChoices(props.catalog))
const decider = computed(() => choiceOf(choices.value, s.value, deciderAgent.value))
// No decider yet: one quiet sentence saying what brings one in.
const gap = computed(() => deciderGap(props.steps, props.index))
const choiceKey = (c) => `${c.agent}|${c.role}`
// The open list: only choices on agents this workflow's playbook steps use
// (above or below; the server refuses any other). The filled ones a person can
// pick; the step's own decider stays shown even when it is now unfilled, so the
// person sees why it must change. The unfilled rest fold behind one count line.
const SHOW_FIRST = 6
const showAllFilled = ref(false)
const showUnfilled = ref(false)
const usedAgents = computed(() => new Set(props.steps.filter((o) => o.kind === 'playbook' && o.agent).map((o) => o.agent)))
const ownChoices = computed(() => (choices.value || []).filter((c) => usedAgents.value.has(c.agent)))
const filledChoices = computed(() => ownChoices.value.filter((c) => c.filled))
const staleDecider = computed(() => (decider.value && !decider.value.filled ? decider.value : null))
const shownChoices = computed(() => {
  const filled = showAllFilled.value ? filledChoices.value : filledChoices.value.slice(0, SHOW_FIRST)
  return staleDecider.value ? [staleDecider.value, ...filled] : filled
})
const moreFilled = computed(() => filledChoices.value.length > SHOW_FIRST && !showAllFilled.value)
const unfilledChoices = computed(() => ownChoices.value.filter((c) => !c.filled && c !== staleDecider.value))
const pickedChoice = computed({
  get: () => (decider.value ? choiceKey(decider.value) : ''),
  set: (val) => {
    const c = (choices.value || []).find((x) => choiceKey(x) === val)
    if (!c) return
    s.value.role = c.role
    s.value.agent = c.agent
    s.value.undecided = false
  },
})

const quiet = computed(() => {
  if (s.value.note) return s.value.note
  if (s.value.kind === 'approval') return gap.value || 'The run waits here for a yes or a no.'
  if (s.value.whenOn && s.value.when?.field) return `Runs only when ${words(s.value.when.field)} is ${s.value.when.equals || '…'}.`
  return s.value.instructions || playbook.value?.description || ''
})

// Earlier steps' results, for a value or an "Only when" field.
const earlier = computed(() =>
  props.steps.slice(0, props.index).flatMap((o) => resultsOf(o, props.catalog).map((r) => ({ step: o.uid, stepName: o.name, field: r.name })))
)
const chipText = (v) => {
  const src = props.steps.find((o) => o.uid === v.from?.step)
  return `${src?.name || 'An earlier step'} · ${words(v.from?.field)}`
}

// The values the step shows: one per declared parameter, else the free rows.
const valueFor = (name) => s.value.values.find((x) => fieldName(x.name) === fieldName(name))
watch(
  params,
  (ps) => {
    for (const p of ps) if (!valueFor(p.name)) s.value.values.push({ name: fieldName(p.name), mode: 'text', text: '' })
  },
  { immediate: true }
)
const shown = computed(() => (params.value.length ? params.value.map((p) => ({ p, v: valueFor(p.name) })).filter((x) => x.v) : s.value.values.map((v) => ({ p: null, v }))))
const target = ref(-1)
function addValue() {
  s.value.values.push({ name: '', mode: 'text', text: '' })
}
function useResult(r) {
  let i = target.value
  if (i < 0 || i >= shown.value.length) i = shown.value.findIndex(({ v }) => v.mode === 'text' && !v.text)
  if (i < 0) {
    s.value.values.push({ name: r.field, mode: 'from', text: '', from: { step: r.step, field: r.field } })
    return
  }
  const v = shown.value[i].v
  v.mode = 'from'
  v.from = { step: r.step, field: r.field }
}
function clearFrom(v) {
  v.mode = 'text'
  v.from = null
  v.spec = null
  v.text = ''
}
function removeValue(v) {
  s.value.values.splice(s.value.values.indexOf(v), 1)
}
const labelOf = (p) => p.label || p.title || words(p.name).replace(/^./, (c) => c.toUpperCase())

// "Only when…": one field of an earlier step equals one value.
const whenChoice = computed({
  get: () => (s.value.when?.step ? `${s.value.when.step}|${s.value.when.field}` : ''),
  set: (val) => {
    const [step, field] = String(val).split('|')
    s.value.when = { ...s.value.when, step: step || '', field: field || '' }
  },
})

// An example step to resolve: one agent to choose, or a playbook to pick.
function repick(choice) {
  if (choice.kind !== 'playbook') return
  s.value.agent = choice.agent
  s.value.playbook = choice.playbook.name
  s.value.script = Boolean(choice.playbook.script)
  s.value.note = null
}
function choose(agent) {
  const p = findPlaybook(props.catalog, agent, s.value.playbook)
  s.value.agent = agent
  s.value.script = Boolean(p?.script)
  s.value.note = null
}
const playbookAgents = computed(() => [...new Set(props.steps.filter((o) => o.kind === 'playbook' && o.agent).map((o) => o.agent))])

function onHandleKey(e) {
  if (e.key === 'ArrowUp') { e.preventDefault(); emit('move', -1) }
  else if (e.key === 'ArrowDown') { e.preventDefault(); emit('move', 1) }
}
const inputClass = [FIELD_CLASS, FIELD_VALID_CLASS]
</script>

<template>
  <li
    class="rounded-lg border bg-white dark:bg-gray-800"
    :class="open ? 'border-action-primary-500 dark:border-action-primary-400' : refusal || step.note ? 'border-status-warning-500/60' : 'border-gray-200 dark:border-gray-700'"
    data-testid="wf-form-step"
    :data-step-name="step.name"
    @dragover.prevent
    @drop.prevent="emit('drop')"
  >
    <div class="flex min-w-0 items-center gap-3 px-3 py-3">
      <button
        type="button"
        draggable="true"
        class="flex-none cursor-grab rounded p-1 text-gray-400 hover:text-gray-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:text-gray-500 dark:hover:text-gray-300"
        :aria-label="`Move ${step.name}: use the up and down arrow keys`"
        data-testid="wf-form-step-handle"
        @keydown="onHandleKey"
        @dragstart="emit('dragstart')"
      >
        <svg class="h-4 w-4" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><circle cx="7" cy="5" r="1.5" /><circle cx="13" cy="5" r="1.5" /><circle cx="7" cy="10" r="1.5" /><circle cx="13" cy="10" r="1.5" /><circle cx="7" cy="15" r="1.5" /><circle cx="13" cy="15" r="1.5" /></svg>
      </button>
      <span class="w-5 flex-none text-right text-sm tabular-nums text-gray-500 dark:text-gray-400">{{ index + 1 }}</span>
      <WorkflowKindIcon :kind="kind" />
      <div class="min-w-0 flex-1">
        <input
          v-if="open"
          v-model="s.name"
          type="text"
          maxlength="80"
          aria-label="Step name"
          :class="[...inputClass, 'max-w-xs font-[650]']"
          data-testid="wf-form-step-name"
        />
        <template v-else>
          <p class="flex min-w-0 items-center gap-2">
            <span class="truncate font-[650] text-gray-900 dark:text-gray-100" data-testid="wf-form-step-title">{{ step.name }}</span>
            <span v-if="step.irreversible" class="inline-flex flex-none items-center gap-1 text-[12.5px] text-status-danger-700 dark:text-status-danger-400" data-testid="wf-form-step-irreversible"><LockClosedIcon class="h-3.5 w-3.5" aria-hidden="true" />Cannot be undone</span>
          </p>
          <p class="truncate text-[12.5px]" :class="step.note ? 'text-status-warning-700 dark:text-status-warning-400' : 'text-gray-600 dark:text-gray-400'" :title="quiet || undefined" data-testid="wf-form-step-quiet">{{ quiet }}</p>
        </template>
      </div>
      <template v-if="step.kind === 'playbook'">
        <span v-if="step.playbook" class="hidden flex-none font-mono text-[13px] text-gray-700 dark:text-gray-300 sm:inline">/{{ step.playbook }}</span>
        <WorkflowPerson v-if="step.agent" :name="step.agent" class="flex-none text-sm text-gray-900 dark:text-gray-100" />
      </template>
      <span v-else-if="decider" class="flex min-w-0 flex-none items-center gap-2" data-testid="wf-form-step-decider-closed">
        <WorkflowPerson v-for="p in decider.people" :key="p" :name="p" class="text-sm text-gray-900 dark:text-gray-100" />
        <span class="hidden truncate text-[12.5px] text-gray-600 dark:text-gray-400 sm:inline" data-testid="wf-form-step-decider-label">{{ decider.people.length ? decider.label : decider.message || decider.label }}</span>
      </span>
      <span v-else-if="!gap" class="hidden flex-none truncate text-[12.5px] text-gray-600 dark:text-gray-400 sm:inline">{{ roleWords(step.role, deciderAgent) }}</span>
      <button
        type="button"
        class="flex-none rounded p-1 text-gray-500 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:text-gray-400 dark:hover:text-gray-200"
        :aria-expanded="open ? 'true' : 'false'"
        :aria-label="open ? `Close ${step.name}` : `Open ${step.name}`"
        data-testid="wf-form-step-toggle"
        @click="emit('toggle')"
      ><ChevronDownIcon class="h-4 w-4 transition-transform" :class="open ? 'rotate-180' : ''" aria-hidden="true" /></button>
    </div>
    <p v-if="refusal" role="alert" :title="refusalTitle || undefined" class="px-4 pb-3 pl-[5.5rem] text-[12.5px] text-status-danger-700 dark:text-status-danger-400" data-testid="wf-form-step-refusal">{{ refusal }}</p>

    <div v-if="open" class="space-y-4 border-t border-gray-200 px-4 py-4 pl-[5.5rem] dark:border-gray-700" data-testid="wf-form-step-body">
      <!-- An example step to resolve. -->
      <template v-if="step.note">
        <p class="text-[12.5px] text-status-warning-700 dark:text-status-warning-400" data-testid="wf-form-step-note">{{ step.note }}</p>
        <div v-if="step.candidates && step.candidates.length > 1" class="flex flex-wrap gap-2" data-testid="wf-form-step-choose">
          <button v-for="a in step.candidates" :key="a" type="button" class="rounded-full border border-gray-300 px-3 py-1 text-[12.5px] text-gray-800 hover:bg-gray-100 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-750" @click="choose(a)">{{ a }}</button>
        </div>
        <WorkflowStepPicker v-else :catalog="catalog" :approvals="false" placeholder="Pick a playbook: type /" testid="wf-form-step-repick" @pick="repick" />
      </template>

      <template v-if="step.kind === 'approval'">
        <fieldset v-if="choices" data-testid="wf-form-step-decider">
          <legend :class="[LABEL_CLASS, 'mb-1']">Who decides</legend>
          <p v-if="gap" class="text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-step-no-decider">{{ gap }}</p>
          <label
            v-for="c in shownChoices"
            :key="choiceKey(c)"
            class="flex items-start gap-2 py-1 text-sm"
            :class="c.filled ? 'text-gray-800 dark:text-gray-200' : 'text-gray-500 dark:text-gray-400'"
            data-testid="wf-form-decider-option"
          >
            <input v-model="pickedChoice" type="radio" class="mt-1" :value="choiceKey(c)" :name="`wf-decider-${step.uid}`" :disabled="!c.filled" />
            <span class="min-w-0">
              <span class="flex min-w-0 flex-wrap items-center gap-x-2" data-testid="wf-form-decider-text">
                <WorkflowPerson v-for="p in c.people" :key="p" :name="p" />
                <span class="truncate text-[12.5px] text-gray-500 dark:text-gray-400" data-testid="wf-form-decider-label"><template v-if="c.people.length">· </template>{{ c.label }}</span>
              </span>
              <span v-if="!c.filled && c.message" class="block text-[12.5px] text-status-warning-700 dark:text-status-warning-400" data-testid="wf-form-decider-message">{{ c.message }}</span>
            </span>
          </label>
          <button v-if="moreFilled" type="button" class="py-1 text-[12.5px] text-action-primary-700 hover:underline dark:text-action-primary-300" data-testid="wf-form-decider-show-all" @click="showAllFilled = true">Show all</button>
          <template v-if="unfilledChoices.length">
            <button
              type="button"
              class="py-1 text-left text-[12.5px] text-gray-500 hover:underline dark:text-gray-400"
              :aria-expanded="showUnfilled ? 'true' : 'false'"
              data-testid="wf-form-decider-unfilled-toggle"
              @click="showUnfilled = !showUnfilled"
            >{{ unfilledChoices.length }} {{ unfilledChoices.length === 1 ? 'other has' : 'others have' }} nobody to decide yet</button>
            <template v-if="showUnfilled">
              <label v-for="c in unfilledChoices" :key="choiceKey(c)" class="flex items-start gap-2 py-1 text-sm text-gray-500 dark:text-gray-400" data-testid="wf-form-decider-unfilled">
                <input type="radio" class="mt-1" :value="choiceKey(c)" :name="`wf-decider-${step.uid}`" disabled />
                <span class="min-w-0">
                  <span class="block">{{ c.label }}</span>
                  <span v-if="c.message" class="block text-[12.5px]">{{ c.message }}</span>
                </span>
              </label>
            </template>
          </template>
        </fieldset>
        <fieldset v-else data-testid="wf-form-step-decider">
          <legend :class="[LABEL_CLASS, 'mb-1']">Who decides</legend>
          <label v-for="r in APPROVER_ROLES" :key="r.role" class="flex items-center gap-2 py-1 text-sm text-gray-800 dark:text-gray-200">
            <input v-model="s.role" type="radio" :value="r.role" :name="`wf-role-${step.uid}`" :data-testid="`wf-form-step-role-${r.role}`" />
            {{ r.words(deciderAgent || 'its agent') }}
          </label>
          <label v-if="playbookAgents.length > 1" class="mt-2 flex items-center gap-2 text-[12.5px] text-gray-600 dark:text-gray-400">
            For the agent
            <select v-model="s.agent" :class="[...inputClass, 'w-auto']" data-testid="wf-form-step-decider-agent">
              <option :value="null">{{ deciderAgent }} (the step it releases)</option>
              <option v-for="a in playbookAgents" :key="a" :value="a">{{ a }}</option>
            </select>
          </label>
        </fieldset>
      </template>

      <template v-else-if="!step.note">
        <div v-if="shown.length || !params.length" class="grid grid-cols-1 gap-3 sm:grid-cols-2" data-testid="wf-form-step-values">
          <div v-for="({ p, v }, i) in shown" :key="i" class="min-w-0" data-testid="wf-form-value">
            <label v-if="p" :class="[LABEL_CLASS, 'mb-1']" :title="p.description || undefined">{{ labelOf(p) }}</label>
            <input
              v-else
              v-model="v.name"
              type="text"
              aria-label="What this value is called"
              placeholder="Name of the value"
              :class="[...inputClass, 'mb-1 !py-1 text-[12.5px]']"
              data-testid="wf-form-value-name"
            />
            <div v-if="v.mode === 'from'" :class="[...inputClass, 'flex items-center']">
              <span class="inline-flex min-w-0 items-center gap-1 rounded bg-action-primary-100 px-2 py-0.5 text-[12.5px] font-[550] text-action-primary-700 dark:bg-action-primary-500/16 dark:text-action-primary-300" data-testid="wf-form-value-chip">
                <span class="truncate">{{ chipText(v) }}</span>
                <button type="button" class="flex-none" :aria-label="`Stop taking ${chipText(v)}`" @click="clearFrom(v)"><XMarkIcon class="h-3.5 w-3.5" aria-hidden="true" /></button>
              </span>
            </div>
            <div v-else-if="v.mode === 'start'" :class="[...inputClass, 'flex items-center']">
              <span
                class="inline-flex min-w-0 items-center gap-1 rounded px-2 py-0.5 text-[12.5px] font-[550]"
                :class="scheduled ? 'bg-status-warning-100 text-status-warning-700 dark:bg-status-warning-500/16 dark:text-status-warning-300' : 'bg-gray-100 text-gray-700 dark:bg-gray-750 dark:text-gray-300'"
                data-testid="wf-form-value-start"
              >
                <span class="truncate">From the start</span>
                <button type="button" class="flex-none" aria-label="Stop taking this value from the start" @click="clearFrom(v)"><XMarkIcon class="h-3.5 w-3.5" aria-hidden="true" /></button>
              </span>
            </div>
            <div v-else class="flex items-center gap-1">
              <input
                v-model="v.text"
                type="text"
                :aria-label="p ? labelOf(p) : v.name || 'Value'"
                :placeholder="p ? p.description || '' : hint"
                :class="inputClass"
                data-testid="wf-form-value-text"
                @focus="target = i"
              />
              <button v-if="!p" type="button" class="flex-none rounded p-1 text-gray-400 hover:text-gray-600 dark:text-gray-500 dark:hover:text-gray-300" aria-label="Remove this value" @click="removeValue(v)"><XMarkIcon class="h-4 w-4" aria-hidden="true" /></button>
            </div>
          </div>
          <div v-if="!params.length" class="flex items-end">
            <button type="button" class="inline-flex items-center gap-1 text-[12.5px] text-action-primary-700 hover:underline dark:text-action-primary-300" data-testid="wf-form-value-add" @click="addValue()"><PlusIcon class="h-4 w-4" aria-hidden="true" />Add a value</button>
          </div>
        </div>

        <p v-if="scheduled" class="text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-step-start-off">{{ START_OFF }}</p>

        <div v-if="!step.script">
          <label :for="`wf-instr-${step.uid}`" :class="[LABEL_CLASS, 'mb-1']">Instructions <span class="font-normal text-gray-500 dark:text-gray-400">· optional</span></label>
          <textarea :id="`wf-instr-${step.uid}`" v-model="s.instructions" rows="3" maxlength="1200" :class="inputClass" data-testid="wf-form-step-instructions" />
        </div>
        <p v-else class="text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-step-script">This playbook is a script; it takes values only.</p>

        <div v-if="earlier.length" class="flex flex-wrap items-center gap-2 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-use-earlier">
          Use from earlier steps
          <button
            v-for="r in earlier"
            :key="`${r.step}|${r.field}`"
            type="button"
            class="inline-flex items-center gap-1 rounded-full border border-gray-300 px-2.5 py-0.5 text-gray-800 hover:bg-gray-100 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-750"
            :title="`${r.stepName} · ${words(r.field)}`"
            data-testid="wf-form-use-result"
            @click="useResult(r)"
          ><PlusIcon class="h-3.5 w-3.5" aria-hidden="true" />{{ words(r.field) }}</button>
        </div>
      </template>

      <div class="flex flex-wrap items-center gap-6">
        <BaseToggle v-if="step.kind === 'playbook'" v-model="s.irreversible" label="Cannot be undone" data-testid="wf-form-step-irreversible-toggle" />
        <BaseToggle v-model="s.whenOn" label="Only when…" :disabled="!earlier.length" data-testid="wf-form-step-when-toggle" />
        <button type="button" class="ml-auto text-[12.5px] text-gray-600 hover:text-status-danger-700 dark:text-gray-400 dark:hover:text-status-danger-400" data-testid="wf-form-step-remove" @click="emit('remove')">Remove step</button>
      </div>
      <div v-if="s.whenOn" class="flex flex-wrap items-center gap-2 text-[12.5px] text-gray-700 dark:text-gray-300" data-testid="wf-form-step-when">
        Only when
        <select v-model="whenChoice" :class="[...inputClass, 'w-auto']" aria-label="Result it reads" data-testid="wf-form-step-when-field">
          <option value="">Pick a result</option>
          <option v-for="r in earlier" :key="`${r.step}|${r.field}`" :value="`${r.step}|${r.field}`">{{ r.stepName }} · {{ words(r.field) }}</option>
        </select>
        is
        <input v-model="s.when.equals" type="text" aria-label="The value it must be" :class="[...inputClass, 'w-40']" data-testid="wf-form-step-when-equals" />
      </div>
    </div>
  </li>
</template>
