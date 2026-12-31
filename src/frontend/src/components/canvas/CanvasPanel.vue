<template>
  <div data-analytics-block>
    <!-- Empty state: never a blank panel (AC 6). The next action differs by
         viewer because a client cannot make an agent write a canvas, and
         offering them a tool call would be an instruction they cannot follow. -->
    <div
      v-if="!canvases.length"
      class="rounded-xl border border-dashed border-gray-300 dark:border-gray-700 p-6 text-center"
    >
      <p class="text-sm font-medium text-gray-700 dark:text-gray-200">{{ empty.title }}</p>
      <p class="mx-auto mt-1 max-w-md text-xs text-gray-500 dark:text-gray-400">{{ empty.body }}</p>
      <button
        v-if="empty.action === 'chat'"
        class="mt-3 rounded-lg bg-action-primary-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-action-primary-700"
        @click="$emit('start-chat')"
      >Start a chat</button>
    </div>

    <template v-else>
      <!-- ent#724 — ONE fixed-height control row above the canvas (design-system
           principle 30): the dropdown, then search and headroom when they
           apply, then Manage. It renders the same row for 1 canvas and for 40,
           so the canvas body below starts at the same y on every agent. The
           chip strip it replaces grew a row per few canvases and shoved the
           canvas down by however many there were. -->
      <div class="mb-2 flex h-9 items-center gap-2" data-testid="canvas-control-row">
        <BaseSelect
          class="min-w-0 flex-1"
          :model-value="selectedId || ''"
          :disabled="!selectorEnabled"
          aria-label="Canvas"
          data-testid="canvas-select"
          @update:model-value="pick"
        >
          <option
            v-for="c in options"
            :key="c.canvas_id"
            :value="c.canvas_id"
            :title="c.title || c.canvas_id"
            :data-canvas-id="c.canvas_id"
          >{{ canvasOptionLabel(c) }}</option>
        </BaseSelect>
        <input
          v-if="showSearch"
          v-model="query"
          type="search"
          placeholder="Search…"
          aria-label="Search canvases"
          data-testid="canvas-search"
          class="h-9 w-24 shrink-0 rounded-lg border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 px-2.5 text-xs"
        />
        <span v-if="headroom.label" class="shrink-0 text-[11px] text-gray-500 dark:text-gray-400" data-testid="canvas-headroom">
          {{ headroom.label }}
        </span>
        <BaseButton
          v-if="canManage"
          variant="secondary"
          size="sm"
          class="shrink-0"
          :aria-pressed="manage"
          aria-controls="canvas-manage-region"
          data-testid="canvas-manage-toggle"
          @click="manage = !manage; selectedIds = []"
        >{{ manage ? 'Done' : 'Manage' }}</BaseButton>
      </div>

      <!-- Manage opens BELOW the row as a bounded list (principle 29): the row
           never moves, and the region eases open rather than snapping the
           canvas down. The grid-rows 0fr→1fr transition animates to the list's
           own height without measuring it. Selection is untouched, so Done
           returns to the canvas that was open. -->
      <div
        id="canvas-manage-region"
        class="grid transition-[grid-template-rows] duration-200 ease-out motion-reduce:transition-none"
        :class="manage ? 'grid-rows-[1fr]' : 'grid-rows-[0fr]'"
        :aria-hidden="!manage"
        :inert="!manage"
      >
        <div class="min-h-0 overflow-hidden">
          <!-- Manage mode: one row per canvas, each carrying its own age and
               stale mark so the choice of what to retire is informed. -->
          <ul v-if="manage" class="mb-2 max-h-48 space-y-1 overflow-y-auto" data-testid="canvas-manage-list">
            <li
              v-for="c in visible"
              :key="c.canvas_id"
              class="flex items-center gap-2 rounded-lg border border-gray-200 dark:border-gray-800 px-2 py-1.5"
              :data-canvas-row="c.canvas_id"
            >
              <input
                type="checkbox"
                :checked="selection.ids.includes(c.canvas_id)"
                :aria-label="`Select ${c.title || c.canvas_id}`"
                @change="toggleSelected(c.canvas_id)"
              />
              <span class="min-w-0 flex-1 truncate text-xs" :title="c.title || c.canvas_id">{{ c.title || c.canvas_id }}</span>
              <span class="shrink-0 text-[11px] text-gray-500 dark:text-gray-400">{{ ageOf(c) }}</span>
              <span
                v-if="c.stale"
                class="shrink-0 rounded-full bg-status-warning-100 px-1.5 text-[10px] text-status-warning-700 dark:bg-status-warning-500/16 dark:text-status-warning-300"
              >stale</span>
              <button
                class="shrink-0 rounded px-1 text-xs hover:bg-gray-100 dark:hover:bg-gray-800"
                :disabled="busy"
                :aria-pressed="!!c.pinned"
                :title="c.pinned ? 'Unpin' : 'Pin to the top'"
                :data-canvas-pin="c.canvas_id"
                @click="togglePin(c)"
              >{{ c.pinned ? '📌' : '📍' }}</button>
              <button
                class="shrink-0 rounded px-1 text-xs text-status-danger-600 hover:bg-status-danger-50 dark:hover:bg-status-danger-500/16"
                :disabled="busy"
                title="Delete this canvas"
                :data-canvas-delete="c.canvas_id"
                @click="removeOne(c)"
              >Delete</button>
            </li>
          </ul>

          <!-- The bulk bar names the count, and only one confirmation follows. -->
          <div
            v-if="manage && selection.any"
            class="mb-2 flex items-center gap-2 rounded-lg bg-gray-100 dark:bg-gray-800 px-3 py-2"
            data-testid="canvas-bulk-bar"
          >
            <span class="text-xs">{{ selection.count }} selected</span>
            <button class="text-xs underline" @click="toggleAll">
              {{ selection.all ? 'Clear' : 'Select all' }}
            </button>
            <button
              class="ml-auto rounded-lg bg-status-danger-600 px-2.5 py-1 text-xs font-medium text-white disabled:opacity-50"
              :disabled="busy"
              data-testid="canvas-bulk-delete"
              @click="removeSelected"
            >Delete selected</button>
          </div>
        </div>
      </div>

      <p v-if="actionError" class="mb-2 text-xs text-status-danger-600 dark:text-status-danger-400" data-testid="canvas-action-error">
        {{ actionError }}
      </p>
      <p v-else-if="actionNote" class="mb-2 text-xs text-gray-500 dark:text-gray-400" data-testid="canvas-action-note">
        {{ actionNote }}
      </p>

      <p v-if="query && !visible.length" class="mb-3 text-xs text-gray-500 dark:text-gray-400" data-testid="canvas-search-empty">
        No canvas matches “{{ query }}”.
      </p>

      <div
        class="rounded-xl border border-gray-200 dark:border-gray-800 bg-white dark:bg-gray-900"
        data-testid="canvas-panel"
        :data-canvas-id="selectedId"
      >
        <header class="flex flex-wrap items-center gap-2 border-b border-gray-200 dark:border-gray-800 px-4 py-3">
          <h3 class="min-w-0 flex-1 truncate text-sm font-semibold">
            {{ selected?.title || selectedId }}
          </h3>
          <!-- ent#554 — available from EVERY canvas surface (AC #7), because
               they all render this component. `print:hidden`: chrome is never
               part of the document. -->
          <button
            class="shrink-0 rounded-lg border border-gray-300 px-2 py-0.5 text-[11px] font-medium hover:bg-gray-100 dark:border-gray-700 dark:hover:bg-gray-800 print:hidden"
            data-testid="canvas-pdf"
            @click="downloadPdf"
          >PDF</button>
          <button
            v-if="canManage && shareCanvas"
            class="shrink-0 rounded-lg border border-gray-300 px-2 py-0.5 text-[11px] font-medium hover:bg-gray-100 dark:border-gray-700 dark:hover:bg-gray-800 print:hidden"
            data-testid="canvas-share-open"
            @click="openShare"
          >Share</button>
          <!-- Two facts, never a verdict (#2734): when this canvas was written
               and when the agent last finished a run, both measured against one
               clock. Trinity draws no conclusion from them — a derived
               staleness verdict fired on the writing run's own output and
               taught the reader to ignore it. One span, so the sentence stays
               atomic and never strands the separator on its own line;
               `basis-full` gives it its own row, because the sibling h3 is
               `flex: 1 1 0%` and would otherwise truncate to make space. -->
          <span class="basis-full text-xs text-gray-500 dark:text-gray-400">{{ fresh.line }}</span>
        </header>

        <p v-if="pdfNote" class="border-b border-gray-200 px-4 py-2 text-xs text-status-warning-700 dark:border-gray-800 dark:text-status-warning-300 print:hidden"
           data-testid="canvas-pdf-note">{{ pdfNote }}</p>

        <!-- The share dialog. The wider reach names what it means AT the point
             of choosing (AC #2), not behind a warning nobody opens. -->
        <div v-if="shareOpen" class="border-b border-gray-200 px-4 py-3 dark:border-gray-800 print:hidden" data-testid="canvas-share-panel">
          <p class="text-xs font-semibold">Share this canvas</p>
          <label v-for="opt in shareScopes" :key="opt.scope" class="mt-2 flex items-start gap-2 text-xs">
            <input type="radio" :value="opt.scope" v-model="shareScope" :data-share-scope="opt.scope" class="mt-0.5" />
            <span>
              <span class="font-medium">{{ opt.label }}</span>
              <span v-if="opt.wide" class="ml-1 rounded bg-status-warning-100 px-1 text-[10px] text-status-warning-700 dark:bg-status-warning-500/16 dark:text-status-warning-300">wider</span>
              <span class="block text-gray-500 dark:text-gray-400">{{ opt.detail }}</span>
            </span>
          </label>
          <div class="mt-3 flex items-center gap-2">
            <button class="rounded-lg bg-action-primary-600 px-2.5 py-1 text-xs font-medium text-white disabled:opacity-50"
                    :disabled="busy" data-testid="canvas-share-create" @click="createShare">Create link</button>
            <button class="text-xs underline" @click="shareOpen = false">Close</button>
          </div>

          <ul v-if="shares.length" class="mt-3 space-y-1" data-testid="canvas-share-list">
            <li v-for="sh in shares" :key="sh.id" class="flex items-center gap-2 text-[11px]">
              <span class="min-w-0 flex-1 truncate">{{ summarize(sh) }}</span>
              <button class="underline" :data-share-copy="sh.id" @click="copyShare(sh)">Copy</button>
              <button class="text-status-danger-600 underline" :data-share-revoke="sh.id" @click="revokeShare(sh)">Revoke</button>
            </li>
          </ul>
          <p v-if="shareNote" class="mt-2 text-[11px] text-gray-500 dark:text-gray-400" data-testid="canvas-share-note">{{ shareNote }}</p>
        </div>

        <!-- The printable document, teleported to <body>. It has to be a body
             CHILD for the print rules to isolate it: they hide every other
             body child, which is what stops the browser printing the whole app
             around the canvas. Rendered only while printing, so the DOM does
             not carry a permanent hidden copy of every canvas.

             Same component the shared-link page renders, so the PDF is
             identical whichever surface produced it (AC #7). -->
        <Teleport to="body">
          <div v-if="printing" class="canvas-print-root" data-testid="canvas-print-doc">
            <CanvasDocument :canvas="detail || selected" :agent-name="agentName" />
          </div>
        </Teleport>

        <!-- ent#537 — every block renders inside the design kit, so an agent's
             `ck-*` markup looks the same on Agent Detail, the Workspace page
             and the rail. A declared `template` lays slotted blocks into named
             regions; whatever is not slotted follows in the stacked list, so a
             layout never hides a block. -->
        <CanvasKit class="px-4 py-4">
          <p v-if="detailError" class="text-xs text-status-danger-600 dark:text-status-danger-400" data-testid="canvas-detail-error">
            {{ detailError }}
          </p>
          <p
            v-else-if="!blocks.length"
            class="text-xs text-gray-500 dark:text-gray-400"
          >This canvas is empty.</p>
          <template v-else>
            <div
              v-if="placement"
              :class="['ck-layout', `ck-layout-${placement.template}`]"
              :data-canvas-template="placement.template"
            >
              <section
                v-for="region in placement.regions"
                :key="region.slot"
                :class="['ck-slot', `ck-slot-${region.slot}`, region.grid ? 'ck-slot-grid' : null]"
                :data-canvas-slot="region.slot"
              >
                <CanvasBlock
                  v-for="b in region.blocks"
                  :key="b.key"
                  :block="b"
                  :agent-name="detail?.agent_name || null"
                />
              </section>
            </div>
            <CanvasBlock
              v-for="b in (placement ? placement.unslotted : blocks)"
              :key="b.key"
              :block="b"
              :agent-name="detail?.agent_name || null"
            />
          </template>
        </CanvasKit>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import BaseSelect from '../base/BaseSelect.vue'
import BaseButton from '../base/BaseButton.vue'
import CanvasBlock from './CanvasBlock.vue'
import CanvasKit from './CanvasKit.vue'
import { placeBlocks } from './canvasLayouts'
import CanvasDocument from './CanvasDocument.vue'
import { SHARE_SCOPES, scopeCopy, shareSummary, shareUrl } from './canvasShare'
import {
  bulkDeleteOutcome,
  bulkDeletePrompt,
  canvasAutoSelect,
  canvasesAppeared,
  canvasOptionLabel,
  canvasSearchVisible,
  canvasHeadroom,
  canvasSelectorVisible,
  emptyState,
  filterCanvases,
  freshness,
  relativeTime,
  renderableBlocks,
  selectionState,
  sortCanvases,
} from './canvasUtils'

const props = defineProps({
  // Metadata rows (no blocks) — the list read.
  canvases: { type: Array, default: () => [] },
  // (canvasId) => Promise<canvas with blocks>. Injected so this component is
  // shared by the operator tab and the Workspace page, which read different
  // access-scoped endpoints; the panel never knows which.
  fetchDetail: { type: Function, required: true },
  viewer: { type: String, default: 'operator' }, // 'operator' | 'client'
  // ent#553 — the lifecycle actions, injected for the same reason
  // `fetchDetail` is: the operator tab and the Workspace call different
  // access-scoped endpoints and this component never learns which.
  //
  // `canManage` gates the AFFORDANCE, not the permission — the server
  // re-checks with its own predicate. It is false by default so a surface that
  // has not opted in shows a read-only panel rather than controls that 403
  // (AC #2: a user who may not delete does not see a control that fails).
  canManage: { type: Boolean, default: false },
  deleteCanvas: { type: Function, default: null },      // (id) => Promise
  bulkDeleteCanvases: { type: Function, default: null }, // (ids) => Promise<{deleted}>
  pinCanvas: { type: Function, default: null },          // (id, pinned) => Promise
  // The per-agent cap, so the header can warn BEFORE the agent hits the
  // refusal — the person who can act on it is not the one who receives it.
  canvasLimit: { type: Number, default: 0 },
  // ent#554 — the agent this canvas belongs to, for the document's byline.
  agentName: { type: String, default: '' },
  // ent#554 — injected like the others; null on a surface that cannot share.
  shareCanvas: { type: Function, default: null },      // (id, scope) => Promise<share>
  listShares: { type: Function, default: null },       // (id) => Promise<share[]>
  revokeCanvasShare: { type: Function, default: null }, // (shareId) => Promise
})
const emit = defineEmits(['start-chat', 'changed', 'canvas-selected'])

// ent#553 — a searchable, bounded list once the pile is real.
const SEARCH_THRESHOLD = 6
const query = ref('')
const manage = ref(false)
const selectedIds = ref([])
const busy = ref(false)
const actionError = ref('')
const actionNote = ref('')

// Sorted here as well as server-side: an optimistic pin or delete mutates the
// list in place, and re-sorting only on refetch would leave a just-pinned
// canvas sitting where it was.
const ordered = computed(() => sortCanvases(props.canvases))
const visible = computed(() => filterCanvases(ordered.value, query.value))
// The box survives a shrink below the threshold while a query is typed —
// otherwise the only writer of `query` unmounts and the stale text wedges
// the panel (`canvasSearchVisible`).
const showSearch = computed(() => canvasSearchVisible(ordered.value.length, SEARCH_THRESHOLD, query.value))
const headroom = computed(() => canvasHeadroom(props.canvases.length, props.canvasLimit))
const selection = computed(() => selectionState(selectedIds.value, visible.value))
// ent#724: the dropdown is ALWAYS rendered (the row never changes shape); the
// ent#553 gate now decides whether it is enabled — a single canvas with no
// search reads as a disabled one-option select, never a different layout.
const selectorEnabled = computed(() => canvasSelectorVisible({
  visible: visible.value.length, manage: false, query: query.value,
}))
// The open canvas stays an option even when a search filters it out, so the
// select never shows a blank while the canvas below still renders.
const options = computed(() => {
  const rows = visible.value
  if (!selectedId.value || rows.some((c) => c.canvas_id === selectedId.value)) return rows
  const open = ordered.value.find((c) => c.canvas_id === selectedId.value)
  return open ? [open, ...rows] : rows
})
const canManage = computed(() => props.canManage && !!props.deleteCanvas)

function ageOf(c) { return c?.updated_at ? relativeTime(c.updated_at) : 'never updated' }

// ent#554 — share + PDF.
const shareOpen = ref(false)
const shareScope = ref('authorized')   // the NARROW one is preselected
const shares = ref([])
const shareNote = ref('')
const pdfNote = ref('')
// Only true while the print dialog is being prepared/shown.
const printing = ref(false)
const shareScopes = SHARE_SCOPES.map((scope) => ({ scope, ...scopeCopy(scope) }))

function summarize(sh) { return shareSummary(sh) }

async function openShare() {
  shareOpen.value = true
  shareNote.value = ''
  if (!props.listShares) return
  const rows = await run(() => props.listShares(selectedId.value))
  if (rows !== null) shares.value = Array.isArray(rows) ? rows : []
}

async function createShare() {
  if (!props.shareCanvas) return
  const created = await run(() => props.shareCanvas(selectedId.value, shareScope.value))
  if (created === null) return
  shares.value = [created, ...shares.value]
  await copyShare(created)
}

async function copyShare(sh) {
  const url = shareUrl(sh.url || `/canvas/s/${sh.token}`,
                       typeof window !== 'undefined' ? window.location.origin : '')
  try {
    await navigator.clipboard.writeText(url)
    shareNote.value = 'Link copied.'
  } catch {
    // Clipboard access is denied in plenty of ordinary situations (insecure
    // origin, permissions). Showing the link is the fallback that always works.
    shareNote.value = url
  }
}

async function revokeShare(sh) {
  if (!props.revokeCanvasShare) return
  if (!window.confirm('Revoke this link? Anyone holding it will be told it was turned off.')) return
  const ok = await run(() => props.revokeCanvasShare(sh.id))
  if (ok !== null) {
    shares.value = shares.value.filter((s) => s.id !== sh.id)
    shareNote.value = 'Link revoked.'
  }
}

async function downloadPdf() {
  // Print-first (AC #4): the browser's own PDF over a print stylesheet. One
  // renderer — `CanvasDocument` — so the document cannot drift from the screen,
  // and no headless service to run or keep in step.
  pdfNote.value = ''
  if (typeof window === 'undefined' || typeof window.print !== 'function') {
    pdfNote.value = 'This browser cannot produce a PDF here — use Print and choose Save as PDF.'
    return
  }
  // Mount the teleported document first and let Vue flush, or `print()` fires
  // against a DOM that does not contain it yet and the sheet comes out empty.
  printing.value = true
  await nextTick()
  try {
    window.print()
  } catch {
    pdfNote.value = 'The PDF could not be produced. Use your browser’s Print → Save as PDF.'
  } finally {
    // `print()` blocks in every browser that implements it, but Safari has
    // historically returned early — `afterprint` is the reliable teardown and
    // this is the belt for browsers that never fire it.
    printing.value = false
  }
}

function toggleSelected(id) {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = [...next]
}

function toggleAll() {
  selectedIds.value = selection.value.all ? [] : visible.value.map((c) => c.canvas_id)
}

async function run(fn) {
  busy.value = true
  actionError.value = ''
  actionNote.value = ''
  try {
    return await fn()
  } catch (e) {
    // Named, never a generic failure: the person just tried to destroy or
    // reorder something and needs to know whether it happened.
    actionError.value = e?.response?.data?.detail || e?.message || 'That did not work.'
    return null
  } finally {
    busy.value = false
  }
}

async function togglePin(c) {
  if (!canManage.value || !props.pinCanvas) return
  const next = !c.pinned
  const ok = await run(() => props.pinCanvas(c.canvas_id, next))
  if (ok !== null) {
    c.pinned = next          // optimistic; `ordered` re-sorts immediately
    emitChanged()
  }
}

async function removeOne(c) {
  if (!canManage.value) return
  if (!window.confirm(bulkDeletePrompt(1))) return
  const ok = await run(() => props.deleteCanvas(c.canvas_id))
  if (ok !== null) {
    actionNote.value = bulkDeleteOutcome(1, [c.canvas_id])
    emitChanged()
  }
}

async function removeSelected() {
  if (!canManage.value || !selection.value.any) return
  const ids = selection.value.ids
  if (!window.confirm(bulkDeletePrompt(ids.length))) return
  const result = await run(() =>
    props.bulkDeleteCanvases ? props.bulkDeleteCanvases(ids) : null,
  )
  if (result !== null) {
    // Reports what the SERVER removed, not what was asked — "3 of 5" is the
    // honest line when someone else deleted one first.
    actionNote.value = bulkDeleteOutcome(ids.length, result?.deleted ?? ids)
    selectedIds.value = []
    emitChanged()
  }
}

function emitChanged() { emit('changed') }

const selectedId = ref(null)
const detail = ref(null)
const detailError = ref('')

const empty = computed(() => emptyState(props.viewer))
const selected = computed(
  () => detail.value || props.canvases.find((c) => c.canvas_id === selectedId.value) || null,
)
// Both facts are relative, so a frozen clock would keep claiming the agent
// "just ran" on a tab left open for hours — and Agent Detail does not poll at
// all. One 60s tick, the display's own granularity, cleared on unmount: this
// component mounts in three places and a leaked interval per mount is the real
// cost, not the assignment. The tick refreshes the STRING, not the payload, so
// it can only make the agent look less recently active than it is — the
// fail-quiet direction (#2734).
const nowMs = ref(Date.now())
const tick = setInterval(() => { nowMs.value = Date.now() }, 60_000)
onBeforeUnmount(() => clearInterval(tick))

const fresh = computed(() => freshness(selected.value || {}, nowMs.value))
const blocks = computed(() => renderableBlocks(detail.value?.blocks))
// null → stacked (no template, an unknown one, or nothing slotted).
const placement = computed(() => placeBlocks(detail.value?.template, blocks.value))

// Guards the fetch against a later selection: the list's own first pick and
// a reader's click a moment later are two fetches in flight, and without this
// the SLOWER one used to win — the header named one canvas and the blocks
// belonged to another (#2583, caught by the gallery on every switch).
let selectSeq = 0

async function select(id) {
  if (!id) return
  const seq = ++selectSeq
  selectedId.value = id
  // ent#555 — announce what the user is now looking at, so a turn sent from
  // the conversation can carry it. Emitted on the auto-select too (the watch
  // below calls this), or the FIRST turn of a session would carry nothing.
  emit('canvas-selected', id)
  detail.value = null
  detailError.value = ''
  try {
    const next = await props.fetchDetail(id)
    if (seq !== selectSeq) return // superseded
    detail.value = next
  } catch (e) {
    if (seq !== selectSeq) return
    // Keep the header — the metadata row is real and its timestamp is the
    // honest part. Only the blocks are missing, and we say so.
    detailError.value = 'Could not load this canvas.'
  }
}

// #3218 — the ids of the last non-empty list (`null` before the first load
// and after an empty list),
// so a refresh can tell a canvas the agent just CREATED from one already there.
let knownIds = null
// A new canvas that arrived while the reader was mid-interaction (manage mode,
// a search, the share dialog): followed when the interaction ends, never by
// discarding it. A canvas the reader picks in the meantime cancels it.
const pendingFollow = ref(null)
const interacting = computed(() => manage.value || !!String(query.value || '').trim() || shareOpen.value)

/** A pick the READER made — it wins over any follow still waiting. */
function pick(id) {
  pendingFollow.value = null
  select(id)
}

watch(
  () => props.canvases,
  (rows) => {
    if (!rows?.length) {
      selectedId.value = null
      detail.value = null
      // An empty list is not a baseline (#3218 review C1): Agent Detail mounts
      // the panel with `[]` before its list loads, and a `new Set()` here made
      // every row of that first real list an "arrival" — opening the most
      // recently updated instead of the pinned-first row. Back to "never loaded".
      knownIds = null
      pendingFollow.value = null
      return
    }
    const appeared = canvasesAppeared(knownIds, rows)
    knownIds = new Set(rows.map((c) => c?.canvas_id).filter(Boolean))
    if (pendingFollow.value && !knownIds.has(pendingFollow.value)) pendingFollow.value = null
    // The open canvas is gone (deleted, or a different agent's list): the new
    // canvas if one just arrived, else the first row — as before.
    if (!rows.some((c) => c.canvas_id === selectedId.value)) {
      select(appeared || rows[0].canvas_id)
      return
    }
    if (!appeared) return
    if (interacting.value) pendingFollow.value = appeared
    else select(appeared)
  },
  { immediate: true },
)

// #3218 — the interaction ended: show the canvas that arrived during it.
watch(interacting, (busy) => {
  const id = pendingFollow.value
  if (busy || !id) return
  pendingFollow.value = null
  if (knownIds?.has(id) && id !== selectedId.value) select(id)
})

// ent#553 review — while a search is active the selection follows the MATCHES:
// the list-watcher above keys off the unfiltered `props.canvases`, so a
// narrowing to one hit never selected it. `canvasAutoSelect` is a no-op with
// no query and when the selection is already a match.
watch(
  () => [visible.value, query.value],
  () => {
    const next = canvasAutoSelect(visible.value, selectedId.value, query.value)
    // A match the reader's search selected is the reader's pick: it cancels a
    // follow still waiting, or clearing the query would move them off it.
    if (next) pick(next)
  },
)

// ent#475 — the selected canvas was REWRITTEN (same id, newer `updated_at`) by
// a refresh of the metadata list: re-read its blocks. Without this the rail's
// "updated" dot could light, the tab open, and the blocks on screen be the
// ones fetched before the agent's last write — the header would say "updated
// just now" over content that was not.
watch(
  () => props.canvases.find((c) => c.canvas_id === selectedId.value)?.updated_at,
  (updatedAt) => {
    if (!updatedAt || !detail.value) return
    if (detail.value.updated_at !== updatedAt) select(selectedId.value)
  },
)
</script>
