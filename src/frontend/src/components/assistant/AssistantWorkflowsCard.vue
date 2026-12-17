<script setup>
/**
 * ent#1756: the workflows card. Drawn only from the card's arguments and the
 * saved form, in the page's own words: no ids, keys, slugs or schedule text
 * outside the lines a person opens. One press runs every change in order.
 */
import { computed, onMounted, reactive } from 'vue'
import BaseButton from '@/components/base/BaseButton.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import { changeRows, firstRunWords } from '@/utils/assistantWorkflows'
import { roleWords } from '@/views/enterprise/workflows/workflowForm'

const props = defineProps({
  entry: { type: Object, required: true },
  // An unpressed card of the live conversation reads the saved forms; a replayed one is drawn from its arguments only (R5).
  live: { type: Boolean, default: false },
  readForm: { type: Function, default: null },
  readCatalog: { type: Function, default: null },
  busy: { type: Boolean, default: false },
  now: { type: Date, default: null },
  tz: { type: String, default: undefined },
})
const emit = defineEmits(['press', 'decline'])

const forms = reactive({})
const state = reactive({ catalog: null, moved: [], gone: [] })
const opened = reactive({})

onMounted(async () => {
  if (!props.live || props.entry.state !== 'open') return
  const reads = props.entry.card.changes.map(async (c, i) => {
    if (c.kind !== 'update' || !props.readForm) return
    try {
      const f = await props.readForm(c.workflow)
      forms[i] = f
      if (Number(f?.version_no) !== c.read_version) state.moved.push(i)
    } catch {
      state.gone.push(i)
    }
  })
  if (props.readCatalog && props.entry.card.changes.some((c) => c.kind === 'create')) {
    reads.push(props.readCatalog().then((cat) => { state.catalog = cat }).catch(() => {}))
  }
  await Promise.all(reads)
})

const when = () => props.now || new Date()
const blocks = computed(() => props.entry.card.changes.map((c, i) => {
  const form = forms[i]
  const rows = changeRows(c, {
    saved: form?.definition || null,
    catalog: state.catalog,
    now: when(),
    tz: props.tz,
    customText: form?.schedule_text || '',
  })
  const diagram = c.kind === 'create'
    ? (c.definition.stations || []).map((s) => ({
        key: s.key, name: s.name, after: s.after || [], agent: s.agent,
        ...(s.kind === 'approval' ? { approval: { text: roleWords(s.approver?.role, s.approver?.agent) } } : {}),
      }))
    : null
  return { i, rows, diagram, moved: state.moved.includes(i), gone: state.gone.includes(i) }
}))
const blocked = computed(() => state.moved.length > 0 || state.gone.length > 0)
const MOVED_LINE = 'This workflow was changed since the assistant read it. Ask the assistant to read it again.'
const GONE_LINE = 'This workflow no longer exists, or you can no longer see it.'
defineExpose({ firstRunWords })
</script>

<template>
  <div class="space-y-3" data-testid="assistant-workflows">
    <section v-for="b in blocks" :key="b.i" class="rounded-md bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 px-3 py-2 space-y-1" data-testid="assistant-workflows-change">
      <template v-for="(r, k) in b.rows" :key="k">
        <p v-if="k === 0" class="font-medium text-gray-900 dark:text-gray-100">{{ r.text }}</p>
        <div v-else class="text-[12.5px]">
          <button
            v-if="r.open"
            type="button"
            class="text-left underline text-action-primary-600 dark:text-action-primary-400"
            :aria-expanded="opened[`${b.i}-${k}`] ? 'true' : 'false'"
            data-testid="assistant-workflows-open"
            @click="opened[`${b.i}-${k}`] = !opened[`${b.i}-${k}`]"
          >{{ r.text }}</button>
          <p v-else :class="r.strong ? 'font-medium text-status-urgent-700 dark:text-status-urgent-400' : 'text-gray-600 dark:text-gray-300'" data-testid="assistant-workflows-row">{{ r.text }}</p>
          <pre v-if="r.open && opened[`${b.i}-${k}`]" class="mt-1 whitespace-pre-wrap break-words max-h-40 overflow-y-auto text-gray-900 dark:text-gray-100" data-testid="assistant-workflows-values">{{ r.open }}</pre>
        </div>
      </template>
      <WorkflowFlowDiagram v-if="b.diagram && b.diagram.length" :steps="b.diagram" label="The steps of this workflow" />
      <p v-if="b.moved" class="text-[12.5px] font-medium text-status-urgent-700 dark:text-status-urgent-400" data-testid="assistant-workflows-moved">{{ MOVED_LINE }}</p>
      <p v-if="b.gone" class="text-[12.5px] font-medium text-status-urgent-700 dark:text-status-urgent-400">{{ GONE_LINE }}</p>
    </section>
    <p v-if="entry.state === 'refused' || entry.state === 'unsure'" class="text-[12.5px] text-gray-600 dark:text-gray-300">{{ entry.reason }}</p>
    <div v-if="entry.state === 'open' || entry.state === 'running'" class="flex flex-wrap gap-2 pt-1">
      <BaseButton
        size="sm"
        :loading="entry.state === 'running'"
        loading-label="Saving…"
        :disabled="busy || blocked"
        data-testid="assistant-workflows-save"
        @click="emit('press')"
      >{{ entry.card.changes.length === 1 ? 'Save it' : `Save all ${entry.card.changes.length}` }}</BaseButton>
      <BaseButton v-if="entry.state === 'open'" size="sm" variant="secondary" :disabled="busy" @click="emit('decline')">Not now</BaseButton>
    </div>
  </div>
</template>
