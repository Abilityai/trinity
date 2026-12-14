<!--
  The goal's milestones on the Overview (trinity-enterprise#1233).

  Directly under the goal, one row per milestone in the goal's order: its
  state (not started · in progress · reached), the number against its target
  (the milestone's worst target when it has several), how fresh that reading
  is, its tasks done, and what on it waits on the viewer. A reading older than
  twice its cadence is greyed and says it is stale — never drawn as current.
  The latest health update sits above the list, greyed when it is overdue.
  A row opens the Tasks tab filtered to that milestone (`open-milestone`).

  No track across the top: milestones run side by side, so there is no
  implied sequence beyond the order the creator chose. The list is bounded
  (it scrolls inside itself past a dozen rows).

  Only a person who can change the goal (`can.edit`) adds, edits or marks a
  milestone reached; the server enforces it. This component only asks: the
  dialog lives on the page (`edit-milestone`, with null for a new one).
  Marking reached is always a person's act — targets met only suggest it.
-->
<template>
  <section class="space-y-3" aria-labelledby="project-milestones-title" data-testid="project-milestones">
    <div
      v-if="health"
      class="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm"
      :data-overdue="healthDue ? 'true' : null"
      data-testid="project-milestones-health"
    >
      <BaseBadge :variant="healthDue ? 'neutral' : (HEALTH_BADGE[health.state] || 'neutral')" dot size="sm">{{ healthLabel(health.state) }}</BaseBadge>
      <span v-if="health.note" class="min-w-0 break-words" :class="healthDue ? 'text-gray-500 dark:text-gray-400' : 'text-gray-800 dark:text-gray-200'">{{ health.note }}</span>
      <span class="text-xs text-gray-500 dark:text-gray-400">
        {{ authorLabel(health.by, myEmail) }} · <span :title="absolute(health.at)">{{ relative(health.at) }}</span>
        <template v-if="healthDue"> · Update overdue</template>
      </span>
    </div>

    <div class="flex items-center gap-2">
      <h2 id="project-milestones-title" class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400">Milestones</h2>
      <span class="text-xs tabular-nums text-gray-500 dark:text-gray-400" data-testid="project-milestones-count">{{ reachedCount }} of {{ milestones.length }} reached</span>
      <span class="flex-1"></span>
      <BaseButton v-if="canEdit" size="sm" variant="ghost" data-testid="project-milestone-add" @click="$emit('edit-milestone', null)">Add milestone</BaseButton>
    </div>

    <ol
      class="[container-type:inline-size] [container-name:milestone-list] max-h-[34rem] overflow-y-auto divide-y divide-gray-100 rounded-lg border border-gray-200 bg-white dark:divide-gray-750 dark:border-gray-750 dark:bg-gray-800"
      data-testid="project-milestone-list"
    >
      <!--
        A row adapts to the LIST's width (#5070), in two steps:
          - from 40rem the reading sits beside the name as two right-aligned
            lines; below it, it is one line under the name;
          - from 58rem the attention badge and "Mark reached" sit on the row's
            line; below it, each takes a line of its own under the name.
        So nothing of variable width shares the name's line in a narrow list:
        the name keeps all the width that the badge column, the tasks count
        and Edit leave.
      -->
      <li
        v-for="row in rows"
        :key="row.m.id"
        class="flex flex-wrap items-center gap-x-2 pr-2"
        :class="canEdit && row.m.suggest_reached ? 'pb-2.5 [@container_milestone-list_(min-width:58rem)]:pb-0' : ''"
        :data-testid="`project-milestone-${row.m.id}`">
        <button
          type="button"
          class="flex min-w-0 grow flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2.5 text-left hover:bg-gray-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:hover:bg-gray-750"
          :class="canEdit && row.m.suggest_reached ? 'basis-full [@container_milestone-list_(min-width:58rem)]:basis-0' : 'basis-0'"
          :aria-label="`${row.m.name} — ${row.state.label}. Open its tasks`"
          :data-testid="`project-milestone-open-${row.m.id}`"
          @click="$emit('open-milestone', row.m.id)"
        >
          <!-- One width for every state, so every name starts on one line. -->
          <span class="flex w-24 flex-none">
            <BaseBadge :variant="row.state.badge" dot size="sm" :data-testid="`project-milestone-state-${row.m.id}`">{{ row.state.label }}</BaseBadge>
          </span>
          <!--
            The name and the reading share one column, so the reading only
            ever takes width the name can spare; a row without a reading has
            no second column and no gap. Every row reserves the same
            height, with or without a reading: three lines stacked, two side
            by side.
          -->
          <span
            class="grid min-h-[3.25rem] min-w-0 flex-1 grid-cols-[minmax(0,1fr)] content-center [@container_milestone-list_(min-width:40rem)]:min-h-[2.25rem] [@container_milestone-list_(min-width:40rem)]:items-center"
            :class="row.line ? '[@container_milestone-list_(min-width:40rem)]:grid-cols-[minmax(0,1fr)_auto] [@container_milestone-list_(min-width:40rem)]:gap-x-3' : ''"
          >
            <span>
              <span class="block truncate text-sm font-[550] text-gray-900 dark:text-gray-100" :title="row.m.name">{{ row.m.name }}</span>
              <span v-if="row.m.reached_means" class="block truncate text-xs text-gray-500 dark:text-gray-400" :title="row.m.reached_means">{{ row.m.reached_means }}</span>
            </span>
            <!--
              The reading. What carries meaning is never cut: the freshness
              word ("Stale"), the number and the count of other targets
              ("+1 more"). A word wider than the whole column (a long number, or
              "No reading yet" in a very narrow list) breaks inside itself
              rather than being cut. Stacked, it is one line under the name: the unit
              takes only the width the rest leaves, and the metric with the
              count moves to a next line when it does not fit whole (its dot
              then hangs outside the line and is clipped). The number wraps at
              its spaces only in a column narrower than itself. Beside the name,
              two right-aligned lines (the number and its unit; the word, the
              metric and the count), as wide as they need up to 12rem but never
              narrower than the number. Every part keeps its full text on hover.
            -->
            <span
              v-if="row.line"
              class="flex min-w-0 flex-wrap items-baseline overflow-hidden text-xs [@container_milestone-list_(min-width:40rem)]:grid [@container_milestone-list_(min-width:40rem)]:grid-cols-[fit-content(12rem)] [@container_milestone-list_(min-width:40rem)]:overflow-visible"
              :data-reading="row.line.reading"
              :data-testid="`project-milestone-number-${row.m.id}`"
            >
              <span class="contents [@container_milestone-list_(min-width:40rem)]:flex [@container_milestone-list_(min-width:40rem)]:justify-end [@container_milestone-list_(min-width:40rem)]:text-sm">
                <span
                  class="tabular-nums [overflow-wrap:anywhere] [@container_milestone-list_(min-width:40rem)]:whitespace-nowrap"
                  :class="[row.line.greyed ? 'text-gray-500 dark:text-gray-400' : 'text-gray-900 dark:text-gray-100', row.line.unit ? '' : 'mr-3 [@container_milestone-list_(min-width:40rem)]:mr-0']"
                  :title="valueTitle(row.line)"
                >{{ row.line.value }} <span class="text-gray-500 dark:text-gray-400">{{ row.line.relation }} {{ row.line.target }}</span></span><span
                  v-if="row.line.unit"
                  class="mr-3 min-w-0 max-w-max grow basis-0 overflow-hidden text-ellipsis whitespace-pre text-gray-500 dark:text-gray-400 [@container_milestone-list_(min-width:40rem)]:mr-0 [@container_milestone-list_(min-width:40rem)]:w-0"
                  :title="valueTitle(row.line)"
                >{{ ` ${row.line.unit}` }}</span>
              </span>
              <span class="contents [@container_milestone-list_(min-width:40rem)]:flex [@container_milestone-list_(min-width:40rem)]:min-w-0 [@container_milestone-list_(min-width:40rem)]:justify-end">
                <span
                  v-if="row.line.short"
                  class="-order-1 text-gray-500 [overflow-wrap:anywhere] dark:text-gray-400 [@container_milestone-list_(min-width:40rem)]:order-none [@container_milestone-list_(min-width:40rem)]:flex-none [@container_milestone-list_(min-width:40rem)]:whitespace-nowrap"
                  :title="readingTitle(row.line)"
                ><span :data-testid="`project-milestone-reading-${row.m.id}`">{{ row.line.short }}</span><span class="px-1" aria-hidden="true">·</span></span>
                <span class="-ml-3 flex min-w-0 text-gray-500 dark:text-gray-400 [@container_milestone-list_(min-width:40rem)]:ml-0">
                  <span class="w-3 flex-none text-center [@container_milestone-list_(min-width:40rem)]:hidden" aria-hidden="true">·</span>
                  <span class="min-w-0 truncate" :title="readingTitle(row.line)">{{ row.line.metric }}</span>
                  <span
                    v-if="row.line.more"
                    class="flex-none whitespace-nowrap"
                    :title="readingTitle(row.line)"
                  ><span class="px-1" aria-hidden="true">·</span>+{{ row.line.more }} more</span>
                </span>
              </span>
            </span>
          </span>
          <span class="hidden w-28 flex-none text-right text-xs tabular-nums text-gray-600 dark:text-gray-300 [@container_milestone-list_(min-width:27rem)]:block" :data-testid="`project-milestone-tasks-${row.m.id}`">{{ row.tasks || 'No tasks yet' }}</span>
          <!--
            Below 58rem: a line of its own, under the name. The indent is a
            track that gives way before the badge does, so in a list too narrow
            for both the badge starts further left instead of running past it.
          -->
          <span v-if="row.needsYou" class="grid basis-full grid-cols-[minmax(0,6.75rem)_auto] justify-start [@container_milestone-list_(min-width:58rem)]:block [@container_milestone-list_(min-width:58rem)]:flex-none">
            <BaseBadge size="sm" variant="warning" class="col-start-2" :data-testid="`project-milestone-needs-you-${row.m.id}`">{{ row.needsYou }}</BaseBadge>
          </span>
        </button>
        <!--
          Below 58rem the row button takes the first line, and Mark reached
          and Edit share the next one in their source order, so Tab moves the
          way the eye does. Mark reached starts under the name when there is
          room; its indent gives way first.
        -->
        <span v-if="canEdit && row.m.suggest_reached" class="grid flex-1 grid-cols-[minmax(0,7.5rem)_auto] justify-start [@container_milestone-list_(min-width:58rem)]:block [@container_milestone-list_(min-width:58rem)]:flex-none">
          <BaseButton
            class="col-start-2"
            size="sm"
            variant="secondary"
            :loading="reaching === row.m.id"
            loading-label="Marking…"
            :data-testid="`project-milestone-reach-${row.m.id}`"
            @click="markReached(row.m)"
          >Mark reached</BaseButton>
        </span>
        <BaseButton
          v-if="canEdit"
          size="sm"
          variant="ghost"
          :aria-label="`Edit ${row.m.name}`"
          :data-testid="`project-milestone-edit-${row.m.id}`"
          @click="$emit('edit-milestone', row.m)"
        >Edit</BaseButton>
      </li>
    </ol>
    <InlineError v-if="error" :message="error" @dismiss="error = ''" />
  </section>
</template>

<script setup>
import { computed, ref } from 'vue'
import BaseBadge from '@/components/base/BaseBadge.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import InlineError from '@/components/InlineError.vue'
import { useProjectsStore } from '@/stores/projects'
import { formatRelativeTime, formatLocalDateTime } from '@/utils/timestamps'
import {
  HEALTH_BADGE, healthLabel, authorLabel, projectErrorMessage,
  milestoneState, milestoneNumberLine, milestoneTasksLine, milestoneNeedsYou,
} from './projectsUtils'

const props = defineProps({
  project: { type: Object, required: true },
  myEmail: { type: String, default: '' },
})
defineEmits(['open-milestone', 'edit-milestone'])

const store = useProjectsStore()
const milestones = computed(() => props.project.milestones || [])
const canEdit = computed(() => props.project.can?.edit === true && !props.project.archived_at)
const rows = computed(() => milestones.value.map((m) => ({
  m,
  state: milestoneState(m),
  line: milestoneNumberLine(m),
  tasks: milestoneTasksLine(m),
  needsYou: milestoneNeedsYou(m, props.project),
})))
const reachedCount = computed(() => milestones.value.filter((m) => m.state === 'reached').length)
const rollup = computed(() => props.project.rollup || {})
const health = computed(() => rollup.value.health || null)
const healthDue = computed(() => rollup.value.health_due === true)
const relative = (t) => (t ? formatRelativeTime(t) : '')
const absolute = (t) => (t ? formatLocalDateTime(t) : '')
// The reading in full, for a person who hovers a part the row has cut short
// (#5070): the value against its target with when it was measured, and the
// note's whole sentence with the metric.
const valueTitle = (line) => [
  `${line.value} ${line.relation} ${line.target}${line.unit ? ` ${line.unit}` : ''}`,
  line.at ? `Measured ${absolute(line.at)}` : '',
].filter(Boolean).join(' · ')
const readingTitle = (line) => [line.note, line.metric, line.more ? `+${line.more} more` : ''].filter(Boolean).join(' · ')

const reaching = ref('')
const error = ref('')
async function markReached(m) {
  error.value = ''
  reaching.value = m.id
  try {
    await store.updateMilestone(props.project.id, m.id, { reached: true })
  } catch (err) {
    error.value = projectErrorMessage(err)
  } finally {
    reaching.value = ''
  }
}
</script>
