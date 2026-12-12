<script setup>
/**
 * The workflow flow diagram (trinity-enterprise#1551).
 *
 * Draws the steps of a workflow left to right from `utils/workflowLayout.js`:
 * a card per step (readable name, agent, kind chip), the approval card
 * dashed, a "cannot be undone" note under an irreversible step, an optional
 * pill per step (e.g. "2 waiting") and an optional per-run state per step.
 * A wide flow first shrinks its gaps, then its cards, to fit the width it
 * has; past that it scrolls inside a bounded region, never the page. Below
 * the `sm` breakpoint the same steps render as a vertical list with a
 * "Runs after" line each.
 *
 * Only plain words reach the screen: a step's `key` is a handle for the
 * layout and the `select` event, never rendered.
 *
 * Props
 *   steps   [{ key, name, agent?, kind?: 'script'|'ai'|'person', approval?,
 *              irreversible?, after?: [key] }]
 *   pills   { [key]: { text, tone? } }    tone = a BaseBadge variant
 *   states  { [key]: 'done'|'working'|'waiting'|'stopped'|'not_started'|'unknown' }
 *   selectedKey, selectable
 */
import { computed, ref } from 'vue'
import { CheckIcon, LockClosedIcon } from '@heroicons/vue/20/solid'
import BaseBadge from '@/components/base/BaseBadge.vue'
import WorkflowKindIcon from './WorkflowKindIcon.vue'
import WorkflowPerson from './WorkflowPerson.vue'
import { layoutWorkflow, CARD_H } from '@/utils/workflowLayout'
import { seatShort } from '@/views/enterprise/workflows/workflowWords'
import { useContainerWidth } from '@/composables/useContainerWidth'

const props = defineProps({
  steps: { type: Array, default: () => [] },
  pills: { type: Object, default: () => ({}) },
  states: { type: Object, default: null },
  selectedKey: { type: [String, Number], default: null },
  selectable: { type: Boolean, default: false },
  label: { type: String, default: 'Workflow steps' },
  // What the box's second line names: the agent (or the person who decides), or the skill it runs.
  sub: { type: String, default: 'agent' },
})
const emit = defineEmits(['select'])


// Per-run state: the words under the agent, the card border, the ink of the words.
const STATE = {
  done: {
    text: 'Done',
    border: 'border-status-success-500 dark:border-status-success-400',
    ink: 'text-status-success-700 dark:text-status-success-400',
  },
  working: {
    text: 'Working',
    border: 'border-status-info-500 dark:border-status-info-400',
    ink: 'text-status-info-700 dark:text-status-info-400',
  },
  waiting: {
    text: 'Waiting on a person',
    border: 'border-status-urgent-500 dark:border-status-urgent-400',
    ink: 'text-status-urgent-700 dark:text-status-urgent-400',
  },
  stopped: {
    text: 'Stopped',
    border: 'border-status-danger-500 dark:border-status-danger-400',
    ink: 'text-status-danger-700 dark:text-status-danger-400',
  },
  not_started: {
    text: 'Not started',
    border: 'border-gray-200 dark:border-gray-750',
    ink: 'text-gray-500 dark:text-gray-400',
  },
  unknown: {
    text: 'Unknown',
    border: 'border-gray-300 dark:border-gray-700',
    ink: 'text-gray-600 dark:text-gray-300',
  },
}

// The canvas's own width: a wide flow shrinks its gaps, then its cards, to fit
// before it scrolls (32 = the canvas padding either side).
const canvasEl = ref(null)
const canvasW = useContainerWidth(canvasEl)
const layout = computed(() => layoutWorkflow(props.steps, { available: Math.max(0, canvasW.value - 32) }))
const canvasH = computed(() => layout.value.height)
// The count bubble and the done tick sit on a card's top-right corner, inside this pad.
const topPad = computed(() => 16)

const nameOf = computed(() => {
  const m = new Map()
  for (const s of props.steps) if (s) m.set(s.key, s.name || 'Unnamed step')
  return m
})

