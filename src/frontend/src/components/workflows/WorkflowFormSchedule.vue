<script setup>
/**
 * "How a run starts" in the workflow form (trinity-enterprise#1655): By hand
 * (the default) or On a schedule — how often, the time of day in UTC (with the
 * same time in the person's own zone today), and "Schedule is on". One plain
 * sentence says what was chosen and when the next run is. A saved schedule the
 * choices cannot express is "Custom schedule" with the server's own sentence,
 * kept as saved until another choice is picked. No cron is drawn.
 *
 * The page owns the state object (workflowSchedule.scheduleState) and passes
 * it in; it is edited in place, like the form's steps.
 */
import { computed, useId } from 'vue'
import BaseCard from '@/components/base/BaseCard.vue'
import BaseInput from '@/components/base/BaseInput.vue'
import BaseSelect from '@/components/base/BaseSelect.vue'
import BaseToggle from '@/components/base/BaseToggle.vue'
import { LABEL_CLASS } from '@/components/base/fieldClasses'
import {
  DAYS,
  MONTH_DAYS,
  OFTEN,
  SCHEDULED_AS,
  localTimeLine,
  scheduleSentence,
  timeOf,
} from '@/views/enterprise/workflows/workflowSchedule'

const props = defineProps({
  state: { type: Object, required: true }, // { mode, choice, custom, enabled }
  now: { type: Date, required: true },
  customText: { type: String, default: '' }, // the server's sentence for a custom schedule
  conflict: { type: String, default: '' }, // the steps that take a value from the start
  starters: { type: Array, default: () => [] }, // the labels of the agents named as ones that may start it
})

const timeId = `wf-form-schedule-time-${useId()}`
const group = `wf-form-starts-${useId()}`
const s = computed(() => props.state)
const c = computed(() => props.state.choice)
const scheduled = computed(() => s.value.mode === 'schedule')
const often = computed({
  get: () => c.value.often,
  set: (v) => (c.value.often = v),
})
const time = computed({
  get: () => timeOf(c.value),
  set: (v) => {
    const m = /^(\d{1,2}):(\d{2})/.exec(String(v || ''))
    if (!m) return
    c.value.hour = Number(m[1])
    c.value.minute = Number(m[2])
  },
})
const minute = computed({
  get: () => String(c.value.minute),
  set: (v) => (c.value.minute = Number(v)),
})
const weekday = computed({
  get: () => String(c.value.weekday),
  set: (v) => (c.value.weekday = Number(v)),
})
const monthDay = computed({
  get: () => String(c.value.monthDay),
  set: (v) => (c.value.monthDay = Number(v)),
})
const MINUTES = Array.from({ length: 12 }, (_, i) => i * 5)
const minutes = computed(() => (MINUTES.includes(c.value.minute) ? MINUTES : [...MINUTES, c.value.minute].sort((a, b) => a - b)))
const sentence = computed(() => scheduleSentence(s.value, { now: props.now, customText: props.customText, agents: props.starters }))
const local = computed(() => localTimeLine(c.value, props.now))
const showsTime = computed(() => ['day', 'weekday', 'week', 'month'].includes(c.value.often))
</script>

<template>
  <BaseCard data-testid="wf-form-schedule">
    <fieldset>
      <legend class="mb-3 text-base font-[650] text-gray-900 dark:text-gray-100">How a run starts</legend>
      <div class="space-y-1">
        <label class="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200">
          <input v-model="s.mode" type="radio" value="hand" :name="group" data-testid="wf-form-starts-hand" />
          By hand
        </label>
        <label class="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-200">
          <input v-model="s.mode" type="radio" value="schedule" :name="group" data-testid="wf-form-starts-schedule" />
          On a schedule
        </label>
      </div>
    </fieldset>

    <div v-if="scheduled" class="mt-4 space-y-3">
      <BaseSelect v-model="often" label="How often" data-testid="wf-form-schedule-often">
        <option v-if="s.custom" value="custom">Custom schedule</option>
        <option v-for="o in OFTEN" :key="o.id" :value="o.id">{{ o.words }}</option>
      </BaseSelect>
      <BaseSelect v-if="c.often === 'week'" v-model="weekday" label="On" data-testid="wf-form-schedule-weekday">
        <option v-for="(d, i) in DAYS" :key="d" :value="String(i)">{{ d }}</option>
      </BaseSelect>
      <BaseSelect v-if="c.often === 'month'" v-model="monthDay" label="On day" data-testid="wf-form-schedule-monthday">
        <option v-for="d in MONTH_DAYS" :key="d" :value="String(d)">{{ d }}</option>
      </BaseSelect>
      <BaseSelect v-if="c.often === 'hour'" v-model="minute" label="Minutes past the hour" data-testid="wf-form-schedule-minute">
        <option v-for="m in minutes" :key="m" :value="String(m)">{{ m }}</option>
      </BaseSelect>
      <div v-if="showsTime">
        <label :for="timeId" :class="[LABEL_CLASS, 'mb-1']" data-testid="wf-form-schedule-time-label">Time of day (UTC)</label>
        <BaseInput :id="timeId" v-model="time" type="time" class="!w-32 tabular-nums" data-testid="wf-form-schedule-time" />
        <p v-if="local" class="mt-1 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-schedule-local">{{ local }}</p>
      </div>
      <BaseToggle v-model="s.enabled" label="Schedule is on" data-testid="wf-form-schedule-on" />
    </div>

    <p class="mt-3 text-[12.5px] text-gray-700 dark:text-gray-300" data-testid="wf-form-schedule-sentence">{{ sentence }}</p>
    <p v-if="scheduled" class="mt-1 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="wf-form-schedule-who">{{ SCHEDULED_AS }}</p>
    <p v-if="scheduled && conflict" role="alert" class="mt-2 text-[12.5px] text-status-warning-700 dark:text-status-warning-400" data-testid="wf-form-schedule-conflict">{{ conflict }}</p>
  </BaseCard>
</template>
