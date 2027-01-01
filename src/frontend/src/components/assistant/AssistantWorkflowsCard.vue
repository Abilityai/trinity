<script setup>
/**
 * ent#1756: the workflows card. Drawn only from the card's arguments and the
 * saved form, in the page's own words: no ids, keys, slugs or schedule text
 * outside the lines a person opens. One press runs every change in order.
 */
import { computed, onMounted, reactive } from 'vue'
import BaseButton from '@/components/base/BaseButton.vue'
import WorkflowFlowDiagram from '@/components/workflows/WorkflowFlowDiagram.vue'
import { askedLines, changeRows, checkRefusal, firstRunWords, isGone, mergeUpdate, missingSteps, versionOf } from '@/utils/assistantWorkflows'
import { roleWords } from '@/views/enterprise/workflows/workflowForm'

const props = defineProps({
  entry: { type: Object, required: true },
  // An unpressed card of the live conversation reads the saved forms; a replayed one is drawn from its arguments only (R5).
  live: { type: Boolean, default: false },
  readForm: { type: Function, default: null },
  readCatalog: { type: Function, default: null },
  // POST /workflows/check, as the workflow form checks: run once when drawn, for a create and a merged update.
  check: { type: Function, default: null },
  busy: { type: Boolean, default: false },
  now: { type: Date, default: null },
  tz: { type: String, default: undefined },
})
const emit = defineEmits(['press', 'decline', 'named'])

// Per change: read 'reading' | 'ok' | 'failed' | 'gone'; check 'checking' | {data} | 'failed'.
const forms = reactive({})
const reads = reactive({})
const checks = reactive({})
const state = reactive({ catalog: null })
const opened = reactive({})
const changes = () => props.entry.card.changes

async function checkOne(i, body, workflowId) {
  if (!props.check) return
  checks[i] = 'checking'
  try {
    checks[i] = { data: await props.check(body, workflowId) }
  } catch {
    checks[i] = 'failed'
  }
}

async function readOne(i) {
  const c = changes()[i]
  if (c.kind === 'create') return checkOne(i, c.definition)
  if (!props.readForm) return
  reads[i] = 'reading'
  try {
    forms[i] = await props.readForm(c.workflow)
    reads[i] = 'ok'
    // Must 4: the heading takes the name the instance answered, never the model's.
    emit('named', changes().map((x, k) => forms[k]?.workflow?.name || ''))
  } catch (e) {
    reads[i] = isGone(e) ? 'gone' : 'failed'
    return
  }
  if (c.kind === 'update' && versionOf(forms[i]) === c.read_version && !missingSteps(forms[i].definition, c.set).length) {
    await checkOne(i, mergeUpdate(forms[i].definition, c.set), c.workflow)
  }
}

async function readAll(only = null) {
  const all = changes().map((c, i) => i).filter((i) => !only || only(i)).map((i) => readOne(i))
  if (!only && props.readCatalog && changes().some((c) => c.kind === 'create')) {
    all.push(props.readCatalog().then((cat) => { state.catalog = cat }).catch(() => {}))
  }
  await Promise.all(all)
}
const readAgain = () => readAll((i) => reads[i] === 'failed' || checks[i] === 'failed')

// Must 3: a change this press already saved (or was saving) when the page reloaded.
// Its version moved because of that save, so it is never read as "changed since the
// assistant read it": the press finishes on its own, and its record says what was saved.
const recorded = (i) => ['saved', 'saving'].includes(props.entry.record?.[i])
const resumed = () => changes().some((c, i) => recorded(i))

onMounted(() => {
  if (!props.live || props.entry.state !== 'open') return
  if (resumed()) {
    emit('press')
    return
  }
  readAll()
})

const when = () => props.now || new Date()
const reading = (i) => reads[i] === 'reading' || checks[i] === 'checking'
const blocks = computed(() => changes().map((c, i) => {
  const form = forms[i]
  const rows = changeRows(c, {
    saved: form?.definition || null,
    savedName: form?.workflow?.name || '',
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
  const ck = checks[i]?.data
  const checked = checks[i] && checks[i] !== 'checking' && checks[i] !== 'failed'
  return {
    i, rows, diagram,
    reading: reading(i),
    readFailed: reads[i] === 'failed',
    gone: reads[i] === 'gone',
    moved: c.kind === 'update' && !recorded(i) && reads[i] === 'ok' && versionOf(form) !== c.read_version,
    missing: rows.some((r) => r.refused),
    checkFailed: checks[i] === 'failed',
    refused: checked ? checkRefusal(ck) : '',
    asked: checked ? askedLines(ck) : [],
  }
}))
const blocked = computed(() => !resumed() && (blocks.value.some((b) => b.reading || b.readFailed || b.gone || b.moved || b.missing || b.checkFailed || b.refused)
  || (props.live && changes().some((c, i) => c.kind !== 'create' && props.readForm && !reads[i]))))
const MOVED_LINE = 'This workflow was changed since the assistant read it. Ask the assistant to read it again.'
const GONE_LINE = 'This workflow no longer exists, or you can no longer see it.'
const READ_FAILED_LINE = 'The saved workflow could not be read just now.'
const CHECK_FAILED_LINE = 'This change could not be checked just now.'
defineExpose({ firstRunWords })
</script>

<template>
  <div class="space-y-3" data-testid="assistant-workflows">
    <section v-for="b in blocks" :key="b.i" class="rounded-md bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 px-3 py-2 space-y-1" data-testid="assistant-workflows-change">
      <p v-if="b.reading" class="text-[12.5px] text-gray-600 dark:text-gray-300" data-testid="assistant-workflows-reading">Reading the saved workflow…</p>
      <template v-for="(r, k) in (b.reading && entry.card.changes[b.i].kind !== 'create' ? [] : b.rows)" :key="k">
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
      <p v-if="b.gone" class="text-[12.5px] font-medium text-status-urgent-700 dark:text-status-urgent-400" data-testid="assistant-workflows-gone">{{ GONE_LINE }}</p>
      <p v-if="b.refused" class="text-[12.5px] font-medium text-status-urgent-700 dark:text-status-urgent-400" data-testid="assistant-workflows-refused">Cannot be saved yet: {{ b.refused }}.</p>
      <p v-for="(a, k) in b.asked" :key="`a${k}`" class="text-[12.5px] text-gray-600 dark:text-gray-300" data-testid="assistant-workflows-asked">{{ a }} Nothing runs on that agent before they agree.</p>
      <div v-if="b.readFailed || b.checkFailed" class="flex flex-wrap items-center gap-2 text-[12.5px]" data-testid="assistant-workflows-read-failed">
        <span class="text-gray-600 dark:text-gray-300">{{ b.readFailed ? READ_FAILED_LINE : CHECK_FAILED_LINE }}</span>
        <BaseButton size="sm" variant="secondary" data-testid="assistant-workflows-read-again" @click="readAgain">Read again</BaseButton>
      </div>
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