function stateOf(step) {
  if (!props.states) return null
  return STATE[props.states[step.key]] || STATE.unknown
}
function borderOf(step) {
  const st = stateOf(step)
  if (st) return st.border
  if (step.approval) return 'border-status-urgent-500 dark:border-status-urgent-400'
  return 'border-gray-200 dark:border-gray-700'
}
// The person on the box: the step's agent, or for an approval the first person who decides today.
function whoOf(step) {
  return (step.approval?.deciders_email || [])[0] || step.agent || step.approval?.agent || ''
}
function subOf(step) {
  if (props.sub === 'skill') return step.playbook_name || (step.approval ? seatShort(step.approval.text) : '')
  return shortWho(step)
}
// A person step on the skill view names its seat in short words, with no avatar (#1639).
const seatOnly = (step) => props.sub === 'skill' && !step.playbook_name && Boolean(step.approval)
const shortWho = (step) => whoOf(step) || 'No agent yet'
const undoText = (step) => step.irreversible_text || 'Cannot be undone.'
const BUBBLE = {
  urgent: 'bg-status-urgent-600 text-white',
  info: 'bg-status-info-600 text-white',
}
function pillOf(step) {
  const p = props.pills && props.pills[step.key]
  if (!p || (p.text == null || p.text === '')) return null
  return { text: String(p.text), tone: p.tone || 'neutral', title: p.title || '' }
}
function joinNames(names) {
  if (names.length <= 1) return names.join('')
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}
function runsAfter(step) {
  const names = (step.after || []).filter((k) => nameOf.value.has(k)).map((k) => nameOf.value.get(k))
  return names.length ? `Runs after ${joinNames(names)}` : 'Runs first'
}
function edgeLabel(line) {
  return `From ${nameOf.value.get(line.from)} to ${nameOf.value.get(line.to)}`
}

// Phone list: column order, then row order — the same reading order as the diagram.
const ordered = computed(() =>
  [...layout.value.nodes].sort((a, b) => a.col - b.col || a.row - b.row).map((n) => n.step)
)

function onSelect(step) {
  if (props.selectable) emit('select', step.key)
}
</script>

