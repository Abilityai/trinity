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
import BaseBadge from '@/components/base/BaseBadge.vue'
import { layoutWorkflow, CARD_H } from '@/utils/workflowLayout'
import { useContainerWidth } from '@/composables/useContainerWidth'

const props = defineProps({
  steps: { type: Array, default: () => [] },
  pills: { type: Object, default: () => ({}) },
  states: { type: Object, default: null },
  selectedKey: { type: [String, Number], default: null },
  selectable: { type: Boolean, default: false },
  label: { type: String, default: 'Workflow steps' },
})
const emit = defineEmits(['select'])

const KIND = {
  script: { text: 'Script', variant: 'neutral' },
  ai: { text: 'AI', variant: 'purple' },
  person: { text: 'Person', variant: 'urgent' },
}
const UNKNOWN_KIND = { text: 'Not known yet', variant: 'neutral' }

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

const NOTE_H = 40
// The canvas's own width: a wide flow shrinks its gaps, then its cards, to fit
// before it scrolls (32 = the canvas padding either side).
const canvasEl = ref(null)
const canvasW = useContainerWidth(canvasEl)
const layout = computed(() => layoutWorkflow(props.steps, { available: Math.max(0, canvasW.value - 32) }))
const anyIrreversible = computed(() => props.steps.some((s) => s && s.irreversible))
const canvasH = computed(() => layout.value.height + (anyIrreversible.value ? NOTE_H : 0))
// A count pill sits fully above its card's top edge, so the canvas keeps room
// for it over the first row when any step carries one (#1639).
const PILL_ROOM = 14
const topPad = computed(() => 16 + (Object.values(props.pills || {}).some((p) => p && p.text) ? PILL_ROOM : 0))

const nameOf = computed(() => {
  const m = new Map()
  for (const s of props.steps) if (s) m.set(s.key, s.name || 'Unnamed step')
  return m
})

function kindOf(step) {
  return KIND[step.kind] || UNKNOWN_KIND
}
function stateOf(step) {
  if (!props.states) return null
  return STATE[props.states[step.key]] || STATE.unknown
}
function borderOf(step) {
  const st = stateOf(step)
  if (st) return st.border
  if (step.approval) return 'border-status-urgent-500 dark:border-status-urgent-400'
  return 'border-gray-300 dark:border-gray-700'
}
function pillOf(step) {
  const p = props.pills && props.pills[step.key]
  if (!p || !p.text) return null
  return { text: p.text, tone: p.tone || 'neutral' }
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
          stroke-width="2"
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
          class="absolute"
          :style="{ left: `${n.x + 16}px`, top: `${n.y + topPad}px`, width: `${layout.cardW}px` }"
        >
          <component
            :is="selectable ? 'button' : 'div'"
            :type="selectable ? 'button' : undefined"
            :aria-pressed="selectable ? selectedKey === n.key : undefined"
            class="relative w-full text-left rounded-lg border bg-white dark:bg-gray-800 px-3 py-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40"
            :class="[
              borderOf(n.step),
              n.step.approval ? 'border-dashed' : 'border-solid',
              selectedKey === n.key ? 'ring-2 ring-action-primary-500/40 dark:ring-action-primary-400/40' : '',
              states && states[n.key] === 'not_started' ? 'opacity-70' : '',
            ]"
            :style="{ minHeight: `${CARD_H}px` }"
            data-testid="workflow-step"
            @click="onSelect(n.step)"
          >
            <span
              v-if="pillOf(n.step)"
              class="absolute bottom-full left-1/2 w-1/2 mb-1 flex justify-center pointer-events-none"
              data-testid="workflow-step-pill"
            >
              <span class="inline-flex rounded-full bg-white dark:bg-gray-800" data-testid="workflow-step-pill-backing">
                <BaseBadge :variant="pillOf(n.step).tone" size="sm">{{ pillOf(n.step).text }}</BaseBadge>
              </span>
            </span>
            <span class="flex flex-wrap items-center gap-1.5">
              <span class="text-sm font-[550] text-gray-900 dark:text-gray-100">{{ n.step.name || 'Unnamed step' }}</span>
              <BaseBadge :variant="kindOf(n.step).variant" size="sm" data-testid="workflow-step-kind">{{ kindOf(n.step).text }}</BaseBadge>
            </span>
            <span class="block text-[12.5px] text-gray-600 dark:text-gray-300 truncate">{{ n.step.agent || 'No agent yet' }}</span>
            <span
              v-if="stateOf(n.step)"
              class="block text-[12.5px]"
              :class="stateOf(n.step).ink"
              data-testid="workflow-step-state"
            >{{ stateOf(n.step).text }}</span>
          </component>
          <p
            v-if="n.step.irreversible"
            class="mt-2 text-center text-[12.5px] text-status-danger-700 dark:text-status-danger-400"
            data-testid="workflow-step-irreversible"
          >Cannot be undone. Runs once.</p>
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
          class="w-full text-left rounded-lg border bg-white dark:bg-gray-800 px-3 py-2"
          :class="[borderOf(step), step.approval ? 'border-dashed' : 'border-solid']"
          @click="onSelect(step)"
        >
          <span class="flex flex-wrap items-center gap-1.5">
            <span class="text-sm font-[550] text-gray-900 dark:text-gray-100">{{ step.name || 'Unnamed step' }}</span>
            <BaseBadge :variant="kindOf(step).variant" size="sm">{{ kindOf(step).text }}</BaseBadge>
            <BaseBadge v-if="pillOf(step)" :variant="pillOf(step).tone" size="sm">{{ pillOf(step).text }}</BaseBadge>
          </span>
          <span class="block text-[12.5px] text-gray-600 dark:text-gray-300">{{ step.agent || 'No agent yet' }}</span>
          <span v-if="stateOf(step)" class="block text-[12.5px]" :class="stateOf(step).ink">{{ stateOf(step).text }}</span>
          <span class="block text-[12.5px] text-gray-600 dark:text-gray-300" data-testid="workflow-step-runs-after">{{ runsAfter(step) }}</span>
          <span v-if="step.irreversible" class="block text-[12.5px] text-status-danger-700 dark:text-status-danger-400">Cannot be undone.</span>
        </component>
      </li>
    </ol>

    <!-- Key to the chips, as in the approved design. -->
    <div class="mt-3 flex flex-wrap items-center gap-4 text-[12.5px] text-gray-600 dark:text-gray-300">
      <span><BaseBadge variant="neutral" size="sm">Script</BaseBadge> a fixed script: same result every time</span>
      <span><BaseBadge variant="purple" size="sm">AI</BaseBadge> an agent thinking with AI: results can vary</span>
      <span><BaseBadge variant="urgent" size="sm">Person</BaseBadge> waits for a person</span>
    </div>
  </div>
</template>
