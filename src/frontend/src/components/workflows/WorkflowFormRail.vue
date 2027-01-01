<script setup>
/**
 * The form's right rail (trinity-enterprise#1655, mockups v2): "How a run
 * starts" (WorkflowFormSchedule, when the page passes a schedule state), "Who must
 * agree" — each agent the workflow uses, "your agent" ticked, someone else's
 * with who is asked, or that nobody can be — and Limits with the server's
 * defaults and ceilings. The page passes the agreements (the catalog's at once,
 * the check read's once a change settles) and owns the limits object.
 */
import { computed } from 'vue'
import { CheckIcon, ClockIcon, ExclamationTriangleIcon } from '@heroicons/vue/20/solid'
import BaseCard from '@/components/base/BaseCard.vue'
import WorkflowPerson from './WorkflowPerson.vue'
import WorkflowFormSchedule from './WorkflowFormSchedule.vue'
import { FIELD_CLASS, FIELD_VALID_CLASS, FIELD_INVALID_CLASS } from '@/components/base/fieldClasses'

const props = defineProps({
  agreements: { type: Array, default: () => [] }, // [{ agent, agreement, decider, message, positions }]
  limits: { type: Object, required: true }, // { open_runs, waiting_approvals, starts: { count, per } }
  numbers: { type: Object, default: null }, // { defaults, ceilings }
  limitsRefusal: { type: String, default: '' },
  checking: { type: Boolean, default: false },
  schedule: { type: Object, default: null }, // workflowSchedule.scheduleState, edited in place
  now: { type: Date, default: () => new Date() },
  scheduleText: { type: String, default: '' }, // the server's sentence for a custom schedule
  scheduleConflict: { type: String, default: '' },
  starterLabels: { type: Array, default: () => [] }, // the named starters' labels, for the "By hand" sentence
})

const lim = computed(() => props.limits)
const ceil = computed(() => props.numbers?.ceilings || {})
const PER = { hour: 'an hour', day: 'a day' }
const rows = computed(() => [
  { key: 'open', label: 'Open runs at most', max: ceil.value.open_runs, get: () => lim.value.open_runs, set: (v) => (lim.value.open_runs = v) },
  { key: 'waiting', label: 'Waiting on a person at most', max: ceil.value.waiting_approvals, get: () => lim.value.waiting_approvals, set: (v) => (lim.value.waiting_approvals = v) },
  {
    key: 'starts',
    label: `Starts ${PER[lim.value.starts?.per] || 'an hour'} at most`,
    max: ceil.value.starts?.[lim.value.starts?.per || 'hour'],
    get: () => lim.value.starts?.count,
    set: (v) => (lim.value.starts = { ...(lim.value.starts || { per: 'hour' }), count: v }),
  },
])
const num = (e) => (e.target.value === '' ? null : Number(e.target.value))

const asked = computed(() => props.agreements.filter((a) => a.agreement === 'asked'))
const footer = computed(() => {
  if (!props.agreements.length) return 'A step on someone else\'s agent waits for its owner to agree.'
  if (asked.value.length) {
    const who = [...new Set(asked.value.map((a) => a.decider).filter(Boolean))].join(' and ') || 'its owner'
    const pos = asked.value.flatMap((a) => a.positions || [])
    const steps = pos.length ? ` to step${pos.length > 1 ? 's' : ''} ${pos.join(', ')}` : ''
    return `Runs can start once ${who} agree${asked.value.length > 1 || who.includes(' and ') ? '' : 's'}${steps}.`
  }
  if (props.agreements.some((a) => a.agreement === 'nobody')) return 'A step nobody can agree to cannot run.'
  return 'Every step is on your agents: they are accepted when you save.'
})
</script>

<template>
  <div class="space-y-4">
    <WorkflowFormSchedule v-if="schedule" :state="schedule" :now="now" :custom-text="scheduleText" :conflict="scheduleConflict" :starters="starterLabels" />
    <BaseCard data-testid="wf-form-agree">
      <h2 class="mb-3 text-base font-[650] text-gray-900 dark:text-gray-100">Who must agree</h2>
      <ul class="space-y-3" :aria-busy="checking ? 'true' : undefined">
        <li v-for="a in agreements" :key="a.agent" class="flex min-w-0 items-center gap-3 text-sm" :title="a.message || undefined" data-testid="wf-form-agree-row" :data-agreement="a.agreement">
          <WorkflowPerson :name="a.agent" class="w-24 flex-none text-gray-900 dark:text-gray-100" />
          <span class="min-w-0 flex-1 truncate text-gray-600 dark:text-gray-400">
            <template v-if="a.agreement === 'yours'">your agent</template>
            <template v-else-if="a.agreement === 'asked'">{{ a.decider || 'its owner' }} is asked</template>
            <template v-else>nobody can agree</template>
          </span>
          <CheckIcon v-if="a.agreement === 'yours'" class="h-4 w-4 flex-none text-status-success-600 dark:text-status-success-400" aria-hidden="true" />
          <ClockIcon v-else-if="a.agreement === 'asked'" class="h-4 w-4 flex-none text-status-warning-600 dark:text-status-warning-400" aria-hidden="true" />
          <ExclamationTriangleIcon v-else class="h-4 w-4 flex-none text-status-danger-600 dark:text-status-danger-400" aria-hidden="true" />
        </li>
      </ul>
      <p class="mt-3 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-agree-footer">{{ footer }}</p>
    </BaseCard>

    <BaseCard data-testid="wf-form-limits">
      <h2 class="mb-3 text-base font-[650] text-gray-900 dark:text-gray-100">Limits</h2>
      <div class="space-y-3">
        <label v-for="r in rows" :key="r.key" class="flex items-center justify-between gap-3 text-sm text-gray-800 dark:text-gray-200" :title="r.max ? `At most ${r.max}` : undefined">
          {{ r.label }}
          <input
            type="number"
            min="1"
            :max="r.max"
            step="1"
            :value="r.get()"
            :class="[FIELD_CLASS, limitsRefusal ? FIELD_INVALID_CLASS : FIELD_VALID_CLASS, '!w-16 text-right tabular-nums']"
            :data-testid="`wf-form-limit-${r.key}`"
            @input="r.set(num($event))"
          />
        </label>
      </div>
      <p v-if="limitsRefusal" role="alert" class="mt-3 text-[12.5px] text-status-danger-700 dark:text-status-danger-400" data-testid="wf-form-limits-refusal">{{ limitsRefusal }}</p>
      <slot />
    </BaseCard>
  </div>
</template>