<template>
  <div data-testid="workflow-flow">
    <!-- Wide screens: the diagram, scrolling inside its own bounded region. -->
    <div
      class="hidden sm:block max-h-[36rem] overflow-auto overscroll-contain rounded-lg"
      role="region"
      :aria-label="label"
      tabindex="0"
      data-testid="workflow-flow-canvas"
      ref="canvasEl"
    >
      <div class="relative" :style="{ width: `${layout.width + 32}px`, height: `${canvasH + topPad + 16}px` }" data-testid="workflow-flow-inner">
        <svg
          :style="{ top: `${topPad}px` }"
          class="absolute left-4 overflow-visible text-gray-400 dark:text-gray-500"
          :width="layout.width"
          :height="canvasH"
          fill="none"
          stroke="currentColor"
          stroke-width="1.5"
          stroke-linecap="round"
        >
          <defs>
            <marker id="wf-arrow-head" orient="auto" markerWidth="5" markerHeight="5" refX="2" refY="2" overflow="visible">
              <path d="M0 0 L4 2 L0 4 Z" fill="currentColor" stroke="none" />
            </marker>
          </defs>
          <template v-for="(l, i) in layout.lines" :key="i">
            <line
              v-if="l.kind === 'arrow'"
              :x1="l.x1"
              :y1="l.y1"
              :x2="l.x2 - 4"
              :y2="l.y2"
              marker-end="url(#wf-arrow-head)"
              role="img"
              :aria-label="edgeLabel(l)"
            />
            <line v-else :x1="l.x1" :y1="l.y1" :x2="l.x2" :y2="l.y2" aria-hidden="true" />
          </template>
        </svg>

        <div
          v-for="n in layout.nodes"
          :key="n.key"
          class="absolute flex items-center"
          :style="{ left: `${n.x + 16}px`, top: `${n.y + topPad}px`, width: `${layout.cardW}px`, height: `${CARD_H}px` }"
        >
          <component
            :is="selectable ? 'button' : 'div'"
            :type="selectable ? 'button' : undefined"
            :aria-pressed="selectable ? selectedKey === n.key : undefined"
            class="relative flex w-full h-16 items-center gap-2.5 text-left rounded-lg border bg-white dark:bg-gray-800 px-2.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40"
            :class="[
              borderOf(n.step),
              selectedKey === n.key ? 'ring-2 ring-action-primary-500/40 dark:ring-action-primary-400/40' : '',
              states && states[n.key] === 'not_started' ? 'opacity-50' : '',
            ]"
            data-testid="workflow-step"
            @click="onSelect(n.step)"
          >
            <WorkflowKindIcon :kind="n.step.kind" :label="n.step.kind_label" data-testid="workflow-step-kind" />
            <span class="min-w-0 flex-1">
              <span class="block truncate text-[13px] font-[650] text-gray-900 dark:text-gray-100" :title="n.step.name">{{ n.step.name || 'Unnamed step' }}</span>
              <span class="flex min-w-0 items-center gap-1.5 text-[12px] text-gray-600 dark:text-gray-300" data-testid="workflow-step-sub">
                <WorkflowPerson v-if="sub === 'skill' && !seatOnly(n.step)" :name="whoOf(n.step)" bare size="xs" />
                <span v-if="sub === 'skill'" class="truncate" :title="seatOnly(n.step) ? n.step.approval.text : subOf(n.step)">{{ subOf(n.step) }}</span>
                <WorkflowPerson v-else :name="whoOf(n.step)" size="xs" />
              </span>
            </span>
            <span v-if="n.step.irreversible" class="flex-none" :title="undoText(n.step)" data-testid="workflow-step-irreversible">
              <LockClosedIcon class="h-3.5 w-3.5 text-status-danger-600 dark:text-status-danger-400" aria-hidden="true" />
              <span class="sr-only">{{ undoText(n.step) }}</span>
            </span>
            <span v-if="stateOf(n.step)" class="sr-only" data-testid="workflow-step-state">{{ stateOf(n.step).text }}</span>
            <span
              v-if="states && states[n.key] === 'done'"
              class="absolute -top-2 -right-2 inline-flex h-4 w-4 items-center justify-center rounded-full bg-status-success-600 text-white"
              aria-hidden="true"
              data-testid="workflow-step-done"
            ><CheckIcon class="h-3 w-3" /></span>
            <span
              v-if="pillOf(n.step)"
              class="absolute -top-2.5 -right-2.5 inline-flex h-5 min-w-[1.25rem] items-center justify-center rounded-full px-1 text-[11px] font-[650] tabular-nums ring-2 ring-white dark:ring-gray-800"
              :class="BUBBLE[pillOf(n.step).tone] || 'bg-gray-500 text-white'"
              :title="pillOf(n.step).title || undefined"
              data-testid="workflow-step-pill"
            >{{ pillOf(n.step).text }}</span>
          </component>
        </div>
      </div>
    </div>

    <!-- Phone width: a vertical list with a "runs after" line per step. -->
    <ol class="sm:hidden space-y-2" :aria-label="label" data-testid="workflow-flow-list">
      <li v-for="step in ordered" :key="step.key">
        <component
          :is="selectable ? 'button' : 'div'"
          :type="selectable ? 'button' : undefined"
          :aria-pressed="selectable ? selectedKey === step.key : undefined"
          class="flex w-full items-center gap-2.5 text-left rounded-lg border bg-white dark:bg-gray-800 px-2.5 py-2"
          :class="[borderOf(step), states && states[step.key] === 'not_started' ? 'opacity-50' : '']"
          @click="onSelect(step)"
        >
          <WorkflowKindIcon :kind="step.kind" :label="step.kind_label" />
          <span class="min-w-0 flex-1">
            <span class="block truncate text-sm font-[650] text-gray-900 dark:text-gray-100">{{ step.name || 'Unnamed step' }}</span>
            <span class="block truncate text-[12px] text-gray-600 dark:text-gray-300" data-testid="workflow-step-runs-after">{{ runsAfter(step) }}</span>
          </span>
          <BaseBadge v-if="pillOf(step)" :variant="pillOf(step).tone" size="sm">{{ pillOf(step).text }}</BaseBadge>
          <LockClosedIcon v-if="step.irreversible" class="h-3.5 w-3.5 flex-none text-status-danger-600 dark:text-status-danger-400" :title="undoText(step)" aria-hidden="true" />
          <span v-if="stateOf(step)" class="sr-only">{{ stateOf(step).text }}</span>
        </component>
      </li>
    </ol>
  </div>
</template>
