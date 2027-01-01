<template>
  <div
    ref="canvasEl"
    class="fleet-canvas"
    :class="{ panning: isPanning, 'gv-phone': phone }"
    :style="canvasStyle"
    @pointerdown="onCanvasPointerDown"
    @pointermove="onCanvasPointerMove"
    @dragstart="onCanvasDragStart"
    @pointerup="endPan"
    @pointercancel="endPan"
  >
    <div class="gv-world" :style="worldStyle">
      <!-- PROTOTYPE org overlay — derived department zones (hull model):
           frames follow wherever the member tiles sit; never a constraint. -->
      <template v-if="showZones">
        <div
          v-for="z in zones"
          :key="'z' + z.dept"
          class="gv-zone"
          :class="{
            hot: dropZone === z.dept,
            readonly: z.readOnly,
            blockdragging: zoneDrag && zoneDrag.dept === z.dept,
            invalid: zoneDrag && zoneDrag.dept === z.dept && !zoneDrag.valid,
          }"
          :style="zoneStyle(z)"
        >
          <div
            class="gv-zonehead"
            :title="z.readOnly
              ? 'Derived from plain tags (read-only) — create a department to organize explicitly. Drag to move the whole group.'
              : 'Drag to move the whole department'"
            @pointerdown.stop.prevent="startZoneDrag(z, $event)"
          >
            <span class="zname" :title="z.dept">{{ z.dept }}</span>
            <span class="zstat" title="Counts include only agents you can access">{{ z.count }} agent{{ z.count === 1 ? '' : 's' }} · {{ z.running }} running</span>
            <!-- Taking an agent out of a department (#5325) is a deliberate
                 two-step verb, never a side effect of a drag: the zone is a
                 hull that follows its members, so a tile has no "outside" to
                 be dragged to. Departments read from plain tags have no tag
                 of their own to remove, so they offer none. -->
            <button
              v-if="!z.readOnly"
              type="button"
              class="zact"
              :class="{ on: removeMode && removeMode.dept === z.dept }"
              data-testid="zone-remove"
              :aria-pressed="String(!!(removeMode && removeMode.dept === z.dept))"
              :aria-label="`Remove agents from ${z.dept}`"
              :title="`Take agents out of ${z.dept}: press, then click their tiles`"
              @pointerdown.stop
              @click.stop="startRemoveMode(z)"
            >Remove agents</button>
          </div>
        </div>
      </template>

      <!-- PROTOTYPE org overlay — reporting lines (manager → report) -->
      <svg
        v-if="wireLayer"
        class="gv-wires"
        :style="{ left: wireLayer.x + 'px', top: wireLayer.y + 'px' }"
        :width="wireLayer.w"
        :height="wireLayer.h"
        :viewBox="`0 0 ${wireLayer.w} ${wireLayer.h}`"
      >
        <g :transform="`translate(${-wireLayer.x},${-wireLayer.y})`">
          <!-- One translucent group per tier (dim → base → hot): a trunk or bus
               shared by several lines keeps one tone, and a highlighted line
               paints over its siblings (#2066). -->
          <g v-for="t in wireTiers" :key="t.cls" class="gv-wire-tier" :class="t.cls">
            <g v-for="e in t.edges" :key="e.id" class="gv-wire" :data-edge="e.id">
              <path class="gv-wire-line" :d="e.d"></path>
              <path class="gv-wire-ah" :d="e.ah"></path>
            </g>
          </g>
          <!-- Hit targets cover only the part of a line no sibling shares
               (`computeEdges` → `hit`), so a click on a shared trunk or bus
               can never remove an arbitrary sibling. -->
          <path
            v-for="e in wireLayer.edges"
            :key="'hit:' + e.id"
            class="gv-wire-hit"
            :data-edge="e.id"
            :d="e.hit"
            @click.stop="removeEdge(e)"
            @pointerenter="onEdgeEnter(e)"
            @pointerleave="onEdgeLeave(e)"
          ></path>
          <template v-if="connectDraft">
            <path class="gv-wire-line adding" :d="connectDraft.d"></path>
            <path class="gv-wire-ah adding" :d="connectDraft.ah"></path>
          </template>
        </g>
      </svg>

      <!-- Direction affordances (world space): hover chip on a line, and the
           live pill naming the relationship the in-flight drag will create -->
      <div
        v-if="hoverEdge && !connecting"
        class="gv-edgechip"
        :style="{ left: hoverEdge.mid.x + 'px', top: hoverEdge.mid.y + 'px' }"
      >{{ hoverEdge.manager }} → {{ hoverEdge.report }} · click line to remove</div>
      <div
        v-if="connecting && connectTarget"
        class="gv-connectpill"
        :style="{ left: connecting.x + 'px', top: connecting.y + 22 + 'px' }"
      >{{ connectTarget }} will report to {{ connecting.source }}</div>

      <div
        class="gv-grid"
        :class="{ showcells: isDragging }"
        role="list"
        aria-label="Agent tiles — drag to any cell on the canvas"
        @pointerdown="onTilePointerDown"
        @pointermove="onTilePointerMove"
        @pointerup="onTilePointerUp"
        @pointercancel="onTilePointerUp"
        @keydown="onTileKeydown"
      >
        <!-- Free-cell shading across the viewport while dragging -->
        <div
          v-for="mark in cellMarks"
          :key="'m' + mark.key"
          class="gv-cellmark"
          :style="{ width: CELL_W + 'px', height: CELL_H + 'px', transform: `translate(${mark.x}px,${mark.y}px)` }"
        ></div>

        <!-- Target-cell socket (dashed when the drop would swap) -->
        <div
          class="gv-socket"
          :class="{ show: isDragging, swap: socketSwap }"
          :style="{ width: CELL_W + 'px', height: CELL_H + 'px', transform: `translate(${socketX}px,${socketY}px)` }"
        ></div>

        <!-- Block-move target sockets: one per member tile of the dragged
             zone; red when any target cell is taken by a non-member -->
        <div
          v-for="s in zoneSockets"
          :key="'zs' + s.key"
          class="gv-socket show"
          :class="{ invalid: zoneDrag && !zoneDrag.valid }"
          :style="{ width: CELL_W + 'px', height: CELL_H + 'px', transform: `translate(${s.x}px,${s.y}px)` }"
        ></div>

        <!-- Where a new agent is about to land (the drop socket, dashed) -->
        <div
          v-for="a in landingSockets"
          :key="'as' + a.name"
          class="gv-socket gv-arrive-socket"
          :style="{ width: CELL_W + 'px', height: CELL_H + 'px', transform: `translate(${a.x}px,${a.y}px)`, '--arrive-d': a.delay + 'ms' }"
        ></div>

        <!-- Tiles -->
        <div
          v-for="agent in placedAgents"
          :key="agent.name"
          class="gv-tile"
          :class="{
            system: agent.is_system,
            dragging: draggingName === agent.name,
            snapping: snappingName === agent.name,
            locked: lockedName === agent.name,
            linktarget: connectTarget === agent.name,
            blockdrag: zoneDrag && zoneDrag.memberSet.has(agent.name),
            arriving: arriving[agent.name]?.phase === 'landing',
            removable: removeMembers && removeMembers.has(agent.name),
            outside: removeMembers && !removeMembers.has(agent.name),
          }"
          :style="tileStyle(agent.name)"
          :data-arrival="arriving[agent.name]?.phase"
          :data-agent="agent.name"
          role="listitem"
          tabindex="0"
          :aria-label="agent.name + ' — drag to any cell, or use arrow keys'"
          @transitionend="onTileTransitionEnd(agent.name, $event)"
          @pointerenter="onTileEnter(agent.name)"
          @pointerleave="onTileLeave(agent.name)"
        >
          <!-- Viewport-aware hydration: far-away tiles render a light
               placeholder and fetch nothing (#47 perf requirement). -->
          <AgentTile
            v-if="visibleNames.has(agent.name)"
            :agent="agent"
            :now="now"
            :dept="deptByAgent[agent.name] || null"
          />
          <div v-else class="gv-tile-far">{{ agent.name }}</div>
          <!-- A new agent: an accent edge and a tag that stay a few seconds
               after it lands, so the eye can find what was just made. -->
          <span v-if="arriving[agent.name]" class="gv-arrive-fx" aria-hidden="true">
            <i class="gv-arrive-sheen"></i>
            <b class="gv-arrive-tag" :style="{ transform: `scale(${tagScale})` }">New</b>
          </span>
          <!-- PROTOTYPE org overlay: bottom connector — drag DOWN onto
               another agent to make it report to this one (org-chart
               direction: manager above, report below) -->
          <span
            v-if="showLines && visibleNames.has(agent.name)"
            class="gv-handle nodrag"
            title="Drag down onto an agent — it will report to this one"
            @pointerdown.stop.prevent="startConnect(agent.name, $event)"
          ></span>
        </div>

        <!-- Info tiles (ent#325). Same `.gv-tile` chassis and the same
             `data-agent` hook, so drag / swap-with-preview / keyboard /
             culling / the snap socket all apply with no second code path.
             Deliberately NO connect handle: an info tile is not an org node
             and can never be a reporting-line endpoint. -->
        <div
          v-for="w in placedWidgets"
          :key="w.key"
          class="gv-tile gv-tile-widget"
          :class="{
            dragging: draggingName === w.key,
            snapping: snappingName === w.key,
            locked: lockedName === w.key,
            outside: !!removeMembers,
          }"
          :style="tileStyle(w.key)"
          :data-agent="w.key"
          role="listitem"
          tabindex="0"
          :aria-label="w.entry.title + ' info tile — drag to any cell, or use arrow keys'"
          @transitionend="onTileTransitionEnd(w.key, $event)"
        >
          <!-- `unfilteredAgents`, not `agents`: the ent#261 type-to-filter
               narrows `props.agents` live, per keystroke, and an info tile is
               FLEET-scope — its rows are not the search result. Binding the
               narrowed list would degrade every non-matching row's display
               label to a raw slug as you type. Same seam the org overlay
               already uses (#305).
               `:now` only when the catalog entry declares `wantsTick`, so a
               tile that renders no clock is not re-rendered once per second
               forever (epic #94 queues eight tiles). -->
          <component
            :is="w.entry.component"
            v-if="visibleNames.has(w.key)"
            :agents="unfilteredAgents"
            :now="w.entry.wantsTick ? now : undefined"
          />
          <div v-else class="gv-tile-far">{{ w.entry.title }}</div>
        </div>
      </div>
    </div>

    <!-- Zoom controls (bottom-left, Vue Flow-style; on a phone top-left, with
         the readout under them: the app's corner button has the bottom-left) -->
    <div class="gv-zoomctl">
      <button type="button" title="Zoom in" aria-label="Zoom in" @click="zoomStep(1.2)">
        <svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"></path></svg>
      </button>
      <button type="button" title="Zoom out" aria-label="Zoom out" @click="zoomStep(1 / 1.2)">
        <svg viewBox="0 0 24 24"><path d="M5 12h14"></path></svg>
      </button>
      <button type="button" title="Fit view" aria-label="Fit view" @click="fitView">
        <svg viewBox="0 0 24 24"><path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"></path></svg>
      </button>
    </div>
    <span class="gv-zoomlvl">{{ Math.round(vz * 100) }}%</span>

    <!-- Tiles menu (ent#325). Placed in the existing bottom control cluster
         rather than as a fifth top-level header button: the grid header
         already carries Tidy up / Reset layout and gained Zones / Lines /
         Group by dept / New dept from #305, and the issue's scope note asks
         that the responsive ladder not be widened unconditionally. -->
    <div class="gv-tilesctl">
      <button
        type="button"
        class="act"
        :class="{ on: tilesMenuOpen }"
        aria-haspopup="true"
        :aria-expanded="tilesMenuOpen"
        title="Show or hide fleet info tiles"
        @click="tilesMenuOpen = !tilesMenuOpen"
      >Tiles ▾</button>
      <div v-if="tilesMenuOpen" class="gv-tilesmenu" @pointerdown.stop>
        <p v-if="!widgetCatalog.length" class="empty">No info tiles available.</p>
        <label v-for="w in widgetCatalog" :key="w.id">
          <input
            type="checkbox"
            :checked="isWidgetOn(w)"
            @change="gridStore.setWidgetEnabled(w.id, $event.target.checked)"
          />
          <span>{{ w.title }}</span>
        </label>
        <button type="button" class="reset" @click="resetTiles">Reset to defaults</button>
      </div>
    </div>

    <!-- PROTOTYPE org overlay controls -->
    <div class="gv-orgctl">
      <button type="button" :class="{ on: showZones }" title="Show department zones (dept-* tags; plain tags as fallback)" @click="toggleZones">Zones</button>
      <button type="button" :class="{ on: showLines }" title="Show reporting lines (reports-to-* tags)" @click="toggleLines">Lines</button>
      <button
        type="button"
        class="act"
        title="One-shot arrange into department blocks — tiles stay fully hand-editable after"
        @click="arrangeNow"
      >Group by dept</button>
      <button
        type="button"
        class="act"
        title="Create a department, then click agents to assign them"
        @click="openNewDept"
      >New dept</button>
    </div>

    <!-- New-department popover (field recipe: named validation, Esc/Enter) -->
    <div v-if="newDeptOpen" class="gv-newdept">
      <label for="gv-newdept-name">New department</label>
      <input
        id="gv-newdept-name"
        v-model="newDeptName"
        type="text"
        placeholder="marketing"
        autocomplete="off"
        spellcheck="false"
        @keydown.enter.prevent="confirmNewDept"
        @keydown.esc.stop="closeNewDept"
        @pointerdown.stop
      />
      <p v-if="newDeptError" class="err">{{ newDeptError }}</p>
      <div class="row">
        <button type="button" class="primary" @click="confirmNewDept">Create</button>
        <button type="button" @click="closeNewDept">Cancel</button>
      </div>
    </div>

    <!-- Assign-mode banner -->
    <div v-if="assignMode" class="gv-assignbanner">
      Adding agents to <b>{{ assignMode.dept }}</b> — click tiles to assign
      <span class="cnt">{{ assignMode.added.length }} so far</span>
      <button type="button" @click="endAssignMode">Done</button>
    </div>
    <!-- Remove-mode banner: same footprint and place as the assign banner;
         the two modes never run together. -->
    <div v-else-if="removeMode" class="gv-assignbanner" data-testid="remove-banner">
      Removing agents from <b>{{ removeMode.dept }}</b> — click a tile to take it out
      <button type="button" @click="endRemoveMode">Done</button>
    </div>

    <!-- The core pair landing on a fresh install (ent#1419): said, not shown half -->
    <div v-if="pairHeld" class="gv-emptyzones" role="status" data-testid="grid-pair-arriving">
      <span>Your Chief of Staff and Company Brain are arriving…</span>
    </div>

    <!-- Empty state: zones on, none derivable. Not on a fresh install that has
         only what it came with (ent#1419): nothing there carries a department yet. -->
    <div v-else-if="showZones && zones.length === 0 && placedAgents.length && !assignMode && !removeMode && !onlyWhatCame" class="gv-emptyzones">
      <b>No departments yet.</b>
      <span>Zones appear when agents carry a department.</span>
      <button type="button" @click="openNewDept">New department</button>
    </div>

    <!-- Org toast: completed verbs (+Undo); failures persist until dismissed -->
    <div v-if="orgToast" class="gv-orgtoast" :class="orgToast.type" role="status">
      <span class="msg">{{ orgToast.message }}</span>
      <button v-if="orgToast.undo" type="button" class="undo" @click="undoToast">Undo</button>
      <button type="button" class="x" aria-label="Dismiss" @click="dismissToast">✕</button>
    </div>

    <!-- Persistence notice (ent#413): the server could not load or save the
         user's record. Honest, dismissable, and never blocking — the grid
         keeps working from this browser's copy. -->
    <div v-if="gridStore.persistNotice" class="gv-orgtoast gv-persist error" role="status">
      <span class="msg">{{ gridStore.persistNotice }}</span>
      <button type="button" class="x" aria-label="Dismiss" @click="gridStore.dismissPersistNotice()">✕</button>
    </div>

    <!-- Board-level legend: the activity chart's trigger colors, once (on a
         phone a row of its own above the app's corner button) -->
    <div class="gv-legend" title="Execution trigger types (14-day activity chart)">
      <span><i class="ls"></i>Scheduled</span>
      <span><i class="lm"></i>Manual · MCP</span>
      <span><i class="le"></i>External</span>
      <span v-if="showLines" class="lrep" title="Reporting line (manager → report)">
        <svg viewBox="0 0 22 8" width="22" height="8" aria-hidden="true"><path d="M0 4 H14" stroke="currentColor" stroke-width="1.5" fill="none"></path><path d="M13 0.8 L21 4 L13 7.2 Z" fill="currentColor"></path></svg>
        Reporting
      </span>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import AgentTile from './AgentTile.vue'
// Side-effect import: registers the info-tile catalog into GRID_WIDGETS.
import './tiles/catalog'
import { useFleetGridStore } from '@/stores/fleetGrid'
import {
  CELL_W,
  CELL_H,
  GAP_X,
  GAP_Y,
  Z_MIN,
  Z_MAX,
  COORD_LIMIT,
  cellXY,
  cellFromCenter,
  layoutBBox,
  occupantAt,
} from '@/utils/gridLayout'
import {
  catalogFor,
  isWidgetEnabled,
  widgetById,
  widgetIdFromKey,
} from '@/utils/gridWidgets'
import { zoneAt, firstLoadLayout, firstLoadView, firstLoadBoard, firstViewObstacles, orgMeta, orgChartBoard, hasOwnDepartment, GRID_PHONE_QUERY, phoneCornerVars } from '@/utils/gridOrg'
import { useFirstRunStore } from '@/stores/firstRun'
import { CORE_AGENT_ROLES, coreAgentOrder } from '@/utils/firstSession'
import { useOrgOverlay } from '@/composables/useOrgOverlay'

/**
 * FleetGrid (trinity-enterprise#47) — the Grid dashboard mode's magnetic
 * tile canvas: an unbounded pan/zoom lattice with iPhone-style tile drag,
 * live snap preview, swap-with-preview, tidy/reset, and keyboard reorder.
 * Interaction constants and physics come verbatim from the approved design
 * of record. No Vue Flow dependency in this mode.
 */
const props = defineProps({
  agents: { type: Array, required: true },
  // Names that joined the fleet just now (networkStore.arrivals). Each lands
  // on the grid once: see "arrivals" below.
  arrivals: { type: Array, default: () => [] },
  // ent#261 × ent#305: `agents` is the visibleAgents seam (type-to-filter
  // narrows it live), but the org overlay derives its WORLD from its roster —
  // filtering out the only dept-* agent would flip the fleet into bootstrap
  // mode and drop reporting lines as you type. The overlay therefore reads
  // this unfiltered roster for org DATA; geometry stays naturally gated on
  // placed/rendered tiles (computeZones/computeEdges skip absent layout).
  orgAgents: { type: Array, default: null },
})

const gridStore = useFleetGridStore()

const DOT_GAP = 22
const reducedMotion =
  typeof window !== 'undefined' &&
  window.matchMedia('(prefers-reduced-motion: reduce)').matches

// Below 768 px the bottom-left of the screen belongs to the app's own corner
// element (the assistant's button, or the getting-started steps), so the zoom
// controls, the legend and the top banners are arranged around it. One answer
// decides both what the scoped CSS draws (`gv-phone` and the positions, as
// variables on the root) and which boxes the first view is fitted clear of
// (`overlayObstacles`), so the two cannot disagree. Declared up here: setup's
// own sync reaches `overlayObstacles` on a remount.
const phoneQuery =
  typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia(GRID_PHONE_QUERY)
    : null
const phone = ref(Boolean(phoneQuery?.matches))
const PHONE_VARS = phoneCornerVars()
function onPhoneChange(e) {
  phone.value = Boolean(e.matches)
  // The controls have moved: an automatic board is fitted again around them.
  nextTick(measureCanvas)
}

// --- view state (world transform) ---
const canvasEl = ref(null)
const vz = ref(1)
const vtx = ref(0)
const vty = ref(0)
const canvasW = ref(0)
const canvasH = ref(0)

const worldStyle = computed(() => ({
  transform: `translate(${vtx.value}px,${vty.value}px) scale(${vz.value})`,
}))

// The dotted background lives in world space: dots scale + translate with
// the view (same canvas language as the graph view).
const canvasStyle = computed(() => ({
  backgroundSize: `${DOT_GAP * vz.value}px ${DOT_GAP * vz.value}px`,
  backgroundPosition: `${vtx.value}px ${vty.value}px`,
  ...(phone.value ? PHONE_VARS : null),
}))

// trinity-enterprise#1416: the person moved the view themselves (zoom or pan);
// the automatic board then stops re-fitting under them.
let viewTouched = false

function zoomAt(px, py, nz) {
  viewTouched = true
  nz = Math.max(Z_MIN, Math.min(Z_MAX, nz))
  const wx = (px - vtx.value) / vz.value
  const wy = (py - vty.value) / vz.value
  vz.value = nz
  vtx.value = px - wx * nz
  vty.value = py - wy * nz
}

function zoomStep(factor) {
  zoomAt(canvasW.value / 2, canvasH.value / 2, vz.value * factor)
}

function onWheel(e) {
  e.preventDefault()
  const rect = canvasEl.value.getBoundingClientRect()
  const factor = Math.exp(-e.deltaY * 0.0018)
  zoomAt(e.clientX - rect.left, e.clientY - rect.top, vz.value * factor)
}

function fitView() {
  const b = layoutBBox(layout.value)
  // Include the half-out avatar overhang on the left edge.
  b.x -= 28
  b.w += 28
  const vw = canvasW.value
  const vh = canvasH.value
  if (!vw || !vh) return
  const pad = 56
  vz.value = Math.max(0.15, Math.min((vw - pad) / b.w, (vh - pad) / b.h, 1.1))
  vtx.value = (vw - b.w * vz.value) / 2 - b.x * vz.value
  vty.value = (vh - b.h * vz.value) / 2 - b.y * vz.value
}

// --- layout ---
const layout = computed(() => gridStore.layout)

// trinity-enterprise#1419: the first seconds of a fresh install. The seed pass
// creates the core pair one after the other, so for a few seconds one of them
// stood alone on the Grid. While the board is the untouched first-load
// arrangement of an install that has only what it came with, the one present
// is held back (with a note) until the other lands — at most PAIR_WAIT_MS, and
// at most once per browser: seeing the pair together, or a hold that ran its
// full PAIR_WAIT_MS, is recorded, so a Chief of Staff deleted later (or a seed
// that never came) does not hide the Brain on every visit. Declared before `placedAgents`, and
// reaching the stores directly, so setup's own sync never meets a binding
// that is not initialised yet.
const PAIR_WAIT_MS = 30000
const PAIR_SEEN_KEY = 'trinity-grid-core-pair-seen'
const CORE_PAIR = Object.keys(CORE_AGENT_ROLES)
const pairWaitOver = ref(false)
const pairSeen = ref((() => {
  try { return Boolean(localStorage.getItem(PAIR_SEEN_KEY)) } catch { return true }
})())
function recordPairSeen() {
  if (pairSeen.value) return
  pairSeen.value = true
  try { localStorage.setItem(PAIR_SEEN_KEY, '1') } catch { /* held once more at most, for PAIR_WAIT_MS */ }
}
const pairTimer = setTimeout(() => {
  // A hold that ran out is the one this browser gets; a mount that held nothing keeps it.
  if (pairHeld.value) recordPairSeen()
  pairWaitOver.value = true
}, PAIR_WAIT_MS)
onBeforeUnmount(() => clearTimeout(pairTimer))
const rosterNow = () => props.orgAgents || props.agents
// A fresh install with nothing of the person's own yet: only the agents it came with.
const onlyWhatCame = computed(() => {
  const fr = useFirstRunStore()
  if (!fr.loaded || fr.freshInstall !== true) return false
  const came = new Set([...(fr.seededAgents || []), ...coreAgentOrder(fr.coreAgents)])
  return rosterNow().every((a) => a.is_system || came.has(a.name))
})
watch(
  () => CORE_PAIR.every((n) => rosterNow().some((a) => a.name === n)),
  (both) => {
    if (both) recordPairSeen()
  },
  { immediate: true }
)
const pairHeld = computed(() => {
  if (pairSeen.value || pairWaitOver.value || !onlyWhatCame.value || !useFleetGridStore().layoutIsAuto) return null
  const here = CORE_PAIR.filter((n) => rosterNow().some((a) => a.name === n))
  return here.length === 1 ? here[0] : null
})

const placedAgents = computed(() =>
  props.agents.filter((a) => layout.value[a.name] && a.name !== pairHeld.value)
)

/**
 * The roster WITHOUT the ent#261 type-to-filter narrowing.
 *
 * `props.agents` is the `visibleAgents` seam, which the `/` filter narrows live
 * per keystroke; `props.orgAgents` is the unfiltered list the org overlay (#305)
 * already needed for the same reason. Fleet-scope consumers — the overlay's
 * world, and every info tile — read this one.
 */
const unfilteredAgents = computed(() => props.orgAgents || props.agents)

// --- info tiles (ent#325) ---
const tilesMenuOpen = ref(false)
const widgetCatalog = computed(() => catalogFor(gridStore.isAdmin))
function isWidgetOn(entry) {
  return isWidgetEnabled(entry, gridStore.widgetPrefs)
}
function resetTiles() {
  gridStore.resetWidgets()
  tilesMenuOpen.value = false
}

/** Enabled tiles that have a position — the widget analogue of placedAgents. */
const placedWidgets = computed(() =>
  gridStore.activeWidgetKeys
    .filter((key) => layout.value[key])
    .map((key) => ({ key, entry: widgetById(widgetIdFromKey(key)) }))
    .filter((w) => w.entry && w.entry.component)
)

/**
 * Veto cells that fall inside a department frame when seeding a new tile
 * (#305 interlock D). Rows -3..-1 are empty of TILES, but a department whose
 * members were dragged upward has a hull that reaches there, and a tile
 * seeded inside that frame would read as one of its members.
 */
function isCellBlocked(c, r) {
  if (!zones.value || zones.value.length === 0) return false
  const [x, y] = cellXY(c, r)
  return !!zoneAt(zones.value, x + CELL_W / 2, y + CELL_H / 2)
}

// trinity-enterprise#1416: the board nobody has arranged yet. Arranged from the
// roster WITHOUT the type-to-filter (typing must not reshuffle it); the core
// agents (the Chief of Staff, then the Company Brain below it) lead; their
// order is `coreAgentOrder`, never only the core agents present at the read.
// Only an install whose first seed ran under ent#1416 opens on it
// (`fresh_install` on the first-run read); an existing install with nothing
// saved (a new teammate, a new browser) keeps the old default placement. Until
// that read lands nothing is placed or saved, so the old default is never
// written over a fresh install that has not been told apart yet. When the read
// fails or answers "not known" (`freshInstall === null`), the old placement is
// SHOWN but kept automatic — not saved — while the store asks again; it is
// saved only once the answer is known or the person moves a tile.
const firstRunStore = useFirstRunStore()
// The canvas the first-load board is shaped for: the info tiles go two to a
// row when one row cannot be read on it (the assistant open beside it). Kept
// from the moment the person moves the view, so their board never reshapes.
const boardCanvas = { w: 0, h: 0 }
// Declared here, before anything that reaches it: setup's own sync arranges the
// first-load board synchronously when the first-run read is already in (a
// remount after a mode switch), and a `const` further down is not yet
// initialised then — the ReferenceError aborted setup and the Grid never drew.
const OVERLAY_SELECTORS = ['.gv-orgctl', '.gv-tilesctl', '.gv-zoomctl', '.gv-zoomlvl', '.gv-legend']
function arrangeFirstLoad(widgetKeys) {
  const roster = unfilteredAgents.value
  const meta = orgMeta(roster)
  const core = coreAgentOrder(firstRunStore.coreAgents)
  const obstacles = overlayObstacles(boardCanvas.w, boardCanvas.h)
  // trinity-enterprise#1453: a built system (a department beside headquarters)
  // opens as its org chart, read from the reporting lines.
  if (hasOwnDepartment(roster)) return orgChartBoard(roster, widgetKeys, meta, core, boardCanvas.w, boardCanvas.h, { obstacles })
  const build = (tileCols) => firstLoadLayout(roster, widgetKeys, meta, core, { tileCols })
  return firstLoadBoard(build, boardCanvas.w, boardCanvas.h, { obstacles }, roster)
}
const waitForInstallKind = () => null
let heldForInstallKind = false

function syncLayoutFromAgents() {
  const names = props.agents.map((a) => a.name)
  const systemNames = new Set(props.agents.filter((a) => a.is_system).map((a) => a.name))
  let arrange = null
  if (!firstRunStore.loaded) arrange = waitForInstallKind
  else if (firstRunStore.freshInstall === true) arrange = arrangeFirstLoad
  else if (firstRunStore.freshInstall !== false) {
    arrange = () => gridStore.defaultArrangement(names, systemNames, newcomerOriginFor, isCellBlocked)
    firstRunStore.ensureInstallKind()   // not known: shown unsaved, and asked again
  }
  gridStore.syncLayout(names, systemNames, newcomerOriginFor, isCellBlocked, arrange)
  if (arrange === waitForInstallKind && !Object.keys(gridStore.layout).length) heldForInstallKind = true
}

// The first-run read decides which board an unsaved layout gets; once it
// lands, place the board and frame it (the mount-time fit saw an empty board).
watch(
  () => firstRunStore.loaded,
  (loaded) => {
    if (!loaded || !heldForInstallKind) return
    heldForInstallKind = false
    syncLayoutFromAgents()
    nextTick(fitBoard)
  }
)

// A retried read that settles the install kind re-arranges a board nobody has
// arranged yet: fresh → the first-load arrangement; existing → the old
// placement, now saved.
watch(
  () => firstRunStore.freshInstall,
  () => {
    if (!gridStore.layoutIsAuto) return
    syncLayoutFromAgents()
    nextTick(fitBoard)
  }
)

// While the board is automatic, its shape also follows the org tags (a
// department or line that lands a poll after the agent) and the core-agent
// list (read after first paint).
watch(
  () => gridStore.layoutIsAuto && [
    unfilteredAgents.value.map((a) => `${a.name}:${(a.tags || []).join(',')}`).join('|'),
    (firstRunStore.coreAgents || []).join(','),
  ].join('#'),
  (key) => { if (key) syncLayoutFromAgents() }
)

// Toggling a tile on/off re-runs the reconcile so it is seeded (or dropped)
// immediately rather than on the next roster change.
watch(() => gridStore.activeWidgetKeys.join('\n'), () => syncLayoutFromAgents())


// --- viewport culling (#47: render/hydrate only tiles near the viewport) ---
const visibleNames = computed(() => {
  const set = new Set()
  const vw = canvasW.value
  const vh = canvasH.value
  if (!vw || !vh) return set
  const x0 = -vtx.value / vz.value
  const y0 = -vty.value / vz.value
  const w2 = vw / vz.value
  const h = vh / vz.value
  const mx = w2 * 0.6
  const my = h * 0.6
  for (const agent of placedAgents.value) {
    const p = layout.value[agent.name]
    const [x, y] = cellXY(p.c, p.r)
    if (x + CELL_W >= x0 - mx && x <= x0 + w2 + mx && y + CELL_H >= y0 - my && y <= y0 + h + my) {
      set.add(agent.name)
    }
  }
  // Info tiles cull on the same rule (ent#325) — a far-away tile renders a
  // light placeholder and fetches nothing, exactly like an agent tile.
  for (const w of placedWidgets.value) {
    const p = layout.value[w.key]
    if (!p) continue
    const [x, y] = cellXY(p.c, p.r)
    if (x + CELL_W >= x0 - mx && x <= x0 + w2 + mx && y + CELL_H >= y0 - my && y <= y0 + h + my) {
      set.add(w.key)
    }
  }
  if (draggingName.value) set.add(draggingName.value)
  return set
})

// --- drag state ---
const draggingName = ref(null)
const snappingName = ref(null)
const lockedName = ref(null)
const isDragging = computed(() => draggingName.value !== null)
const dragTransform = ref('')
const socketX = ref(0)
const socketY = ref(0)
const socketSwap = ref(false)
// Displaced-neighbor live preview: while hovering an occupied cell the
// neighbor slides to the dragged tile's origin cell; dragging away slides
// it back. A swap never disturbs a third tile.
const previewName = ref(null)

let home = null
let target = null
let startPX = 0
let startPY = 0
let originX = 0
let originY = 0
let curX = 0
let curY = 0
let lastX = 0
let tilt = 0
let rafId = 0
let lockTimer = null
let snapFallbackTimer = null
let dragPointerId = null // discriminate multi-touch: only this pointer drags

function cancelDrag() {
  draggingName.value = null
  previewName.value = null
  socketSwap.value = false
  dragTransform.value = ''
  dragPointerId = null
  home = null
  target = null
}

// --- org overlay (zones + reporting lines) — trinity-enterprise#305 ---
// All org state/handlers live in the composable; FleetGrid owns the canvas.
const {
  showZones,
  showLines,
  toggleZones,
  toggleLines,
  deptByAgent,
  zones,
  wireLayer,
  wireTiers,
  connectDraft,
  zoneSockets,
  hoverAgent,
  hoverEdge,
  connecting,
  connectTarget,
  dropZone,
  zoneDrag,
  onTileEnter,
  onTileLeave,
  onEdgeEnter,
  onEdgeLeave,
  startConnect,
  removeEdge,
  trackDropZone,
  commitDrop,
  startZoneDrag,
  zoneStyle,
  arrangeNow,
  tidyZones,
  newcomerOriginFor,
  newDeptOpen,
  newDeptName,
  newDeptError,
  assignMode,
  openNewDept,
  closeNewDept,
  confirmNewDept,
  assignModeClick,
  endAssignMode,
  removeMode,
  removeMembers,
  startRemoveMode,
  endRemoveMode,
  removeModeClick,
  orgToast,
  dismissToast,
  undoToast,
  cancelOrgDrags,
  destroy: destroyOrg,
} = useOrgOverlay({
  agents: unfilteredAgents,
  layout,
  canvasEl,
  vz,
  vtx,
  vty,
  draggingName,
  fitView,
})

// Sync immediately (setup, before first render) so the initial paint already
// has positioned tiles — newcomers with a department place beside their zone
// hull — then re-sync whenever the fleet roster changes.
syncLayoutFromAgents()
// Then ask the server for the user's record (ent#413). The first paint above
// used the per-user cache / legacy blob / default; when the record lands (or a
// 409 adoption replaces it later) the store bumps `layoutGeneration` and the
// reconcile re-runs over the adopted map. Nothing here blocks first paint.
gridStore.loadPreferences()
watch(
  () => gridStore.layoutGeneration,
  () => syncLayoutFromAgents()
)
watch(
  () => props.agents.map((a) => a.name).join('\n'),
  () => {
    syncLayoutFromAgents()
    // A drag's subject can vanish mid-gesture (deleted, or filtered out by a
    // roster refresh) — drop ALL in-flight gestures rather than leaving a
    // socket/highlight stuck or committing against a stale roster.
    if (draggingName.value && !props.agents.some((a) => a.name === draggingName.value)) {
      cancelDrag()
    }
    cancelOrgDrags()
  }
)

function tileStyle(name) {
  const style = { width: CELL_W + 'px', height: CELL_H + 'px' }
  if (name === draggingName.value) {
    style.transform = dragTransform.value
    return style
  }
  // Block move: member tiles follow the zone-header drag 1:1.
  const zd = zoneDrag.value
  if (zd && zd.memberSet.has(name)) {
    const p = layout.value[name]
    const [x, y] = cellXY(p.c, p.r)
    style.transform = `translate(${x + zd.dx}px,${y + zd.dy}px)`
    return style
  }
  if (name === previewName.value && home) {
    const [x, y] = cellXY(home.c, home.r)
    style.transform = `translate(${x}px,${y}px)`
    return style
  }
  const p = layout.value[name]
  const [x, y] = cellXY(p.c, p.r)
  style.transform = `translate(${x}px,${y}px)`
  const landing = arriving.value[name]
  if (landing) {
    style['--arrive-d'] = landing.delay + 'ms'
    // The landing is animated through two registered properties INSIDE the
    // transform: the standalone `scale` property would also scale the tile's
    // own translate, and it would fly in from the wrong place.
    if (landing.phase === 'landing' && !reducedMotion) {
      style.transform += ' translateY(var(--arrive-y)) scale(var(--arrive-s))'
    }
  }
  return style
}

// --- arrivals: a new agent lands on the grid ---
// One at a time, a beat apart, so a team is dealt onto the grid rather than
// popping in at once: a dashed socket marks the cell, the tile drops into it
// with the grid's own snap spring, a ring and a sheen mark the landing, and an
// accent edge with a "New" tag stays a few seconds. Reduced motion: the tile
// is simply there, with the edge and the tag.
const ARRIVE_STAGGER_MS = 150
const ARRIVE_LANDING_MS = 1500
const ARRIVE_FRESH_MS = 6500
const arriving = ref({})            // name -> { phase: 'landing' | 'fresh', delay }
const arriveTimers = new Set()
function later(fn, ms) {
  const t = setTimeout(() => {
    arriveTimers.delete(t)
    fn()
  }, ms)
  arriveTimers.add(t)
}
// The tag is read from across the room: it keeps its size when the grid is
// zoomed out to fit a large fleet.
const tagScale = computed(() => Math.min(2.4, Math.max(1, 0.9 / vz.value)).toFixed(2))
const landingSockets = computed(() =>
  reducedMotion ? [] : Object.entries(arriving.value)
    .filter(([name, a]) => a.phase === 'landing' && layout.value[name])
    .map(([name, a]) => {
      const [x, y] = cellXY(layout.value[name].c, layout.value[name].r)
      return { name, x, y, delay: a.delay }
    })
)
function inView(name) {
  const p = layout.value[name]
  const [x, y] = cellXY(p.c, p.r)
  const x0 = -vtx.value / vz.value
  const y0 = -vty.value / vz.value
  return x >= x0 && y >= y0 && x + CELL_W <= x0 + canvasW.value / vz.value && y + CELL_H <= y0 + canvasH.value / vz.value
}
function land(names) {
  const fresh = names.filter((n) => !arriving.value[n] && layout.value[n])
  if (!fresh.length) return
  // A landing nobody can see is no landing: bring the whole fleet into view.
  if (fresh.some((n) => !inView(n))) fitBoard()
  const next = { ...arriving.value }
  fresh.forEach((name, i) => {
    const delay = reducedMotion ? 0 : i * ARRIVE_STAGGER_MS
    next[name] = { phase: 'landing', delay }
    later(() => {
      if (arriving.value[name]) arriving.value = { ...arriving.value, [name]: { phase: 'fresh', delay } }
    }, delay + ARRIVE_LANDING_MS)
    later(() => {
      const { [name]: _gone, ...rest } = arriving.value
      arriving.value = rest
    }, delay + ARRIVE_LANDING_MS + ARRIVE_FRESH_MS)
  })
  arriving.value = next
}
// After the layout has a cell for them (the roster watch above runs first,
// and a mount with news already waiting needs the canvas measured).
watch(() => props.arrivals.join('\n'), () => nextTick(() => land(props.arrivals)))

function frame() {
  rafId = 0
  if (!draggingName.value) return
  const vx = curX - lastX
  lastX = curX
  const t = Math.max(-3, Math.min(3, vx * 0.3))
  tilt += (t - tilt) * 0.25
  if (reducedMotion) tilt = 0
  dragTransform.value =
    `translate(${curX}px,${curY}px) rotate(${tilt.toFixed(2)}deg)` +
    (reducedMotion ? '' : ' scale(1.03)')
}

function onTilePointerDown(e) {
  const el = e.target.closest('.gv-tile')
  if (!el || e.button > 0) return
  if (e.target.closest('.nodrag')) return
  if (draggingName.value) return // one drag at a time (second touch ignored)
  const name = el.dataset.agent
  if (!name || !layout.value[name]) return

  dragPointerId = e.pointerId
  draggingName.value = name
  snappingName.value = null
  lockedName.value = null
  el.setPointerCapture(e.pointerId)

  const p = layout.value[name]
  home = { c: p.c, r: p.r }
  target = { c: p.c, r: p.r }
  const [x, y] = cellXY(p.c, p.r)
  originX = x
  originY = y
  curX = x
  curY = y
  lastX = x
  tilt = 0
  startPX = e.clientX
  startPY = e.clientY
  dragTransform.value = `translate(${x}px,${y}px)`
  socketX.value = x
  socketY.value = y
  socketSwap.value = false
  e.stopPropagation()
  e.preventDefault()
}

function onTilePointerMove(e) {
  if (!draggingName.value || e.pointerId !== dragPointerId) return
  // Zoom-aware: screen deltas ÷ zoom so the tile follows the cursor 1:1.
  curX = originX + (e.clientX - startPX) / vz.value
  curY = originY + (e.clientY - startPY) / vz.value
  if (!rafId) rafId = requestAnimationFrame(frame)

  const cell = cellFromCenter(curX + CELL_W / 2, curY + CELL_H / 2)
  if (cell.c !== target.c || cell.r !== target.r) {
    target = cell
    const occ = occupantAt(layout.value, cell.c, cell.r, draggingName.value)
    previewName.value = occ
    socketSwap.value = !!occ
    const [sx, sy] = cellXY(cell.c, cell.r)
    socketX.value = sx
    socketY.value = sy
  }

  // Org overlay: highlight the department zone the tile would join on drop.
  trackDropZone(curX + CELL_W / 2, curY + CELL_H / 2, draggingName.value)
}

function onTilePointerUp(e) {
  if (!draggingName.value || e.pointerId !== dragPointerId) return
  const name = draggingName.value
  // A plain click (no movement) must not enter the snapping state — with an
  // unchanged transform no transition runs, so transitionend would never
  // clear it.
  const moved =
    target.c !== home.c ||
    target.r !== home.r ||
    Math.abs(curX - originX) > 0.5 ||
    Math.abs(curY - originY) > 0.5
  // Assign / remove mode: a plain click (no movement) on a tile adds it to,
  // or takes it out of, the department instead of being a no-op. A drag is
  // always only a move.
  if (!moved && (assignMode.value || removeMode.value)) {
    cancelDrag()
    orgModeClick(name)
    return
  }

  const dropCell = { c: target.c, r: target.r }
  const dropCX = curX + CELL_W / 2
  const dropCY = curY + CELL_H / 2

  cancelDrag()
  gridStore.moveTile(name, dropCell.c, dropCell.r)

  // Org overlay: dropping inside another department's writable zone assigns
  // it (re-validated at drop inside commitDrop; undo toast on success).
  commitDrop(name, dropCX, dropCY)

  // Overshoot spring into the cell, then a one-shot lock-ring pulse.
  if (moved && !reducedMotion) {
    snappingName.value = name
    // Safety: if the transform transition is skipped (already at rest),
    // clear the snapping state anyway.
    clearTimeout(snapFallbackTimer)
    snapFallbackTimer = setTimeout(() => {
      if (snappingName.value === name) snappingName.value = null
    }, 700)
  }
}

function onTileTransitionEnd(name, e) {
  if (e.propertyName !== 'transform' || snappingName.value !== name) return
  snappingName.value = null
  if (!reducedMotion) {
    lockedName.value = name
    clearTimeout(lockTimer)
    lockTimer = setTimeout(() => {
      lockedName.value = null
    }, 500)
  }
}

function orgModeClick(name) {
  if (assignMode.value) assignModeClick(name)
  else if (removeMode.value) removeModeClick(name)
}

// Keyboard reorder: arrows move a focused tile into free cells; moving
// through a neighbor swaps.
function onTileKeydown(e) {
  const el = e.target.closest('.gv-tile')
  if (!el || e.target.closest('.nodrag')) return
  const name = el.dataset.agent
  const p = layout.value[name]
  if (!p) return
  // Assign / remove mode: Enter or Space on a focused tile is the click.
  if ((e.key === 'Enter' || e.key === ' ') && (assignMode.value || removeMode.value)) {
    e.preventDefault()
    orgModeClick(name)
    return
  }
  let { c, r } = p
  if (e.key === 'ArrowLeft') c -= 1
  else if (e.key === 'ArrowRight') c += 1
  else if (e.key === 'ArrowUp') r -= 1
  else if (e.key === 'ArrowDown') r += 1
  else return
  e.preventDefault()
  if (Math.abs(c) > COORD_LIMIT || Math.abs(r) > COORD_LIMIT) return
  gridStore.moveTile(name, c, r)
  if (!reducedMotion) {
    lockedName.value = name
    clearTimeout(lockTimer)
    lockTimer = setTimeout(() => {
      lockedName.value = null
    }, 500)
  }
}

// --- free-cell shading while dragging ---
const cellMarks = computed(() => {
  if (!isDragging.value) return []
  const vw = canvasW.value
  const vh = canvasH.value
  const x0 = -vtx.value / vz.value
  const y0 = -vty.value / vz.value
  const c0 = Math.floor(x0 / (CELL_W + GAP_X)) - 1
  const c1 = Math.ceil((x0 + vw / vz.value) / (CELL_W + GAP_X)) + 1
  const r0 = Math.floor(y0 / (CELL_H + GAP_Y)) - 1
  const r1 = Math.ceil((y0 + vh / vz.value) / (CELL_H + GAP_Y)) + 1
  if ((c1 - c0) * (r1 - r0) > 600) return [] // zoomed way out — skip shading
  const marks = []
  for (let r = r0; r <= r1; r++) {
    for (let c = c0; c <= c1; c++) {
      const [x, y] = cellXY(c, r)
      marks.push({ key: `${c},${r}`, x, y })
    }
  }
  return marks
})

// --- canvas pan ---
const isPanning = ref(false)
let panPointerId = null
let panSX = 0
let panSY = 0
let panTX = 0
let panTY = 0

function onCanvasPointerDown(e) {
  // The Tiles control is chrome, not canvas. Without this bail the pointerdown
  // starts a pan and `setPointerCapture` retargets the resulting click at the
  // canvas, so the button's own @click never fires and the menu cannot be
  // opened at all — every other control in this cluster is already listed
  // below, and ent#325 shipped without adding its own.
  const inTilesCtl = !!e.target.closest('.gv-tilesctl')
  // A pointer-down anywhere else dismisses the open menu, the way a menu
  // should; the menu body itself stops propagation, so its own clicks are safe.
  if (tilesMenuOpen.value && !inTilesCtl) tilesMenuOpen.value = false
  if (
    inTilesCtl ||
    e.target.closest('.gv-tile') ||
    e.target.closest('.gv-zoomctl') ||
    e.target.closest('.gv-legend') ||
    e.target.closest('.gv-orgctl') ||
    e.target.closest('.gv-wire-hit') ||
    e.target.closest('.gv-newdept') ||
    e.target.closest('.gv-assignbanner') ||
    e.target.closest('.gv-emptyzones') ||
    e.target.closest('.gv-orgtoast')
  ) return
  if (e.button > 0) return
  // A second touch during a tile drag must not start a pan (multi-touch).
  if (isPanning.value || draggingName.value) return
  // A press on the canvas is a pan, never the start of a browser drag. If any
  // canvas text is selected (a zone stat, the legend, a label after a
  // double-click) the browser would otherwise start a native drag of that
  // selection on the next press-and-move: a no-drop cursor, a pointercancel,
  // and the pan dies. Drop the selection first, and refuse native drags below.
  const sel = window.getSelection?.()
  if (sel && !sel.isCollapsed) sel.removeAllRanges()
  isPanning.value = true
  panPointerId = e.pointerId
  canvasEl.value.setPointerCapture(e.pointerId)
  panSX = e.clientX
  panSY = e.clientY
  panTX = vtx.value
  panTY = vty.value
}

// Nothing on the canvas is meant to be dragged by the browser: tiles and
// zones move through their own pointer handlers. Images and links inside a
// tile, and selected text, would otherwise start a native drag. Text inside a
// field (rename input) keeps its own drag.
function onCanvasDragStart(e) {
  const el = e.target?.nodeType === 1 ? e.target : e.target?.parentElement
  if (el?.closest('input, textarea, [contenteditable="true"]')) return
  e.preventDefault()
}

function onCanvasPointerMove(e) {
  if (!isPanning.value || e.pointerId !== panPointerId) return
  viewTouched = true
  vtx.value = panTX + (e.clientX - panSX)
  vty.value = panTY + (e.clientY - panSY)
}

function endPan(e) {
  if (e && e.pointerId !== panPointerId) return
  isPanning.value = false
  panPointerId = null
}

// --- shared 1s tick for the tiles' live timers ---
const now = ref(Date.now())
let tickTimer = null

// --- public surface for the Dashboard header controls ---
function tidyUp() {
  // Zone-aware when zones are visible: compact each department in place;
  // classic global compact otherwise.
  if (!tidyZones()) gridStore.tidy()
  nextTick(fitView)
}

// Esc backs out of the open popover / org mode, innermost first.
function onOrgKeydown(e) {
  if (e.key !== 'Escape') return
  if (tilesMenuOpen.value) tilesMenuOpen.value = false
  else if (newDeptOpen.value) closeNewDept()
  else if (assignMode.value) endAssignMode()
  else if (removeMode.value) endRemoveMode()
}

function resetToDefault() {
  const names = props.agents.map((a) => a.name)
  const systemNames = new Set(props.agents.filter((a) => a.is_system).map((a) => a.name))
  gridStore.resetLayout(names, systemNames)
  // `resetLayout` rebuilds the AGENT default layout only, so re-run the
  // reconcile to seed enabled tiles back into the band above it (ent#325) —
  // otherwise "Reset layout" silently removes every info tile until the next
  // roster change happens to trigger a sync.
  syncLayoutFromAgents()
  nextTick(fitView)
}

function refresh() {
  gridStore.forceRefresh([...visibleNames.value])
}

// trinity-enterprise#1453: "Arrange as org chart" — the org chart for the
// current agents and this canvas, saved as the person's layout (a gesture,
// like Tidy up), then framed as on first load.
function arrangeOrgChart() {
  const roster = unfilteredAgents.value
  const w = canvasW.value
  const h = canvasH.value
  const obstacles = overlayObstacles(w, h)
  gridStore.applyLayout(orgChartBoard(roster, gridStore.activeWidgetKeys, orgMeta(roster), coreAgentOrder(firstRunStore.coreAgents), w, h, { obstacles }))
  nextTick(() => {
    if (!w || !h) return fitView()
    const f = firstLoadView(layout.value, roster, w, h, { obstacles })
    vz.value = f.z
    vtx.value = f.tx
    vty.value = f.ty
  })
}

defineExpose({ tidyUp, resetToDefault, refresh, fitView, arrangeOrgChart })

// --- lifecycle ---
let resizeObserver = null

function measureCanvas() {
  if (!canvasEl.value) return
  canvasW.value = canvasEl.value.clientWidth
  canvasH.value = canvasEl.value.clientHeight
  // ent#1416: an automatic fresh-install board is reshaped for the new canvas
  // (one row of info tiles, or two to a row) until the person moves the view.
  const reshape = gridStore.layoutIsAuto && !viewTouched && firstRunStore.freshInstall === true &&
    (boardCanvas.w !== canvasW.value || boardCanvas.h !== canvasH.value)
  if (!viewTouched) {
    boardCanvas.w = canvasW.value
    boardCanvas.h = canvasH.value
  }
  if (reshape) syncLayoutFromAgents()
  fitIfAutomatic()
}

// ent#1416: the canvas overlays the first view keeps clear of, measured where
// they are drawn; their CSS positions where nothing can be measured yet.
// (`OVERLAY_SELECTORS` is declared above `arrangeFirstLoad`: setup's own sync
// reaches this on a remount.)
function overlayObstacles(vw, vh) {
  const el = canvasEl.value
  const box = el?.getBoundingClientRect?.()
  const measured = []
  for (const q of OVERLAY_SELECTORS) {
    const r = el?.querySelector(q)?.getBoundingClientRect?.()
    if (box && r && r.width > 0 && r.height > 0) measured.push({ x: r.left - box.left, y: r.top - box.top, w: r.width, h: r.height })
  }
  return measured.length === OVERLAY_SELECTORS.length ? measured : firstViewObstacles(vw, vh, { phone: phone.value })
}

// trinity-enterprise#1416: an automatic board stays fitted to the window — as
// agents arrive, and when the assistant panel opens or closes — until the
// person pans or zooms. A saved layout is never re-fitted here.
function fitIfAutomatic() {
  if (!gridStore.layoutIsAuto || viewTouched || !canvasW.value || !canvasH.value) return
  // The whole board, placed from the top-left, clear of the canvas controls;
  // on the org chart (ent#1453) the person's agents, the info tiles a scroll below.
  const f = firstLoadView(layout.value, unfilteredAgents.value, canvasW.value, canvasH.value, { obstacles: overlayObstacles(canvasW.value, canvasH.value) })
  vz.value = f.z
  vtx.value = f.tx
  vty.value = f.ty
}
watch(() => gridStore.layout, () => nextTick(fitIfAutomatic))
// The automatic board's own fit while it applies, otherwise the whole board.
function fitBoard() {
  if (gridStore.layoutIsAuto && !viewTouched) fitIfAutomatic()
  else fitView()
}

onMounted(() => {
  gridStore.startPolling()
  firstRunStore.fetchState()   // ent#1416: fresh install or not (no-op once read)
  measureCanvas()
  resizeObserver = new ResizeObserver(() => measureCanvas())
  resizeObserver.observe(canvasEl.value)
  // Wheel needs passive:false to preventDefault page scroll.
  canvasEl.value.addEventListener('wheel', onWheel, { passive: false })
  window.addEventListener('keydown', onOrgKeydown)
  phoneQuery?.addEventListener?.('change', onPhoneChange)
  // A debounced layout write must survive the tab going away (ent#413). Its
  // own listener, not the store's visibility poll hook, which `stopPolling`
  // tears down.
  window.addEventListener('pagehide', onPageHide)
  tickTimer = setInterval(() => {
    if (!document.hidden) now.value = Date.now()
  }, 1000)
  nextTick(() => {
    fitBoard()
    land(props.arrivals)
  })
})

function onPageHide() {
  gridStore.flushPending()
}

onBeforeUnmount(() => {
  arriveTimers.forEach(clearTimeout)
  gridStore.stopPolling()
  window.removeEventListener('pagehide', onPageHide)
  gridStore.flushPending({ keepalive: false }) // mode switch: the page stays
  if (resizeObserver) resizeObserver.disconnect()
  if (canvasEl.value) canvasEl.value.removeEventListener('wheel', onWheel)
  clearInterval(tickTimer)
  clearTimeout(lockTimer)
  clearTimeout(snapFallbackTimer)
  if (rafId) cancelAnimationFrame(rafId)
  window.removeEventListener('keydown', onOrgKeydown)
  phoneQuery?.removeEventListener?.('change', onPhoneChange)
  destroyOrg()
})
</script>

<style scoped>
/*
 * Grid-view design tokens (--gv-*) from the trinity-enterprise#47 design of
 * record, mapped onto the app's Tailwind palette. Defined once here; the
 * AgentTile children inherit them through the CSS custom-property cascade.
 */
.fleet-canvas {
  --gv-text: #111827;
  --gv-muted: #6b7280;
  --gv-faint: #9ca3af;
  --gv-ghost: #d1d5db;
  --gv-border: #e5e7eb;
  --gv-border-soft: rgba(229, 231, 235, 0.6);
  --gv-panel: #ffffff;
  --gv-tile: rgba(255, 255, 255, 0.9);
  --gv-seg-bg: #f9fafb;
  --gv-bar-track: #e5e7eb;
  --gv-blue: #2563eb;
  --gv-green: #22c55e;
  --gv-green-text: #16a34a;
  --gv-yellow: #eab308;
  --gv-yellow-text: #a16207;
  --gv-red: #ef4444;
  --gv-red-text: #dc2626;
  --gv-dot-active: #10b981;
  --gv-btn-bg: #eff6ff;
  --gv-btn-bg-hover: #dbeafe;
  --gv-btn-text: #1d4ed8;
  --gv-btn-border: #bfdbfe;
  --gv-badge-warn-bg: #fef9c3;
  --gv-badge-warn-tx: #a16207;
  --gv-badge-fail-bg: #fee2e2;
  --gv-badge-fail-tx: #b91c1c;
  --gv-badge-sys-bg: #f3e8ff;
  --gv-badge-sys-tx: #7e22ce;
  /* ent#139 skill-runner class: teal, distinct from system purple */
  --gv-badge-runner-bg: #ccfbf1;
  --gv-badge-runner-tx: #0f766e;
  --gv-ring-runner: #2dd4bf;
  --gv-sys-tile: rgba(250, 245, 255, 0.9);
  --gv-sys-border: #e9d5ff;
  --gv-sys-btn-bg: #faf5ff;
  --gv-sys-btn-tx: #7e22ce;
  --gv-sys-btn-bd: #e9d5ff;
  --gv-bk-sched: #6366f1;
  --gv-bk-man: #14b8a6;
  --gv-bk-ext: #ec4899;
  /* ent#96 — the rest of the #1107 trigger vocabulary. AgentTile collapses the
     ten buckets to three because a 60px sparkline cannot carry ten; the fleet
     executions tile stacks all ten, so each needs its own hue in BOTH themes
     (gridTokens.spec.js). Named for the bucket, not the hue, so a palette
     change is one edit here rather than a rename across every consumer. */
  --gv-bk-mcp: #0ea5e9;
  --gv-bk-public: #f59e0b;
  --gv-bk-loops: #8b5cf6;
  --gv-bk-reminders: #d946ef;
  --gv-bk-a2a: #0891b2;
  --gv-bk-voice: #f97316;
  --gv-bk-other: #94a3b8;
  --gv-dots: rgba(17, 24, 39, 0.12);
  /* ent#325 info-tile chassis. Defined in BOTH blocks: a token defined in one
     theme only is the same bug the tiles shipped with — a live fallback that
     never flips. --gv-radius matches .gv-tile's 12px so the inner surface and
     the chassis share a corner. */
  --gv-radius: 12px;
  --gv-peg-bg: #111827;
  --gv-peg-fg: #f9fafb;
  --gv-danger-border: rgba(220, 38, 38, 0.35);
  --gv-skel: rgba(17, 24, 39, 0.07);
  /* Layered depth: top-edge highlight (glass lip) + tight contact shadow +
     mid key shadow + soft ambient falloff. */
  --gv-tile-sheen: linear-gradient(180deg, rgba(255, 255, 255, 0.6), rgba(255, 255, 255, 0) 55%);
  --gv-tile-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.8),
    0 1px 2px rgba(23, 24, 28, 0.08),
    0 5px 10px -3px rgba(23, 24, 28, 0.12),
    0 18px 36px -14px rgba(23, 24, 28, 0.22);
  --gv-tile-shadow-hover:
    inset 0 1px 0 rgba(255, 255, 255, 0.8),
    0 2px 4px rgba(23, 24, 28, 0.1),
    0 10px 18px -4px rgba(23, 24, 28, 0.16),
    0 26px 48px -16px rgba(23, 24, 28, 0.28);
  --gv-drag-shadow: 0 24px 48px -12px rgba(23, 24, 28, 0.35);

  position: relative;
  width: 100%;
  height: 100%;
  overflow: hidden;
  background-color: #f9fafb;
  background-image: radial-gradient(circle, var(--gv-dots) 1px, transparent 1px);
  cursor: grab;
  touch-action: none;
}

:root.dark .fleet-canvas {
  --gv-text: #f9fafb;
  --gv-muted: #9ca3af;
  /* #1922: dark ink ladder — gray-500 is the floor (disabled/decoration only).
     Both of these carry READABLE text (--gv-faint: the zoom readout, the
     far-tile placeholder and the empty stat line; --gv-ghost: the repo label
     and the dimmed half of a stat), so neither may sit below tertiary.
     They collapse onto gray-400 with --gv-muted because the dark ladder has
     exactly ONE legal step for tertiary text — there is no darker ink left to
     spend. Re-separating them needs weight or size, not a darker gray; that is
     a design call for #1430, not a color sweep. The light block keeps all three
     distinct (it has headroom below tertiary). */
  --gv-faint: #9ca3af;
  --gv-ghost: #9ca3af;
  --gv-border: #374151;
  --gv-border-soft: rgba(55, 65, 81, 0.5);
  --gv-panel: #1f2937;
  --gv-tile: rgba(31, 41, 55, 0.9);
  --gv-seg-bg: #374151;
  --gv-bar-track: #374151;
  --gv-blue: #3b82f6;
  --gv-green: #22c55e;
  --gv-green-text: #4ade80;
  --gv-yellow: #eab308;
  --gv-yellow-text: #facc15;
  --gv-red: #ef4444;
  --gv-red-text: #f87171;
  --gv-dot-active: #10b981;
  --gv-btn-bg: rgba(30, 58, 138, 0.3);
  --gv-btn-bg-hover: rgba(30, 58, 138, 0.5);
  --gv-btn-text: #93c5fd;
  --gv-btn-border: #1d4ed8;
  --gv-badge-warn-bg: rgba(113, 63, 18, 0.5);
  --gv-badge-warn-tx: #fde047;
  --gv-badge-fail-bg: rgba(127, 29, 29, 0.5);
  --gv-badge-fail-tx: #fca5a5;
  --gv-badge-sys-bg: rgba(88, 28, 135, 0.5);
  --gv-badge-sys-tx: #d8b4fe;
  --gv-badge-runner-bg: rgba(19, 78, 74, 0.55);
  --gv-badge-runner-tx: #5eead4;
  --gv-ring-runner: #0d9488;
  --gv-sys-tile: rgba(88, 28, 135, 0.3);
  --gv-sys-border: rgba(126, 34, 206, 0.5);
  --gv-sys-btn-bg: rgba(88, 28, 135, 0.3);
  --gv-sys-btn-tx: #d8b4fe;
  --gv-sys-btn-bd: #7e22ce;
  --gv-bk-sched: #818cf8;
  --gv-bk-man: #2dd4bf;
  --gv-bk-ext: #f472b6;
  /* ent#96 — dark half of the trigger vocabulary, lifted for contrast against
     the dark card exactly as the three above are. */
  --gv-bk-mcp: #38bdf8;
  --gv-bk-public: #fbbf24;
  --gv-bk-loops: #a78bfa;
  --gv-bk-reminders: #e879f9;
  --gv-bk-a2a: #22d3ee;
  --gv-bk-voice: #fb923c;
  --gv-bk-other: #cbd5e1;
  --gv-dots: rgba(249, 250, 251, 0.08);
  /* ent#325 info-tile chassis — dark half. The peg inverts (light chip on the
     dark card) so it reads as a raised marker in both themes rather than
     disappearing into the tile. */
  --gv-radius: 12px;
  --gv-peg-bg: #f9fafb;
  --gv-peg-fg: #111827;
  --gv-danger-border: rgba(248, 113, 113, 0.45);
  --gv-skel: rgba(249, 250, 251, 0.10);
  --gv-drag-shadow: 0 28px 56px -12px rgba(0, 0, 0, 0.75);
  --gv-tile-sheen: linear-gradient(180deg, rgba(255, 255, 255, 0.05), rgba(255, 255, 255, 0) 55%);
  --gv-tile-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.08),
    0 1px 2px rgba(0, 0, 0, 0.45),
    0 6px 12px -4px rgba(0, 0, 0, 0.5),
    0 22px 44px -18px rgba(0, 0, 0, 0.75);
  --gv-tile-shadow-hover:
    inset 0 1px 0 rgba(255, 255, 255, 0.1),
    0 2px 4px rgba(0, 0, 0, 0.5),
    0 12px 20px -6px rgba(0, 0, 0, 0.55),
    0 30px 56px -18px rgba(0, 0, 0, 0.8);

  background-color: #111827;
}

.fleet-canvas.panning {
  cursor: grabbing;
  /* A pan that sweeps across zone headers and tiles must not select text. */
  user-select: none;
  -webkit-user-select: none;
}

.gv-world {
  position: absolute;
  top: 0;
  left: 0;
  transform-origin: 0 0;
}

.gv-grid {
  position: relative;
  width: 0;
  height: 0;
}

/* --- tiles (chrome + drag physics; content lives in AgentTile) --- */
.gv-tile {
  position: absolute;
  top: 0;
  left: 0;
  background-color: var(--gv-tile);
  background-image: var(--gv-tile-sheen);
  border: 1px solid var(--gv-border-soft);
  border-radius: 12px;
  box-shadow: var(--gv-tile-shadow);
  backdrop-filter: blur(4px);
  cursor: grab;
  touch-action: none;
  will-change: transform;
  transition: transform 0.28s cubic-bezier(0.3, 0.7, 0.25, 1), box-shadow 0.2s ease, border-color 0.2s ease;
  z-index: 2;
}
.gv-tile:hover {
  box-shadow: var(--gv-tile-shadow-hover);
}
.gv-tile:focus-visible {
  outline: 2px solid var(--gv-blue);
  outline-offset: 2px;
}
.gv-tile.dragging {
  transition: box-shadow 0.2s ease, border-color 0.2s ease;
  box-shadow: var(--gv-drag-shadow);
  border-color: color-mix(in srgb, var(--gv-blue) 50%, var(--gv-border));
  cursor: grabbing;
  z-index: 20;
}
.gv-tile.snapping {
  transition: transform 0.42s cubic-bezier(0.22, 1.35, 0.32, 1), box-shadow 0.35s ease, border-color 0.35s ease;
  z-index: 10;
}
.gv-tile.locked {
  animation: gv-lockring 0.45s ease-out;
}
@keyframes gv-lockring {
  0% { box-shadow: 0 0 0 0 color-mix(in srgb, var(--gv-blue) 45%, transparent), var(--gv-tile-shadow); }
  100% { box-shadow: 0 0 0 12px transparent, var(--gv-tile-shadow); }
}
.gv-tile.system {
  background-color: var(--gv-sys-tile);
  border-color: var(--gv-sys-border);
}

/* Far-from-viewport placeholder: keeps the constellation shape visible
   without mounting the full tile or triggering hydration. */
.gv-tile-far {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 13px;
  font-weight: 600;
  color: var(--gv-faint);
}

/* --- drag aids --- */
.gv-cellmark {
  position: absolute;
  border-radius: 12px;
  background: color-mix(in srgb, var(--gv-text) 4%, transparent);
  pointer-events: none;
  opacity: 0;
  transition: opacity 0.25s ease;
}
.gv-grid.showcells .gv-cellmark {
  opacity: 1;
}

.gv-socket {
  position: absolute;
  border-radius: 12px;
  border: 1.5px solid color-mix(in srgb, var(--gv-blue) 60%, transparent);
  background: color-mix(in srgb, var(--gv-blue) 8%, transparent);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.15s ease;
  z-index: 1;
}
.gv-socket.show {
  opacity: 1;
}
.gv-socket.swap {
  border-style: dashed;
}
.gv-socket::after {
  content: '';
  position: absolute;
  inset: -5px;
  border-radius: 16px;
  border: 1px solid color-mix(in srgb, var(--gv-blue) 25%, transparent);
}

/* --- zoom controls + readout --- */
.gv-zoomctl {
  position: absolute;
  left: 14px;
  bottom: 14px;
  z-index: 30;
  display: flex;
  flex-direction: column;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  border-radius: 8px;
  overflow: hidden;
  box-shadow: 0 2px 6px rgba(0, 0, 0, 0.12);
}
.gv-zoomctl button {
  width: 28px;
  height: 28px;
  border: 0;
  background: transparent;
  color: var(--gv-muted);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
}
.gv-zoomctl button + button {
  border-top: 1px solid var(--gv-border);
}
.gv-zoomctl button:hover {
  background: var(--gv-btn-bg);
  color: var(--gv-btn-text);
}
.gv-zoomctl button:focus-visible {
  outline: 2px solid var(--gv-blue);
  outline-offset: -2px;
}
.gv-zoomctl svg {
  width: 14px;
  height: 14px;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.gv-zoomlvl {
  position: absolute;
  left: 50px;
  bottom: 18px;
  z-index: 30;
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-size: 10.5px;
  color: var(--gv-faint);
  background: color-mix(in srgb, var(--gv-panel) 80%, transparent);
  border-radius: 5px;
  padding: 2px 7px;
}

/* --- legend --- */
.gv-legend {
  position: absolute;
  right: 84px; /* clear of the floating help-chat button */
  bottom: 14px;
  z-index: 30;
  display: flex;
  align-items: center;
  gap: 12px;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  border-radius: 8px;
  padding: 6px 12px;
  box-shadow: 0 2px 6px rgba(0, 0, 0, 0.12);
  font-size: 10.5px;
  color: var(--gv-muted);
}
.gv-legend span {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
}
.gv-legend i {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  display: inline-block;
}
.gv-legend i.ls { background: var(--gv-bk-sched); }
.gv-legend i.lm { background: var(--gv-bk-man); }
.gv-legend i.le { background: var(--gv-bk-ext); }

/* --- the corner on a phone --- */
/* Below 768 px the bottom-left of the screen holds the app's own corner
   element (the assistant's button, or the getting-started steps), which lay
   over "Zoom out" and "Fit view". The zoom controls go top-left with the
   readout under them, and the legend takes a row of its own above the corner,
   wrapping where it does not fit (it was cut off at the left edge). From
   768 px up nothing here applies. The positions (`--phone-*`) are
   `PHONE_CORNER` in utils/gridOrg.js, set on the root by the component with
   the class, so the first view is fitted around the same numbers. They are
   not `--gv-*`: that namespace is the theme cascade, defined in both theme
   blocks above; these are places, the same in both themes. */
.fleet-canvas.gv-phone .gv-zoomctl {
  left: var(--phone-inset);
  top: var(--phone-zoom-top);
  bottom: auto;
}
.fleet-canvas.gv-phone .gv-zoomlvl {
  left: var(--phone-inset);
  top: var(--phone-zoomlvl-top);
  bottom: auto;
}
.fleet-canvas.gv-phone .gv-legend {
  left: var(--phone-inset);
  right: auto;
  bottom: var(--phone-legend-bottom);
  max-width: calc(100% - 2 * var(--phone-inset));
  flex-wrap: wrap;
  row-gap: var(--phone-legend-row-gap);
}

/* --- org overlay: zones, reporting wires, connect handle (ent#305) --- */
/* Department palette slots (stable hash → slot, gridOrg.deptSlot). Values are
   Tailwind ramp constants per the design system: light theme 600 solids,
   dark theme 400 solids. Swap to the semantic token layer when the accent
   families land in tailwind.config.js. */
.fleet-canvas {
  --gv-wire: #64748b;
  --gv-dept-0: #7c3aed; /* violet-600 */
  --gv-dept-1: #db2777; /* pink-600 */
  --gv-dept-2: #0d9488; /* teal-600 */
  --gv-dept-3: #0891b2; /* cyan-600 */
  --gv-dept-4: #c026d3; /* fuchsia-600 */
  --gv-dept-5: #65a30d; /* lime-600 */
  --gv-dept-6: #0284c7; /* sky-600 */
  --gv-dept-7: #e11d48; /* rose-600 */
}
:root.dark .fleet-canvas {
  --gv-wire: #8b96a8;
  --gv-dept-0: #a78bfa; /* violet-400 */
  --gv-dept-1: #f472b6; /* pink-400 */
  --gv-dept-2: #2dd4bf; /* teal-400 */
  --gv-dept-3: #22d3ee; /* cyan-400 */
  --gv-dept-4: #e879f9; /* fuchsia-400 */
  --gv-dept-5: #a3e635; /* lime-400 */
  --gv-dept-6: #38bdf8; /* sky-400 */
  --gv-dept-7: #fb7185; /* rose-400 */
}

.gv-zone {
  position: absolute;
  z-index: 0;
  border: 1px solid color-mix(in srgb, var(--zc) 32%, transparent);
  background: color-mix(in srgb, var(--zc) 5%, transparent);
  border-radius: 16px;
  pointer-events: none;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.gv-zone.hot {
  border-color: color-mix(in srgb, var(--zc) 75%, transparent);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--zc) 15%, transparent);
}
.gv-zone.readonly {
  border-style: dashed;
}
/* Header band must fit the 34px top overhang (chrome budget in gridOrg.js).
   It is also the block-move grab handle — the only pointer-active part of
   the zone (the frame itself stays pointer-transparent for canvas pan). */
.gv-zonehead {
  display: flex;
  align-items: baseline;
  gap: 9px;
  padding: 7px 14px 0;
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-size: 10.5px;
  line-height: 1.4;
  letter-spacing: 0.13em;
  font-weight: 700;
  color: var(--zc);
  white-space: nowrap;
  pointer-events: auto;
  cursor: grab;
  user-select: none;
  -webkit-user-select: none;
  touch-action: none;
}
.gv-zone.blockdragging {
  transition: none;
  border-color: color-mix(in srgb, var(--zc) 60%, transparent);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--zc) 12%, transparent);
}
.gv-zone.blockdragging .gv-zonehead {
  cursor: grabbing;
}
.gv-zone.invalid {
  border-color: color-mix(in srgb, var(--gv-red) 70%, transparent);
  background: color-mix(in srgb, var(--gv-red) 6%, transparent);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--gv-red) 12%, transparent);
}
/* Member tiles follow the block drag 1:1 — no transform transition while
   moving; the transition returns on drop for the snap/spring-back. */
.gv-tile.blockdrag {
  transition: box-shadow 0.2s ease, border-color 0.2s ease;
  z-index: 15;
}
.gv-socket.invalid {
  border-color: color-mix(in srgb, var(--gv-red) 60%, transparent);
  background: color-mix(in srgb, var(--gv-red) 8%, transparent);
}
.gv-zonehead .zname {
  text-transform: uppercase;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.gv-zonehead .zstat {
  flex: none;
  font-weight: 400;
  letter-spacing: 0.02em;
  color: var(--gv-muted);
}
/* "Remove agents" (#5325): always rendered on a department's header, so the
   band never changes size; the org toolbar's button recipe, at the header's
   scale. Action ink at rest, not --gv-muted: muted ink on the zone's tint is
   below AA for text this small (measured 4.35:1 in light). */
.gv-zonehead .zact {
  flex: none;
  position: relative;
  margin-left: auto;
  border: 1px solid transparent;
  background: transparent;
  color: var(--gv-btn-text);
  font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0;
  line-height: 1.3;
  padding: 2px 8px;
  border-radius: 6px;
  cursor: pointer;
}
/* Its label sits on the header's baseline; the hit area reaches 24px tall
   at 100% zoom without making the pill or the band any bigger. */
.gv-zonehead .zact::before {
  content: '';
  position: absolute;
  inset: -3px 0;
}
.gv-zonehead .zact:hover,
.gv-zonehead .zact.on {
  background: var(--gv-btn-bg-hover);
}
.gv-zonehead .zact:focus-visible {
  outline: 2px solid var(--gv-blue);
  outline-offset: 1px;
}
/* Remove mode: the tiles a click would not touch step back; a member shows
   what a click does. Opacity and outline only — nothing moves. */
.gv-tile.outside {
  opacity: 0.45;
}
.gv-tile.removable {
  cursor: pointer;
}
/* Full-strength red: this outline is also the tile's focus ring in this
   mode, so it must hold 3:1 against the canvas (at 65% it measured 2.4:1). */
.gv-tile.removable:hover,
.gv-tile.removable:focus-visible {
  outline: 2px dashed var(--gv-red);
  outline-offset: 3px;
}

.gv-wires {
  position: absolute;
  z-index: 1;
  pointer-events: none;
  overflow: visible;
}
.gv-wire-line {
  fill: none;
  stroke: var(--gv-wire);
  stroke-width: 1.5;
  stroke-linejoin: round;
  stroke-linecap: round;
}
.gv-wire-ah {
  fill: var(--gv-wire);
  stroke: none;
}
/* Opacity lives on the tier group, not on each path, so overlapping segments
   of one tier composite once (gridOrg.paintTiers). */
.gv-wire-tier {
  opacity: 0.55;
}
.gv-wire-tier.hot {
  opacity: 0.95;
}
.gv-wire-tier.hot .gv-wire-line {
  stroke-width: 2;
}
.gv-wire-tier.dim {
  opacity: 0.12;
}
.gv-wire-hit {
  fill: none;
  stroke: transparent;
  stroke-width: 14;
  pointer-events: stroke;
  cursor: pointer;
}
.gv-wire-line.adding {
  stroke: var(--gv-blue);
  stroke-dasharray: 5 4;
  opacity: 0.95;
}
.gv-wire-ah.adding {
  fill: var(--gv-blue);
  opacity: 0.95;
}

/* Bottom connector — reporting lines are drawn vertically (org-chart:
   manager above, report below), so the port sits at bottom-center. */
.gv-handle {
  position: absolute;
  bottom: -7px;
  left: 50%;
  margin-left: -7px;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: var(--gv-blue);
  border: 2px solid var(--gv-panel);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--gv-blue) 25%, transparent);
  opacity: 0;
  cursor: crosshair;
  transition: opacity 0.15s ease;
  z-index: 5;
  touch-action: none;
}
.gv-tile:hover .gv-handle,
.gv-handle:hover {
  opacity: 1;
}

.gv-tile.linktarget {
  border-color: color-mix(in srgb, var(--gv-blue) 70%, var(--gv-border));
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--gv-blue) 20%, transparent), var(--gv-tile-shadow);
}

/* --- info tiles: Tiles menu + widget chassis (ent#325) --- */
/* Sits directly under the org cluster, sharing its chrome, so the header
   ladder gains no fifth top-level button. */
.gv-tilesctl {
  position: absolute;
  top: 58px;
  right: 16px;
  z-index: 30;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
}
.gv-tilesctl > button {
  border: 0;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  color: var(--gv-muted);
  font: inherit;
  font-size: 12px;
  padding: 5px 10px;
  border-radius: 8px;
  cursor: pointer;
  box-shadow: var(--gv-tile-shadow, 0 1px 2px rgba(0, 0, 0, 0.08));
}
.gv-tilesctl > button:hover,
.gv-tilesctl > button.on {
  background: var(--gv-btn-bg-hover);
  /* --gv-btn-text, not --gv-fg: the latter is defined in NEITHER theme block,
     so it resolved to guaranteed-invalid and the colour silently fell back to
     whatever the page happened to inherit. This is the sibling .gv-orgctl
     button's own token, which is what this control is styled after. */
  color: var(--gv-btn-text);
}
.gv-tilesmenu {
  min-width: 190px;
  padding: 8px;
  border-radius: 10px;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.14);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.gv-tilesmenu label {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 6px;
  border-radius: 6px;
  font-size: 12px;
  color: var(--gv-text);
  cursor: pointer;
}
.gv-tilesmenu label:hover {
  background: var(--gv-btn-bg-hover);
}
.gv-tilesmenu .empty {
  margin: 0;
  padding: 6px;
  font-size: 12px;
  color: var(--gv-muted);
}
.gv-tilesmenu .reset {
  margin-top: 4px;
  border: 0;
  /* --gv-border, not --gv-tile-border: the latter is another name ent#325's
     token sweep renamed away and left live here, so this separator drew at a
     permanently-live `rgba(0,0,0,.08)` — black at 8% on the dark panel, i.e.
     invisible in exactly one theme. Fallback is the token's LIGHT value, per
     the convention that pass established. */
  border-top: 1px solid var(--gv-border, #e5e7eb);
  background: transparent;
  color: var(--gv-muted);
  font: inherit;
  font-size: 11px;
  padding: 7px 6px 3px;
  text-align: left;
  cursor: pointer;
}
.gv-tilesmenu .reset:hover {
  color: var(--gv-text);
}
/* The widget chassis reuses .gv-tile wholesale (drag physics, snap, focus
   ring). Only the drop shadow differs, so an info tile reads as board
   furniture rather than as a fleet member. */
.gv-tile-widget {
  --gv-tile-shadow: 0 1px 2px rgba(0, 0, 0, 0.05);
}

.gv-orgctl {
  position: absolute;
  top: 14px;
  right: 16px;
  z-index: 30;
  display: flex;
  gap: 4px;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  border-radius: 8px;
  padding: 4px;
  box-shadow: 0 2px 6px rgba(0, 0, 0, 0.12);
}
.gv-orgctl button {
  border: 0;
  background: transparent;
  color: var(--gv-muted);
  font-size: 11px;
  font-weight: 600;
  padding: 4px 10px;
  border-radius: 6px;
  cursor: pointer;
  white-space: nowrap;
}
.gv-orgctl button:hover {
  background: var(--gv-btn-bg-hover);
  color: var(--gv-btn-text);
}
.gv-orgctl button.on {
  background: var(--gv-btn-bg);
  color: var(--gv-btn-text);
}
.gv-orgctl button:focus-visible {
  outline: 2px solid var(--gv-blue);
  outline-offset: -2px;
}

/* --- org affordances --- */
/* World-space chips (scale with zoom, anchored at world coords) */
.gv-edgechip,
.gv-connectpill {
  position: absolute;
  z-index: 6;
  transform: translate(-50%, 0);
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-size: 10.5px;
  white-space: nowrap;
  padding: 4px 10px;
  border-radius: 6px;
  pointer-events: none;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  color: var(--gv-text);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.18);
}
.gv-connectpill {
  border-color: color-mix(in srgb, var(--gv-blue) 55%, var(--gv-border));
  color: var(--gv-btn-text);
}

/* Canvas-space panels (fixed size, do not scale with zoom) */
.gv-newdept {
  position: absolute;
  top: 52px;
  right: 16px;
  z-index: 40;
  width: 240px;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  border-radius: 8px;
  padding: 12px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.22);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.gv-newdept label {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--gv-muted);
}
.gv-newdept input {
  background: var(--gv-panel);
  color: var(--gv-text);
  border: 1px solid var(--gv-border);
  border-radius: 6px;
  padding: 8px 11px;
  font-size: 13px;
  outline: none;
}
.gv-newdept input:focus {
  border-color: var(--gv-blue);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--gv-blue) 40%, transparent);
}
.gv-newdept .err {
  margin: 0;
  font-size: 12px;
  line-height: 1.45;
  color: var(--gv-red-text);
}
.gv-newdept .row {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
}
.gv-newdept .row button {
  border: 1px solid var(--gv-border);
  background: transparent;
  color: var(--gv-muted);
  font-size: 12.5px;
  font-weight: 600;
  padding: 5px 12px;
  border-radius: 6px;
  cursor: pointer;
}
.gv-newdept .row button.primary {
  background: var(--gv-blue);
  border-color: var(--gv-blue);
  color: #fff;
}
.gv-newdept .row button:focus-visible {
  outline: 2px solid var(--gv-blue);
  outline-offset: 2px;
}

.gv-assignbanner,
.gv-emptyzones {
  position: absolute;
  top: 14px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 35;
  display: flex;
  align-items: center;
  gap: 8px;
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  border-radius: 8px;
  padding: 8px 14px;
  font-size: 12.5px;
  color: var(--gv-muted);
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.16);
  white-space: nowrap;
}
.gv-assignbanner b,
.gv-emptyzones b {
  color: var(--gv-text);
}
.gv-assignbanner .cnt {
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-size: 11px;
  color: var(--gv-faint);
}
.gv-assignbanner button,
.gv-emptyzones button {
  border: 1px solid var(--gv-btn-border);
  background: var(--gv-btn-bg);
  color: var(--gv-btn-text);
  font-size: 12px;
  font-weight: 600;
  padding: 4px 11px;
  border-radius: 6px;
  cursor: pointer;
}
.gv-assignbanner button:hover,
.gv-emptyzones button:hover {
  background: var(--gv-btn-bg-hover);
}
/* On a phone the banner is wider than the canvas, and centred at the top it
   would lie over the zoom controls that moved there (and it already lay over
   the org toolbar). It sits under the zoom column and its readout, and wraps. */
.fleet-canvas.gv-phone .gv-assignbanner,
.fleet-canvas.gv-phone .gv-emptyzones {
  top: var(--phone-banner-top);
  left: var(--phone-inset);
  right: auto;
  transform: none;
  max-width: calc(100% - 2 * var(--phone-inset));
  flex-wrap: wrap;
  white-space: normal;
}

.gv-orgtoast {
  position: absolute;
  bottom: 56px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 40;
  display: flex;
  align-items: center;
  gap: 10px;
  max-width: min(560px, 90%);
  background: var(--gv-panel);
  border: 1px solid var(--gv-border);
  border-radius: 8px;
  padding: 9px 12px 9px 14px;
  font-size: 12.5px;
  color: var(--gv-text);
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.22);
}
/* On a phone, centred by left: 50% the toast could only use half the canvas
   and a longer message stood in a column a word wide; it spans the canvas
   between the insets instead. */
.fleet-canvas.gv-phone .gv-orgtoast {
  left: var(--phone-inset);
  right: var(--phone-inset);
  transform: none;
  max-width: none;
}
.gv-orgtoast.error {
  border-color: color-mix(in srgb, var(--gv-red) 55%, var(--gv-border));
}
.gv-orgtoast.gv-persist {
  /* Above the org toast's slot so a save failure and an org verb can coexist. */
  bottom: 104px;
}
.gv-orgtoast .msg {
  line-height: 1.45;
}
.gv-orgtoast .undo {
  border: 1px solid var(--gv-btn-border);
  background: var(--gv-btn-bg);
  color: var(--gv-btn-text);
  font-size: 12px;
  font-weight: 700;
  padding: 3px 10px;
  border-radius: 6px;
  cursor: pointer;
  flex: none;
}
.gv-orgtoast .x {
  border: 0;
  background: transparent;
  color: var(--gv-faint);
  font-size: 12px;
  cursor: pointer;
  padding: 2px 4px;
  flex: none;
}
.gv-orgtoast .undo:focus-visible,
.gv-orgtoast .x:focus-visible {
  outline: 2px solid var(--gv-blue);
  outline-offset: 2px;
}

.gv-legend .lrep {
  color: var(--gv-muted);
}
.gv-legend .lrep svg {
  color: var(--gv-wire);
  display: block;
}

/* --- a new agent lands --- */
@property --arrive-s {
  syntax: '<number>';
  inherits: false;
  initial-value: 1;
}
@property --arrive-y {
  syntax: '<length>';
  inherits: false;
  initial-value: 0px;
}
.gv-arrive-socket {
  border-style: dashed;
  animation: gv-arrive-socket 720ms ease-out var(--arrive-d, 0ms) both;
}
@keyframes gv-arrive-socket {
  0% { opacity: 0; }
  22% { opacity: 1; }
  62% { opacity: 1; }
  100% { opacity: 0; }
}
.gv-tile.arriving {
  transition: none;
  z-index: 12;
  animation:
    gv-arrive-land 620ms cubic-bezier(0.22, 1.35, 0.32, 1) calc(var(--arrive-d, 0ms) + 180ms) both,
    gv-arrive-ring 950ms ease-out calc(var(--arrive-d, 0ms) + 520ms) both;
}
@keyframes gv-arrive-land {
  0% { opacity: 0; --arrive-s: 0.6; --arrive-y: -26px; filter: blur(8px); }
  40% { opacity: 1; filter: blur(0); }
  100% { opacity: 1; --arrive-s: 1; --arrive-y: 0px; filter: blur(0); }
}
@keyframes gv-arrive-ring {
  0% { box-shadow: 0 0 0 0 color-mix(in srgb, var(--gv-blue) 55%, transparent), var(--gv-tile-shadow); }
  100% { box-shadow: 0 0 0 26px transparent, var(--gv-tile-shadow); }
}
.gv-arrive-fx {
  position: absolute;
  inset: -1px;
  border-radius: 12px;
  border: 1.5px solid color-mix(in srgb, var(--gv-blue) 75%, transparent);
  box-shadow:
    0 0 0 3px color-mix(in srgb, var(--gv-blue) 14%, transparent),
    0 0 30px -4px color-mix(in srgb, var(--gv-blue) 50%, transparent);
  pointer-events: none;
  z-index: 3;
  animation: gv-arrive-glow 7.4s ease-out calc(var(--arrive-d, 0ms) + 480ms) both;
}
@keyframes gv-arrive-glow {
  0% { opacity: 0; }
  5% { opacity: 1; }
  78% { opacity: 1; }
  100% { opacity: 0; }
}
.gv-arrive-sheen {
  position: absolute;
  inset: 0;
  border-radius: 11px;
  overflow: hidden;
}
.gv-arrive-sheen::before {
  content: '';
  position: absolute;
  top: -50%;
  left: 0;
  width: 55%;
  height: 200%;
  background: linear-gradient(
    90deg,
    transparent,
    color-mix(in srgb, var(--gv-blue) 26%, transparent) 50%,
    transparent
  );
  transform: translateX(-140%) rotate(18deg);
  animation: gv-arrive-sheen 900ms cubic-bezier(0.4, 0, 0.2, 1) calc(var(--arrive-d, 0ms) + 620ms) both;
}
@keyframes gv-arrive-sheen {
  to { transform: translateX(260%) rotate(18deg); }
}
.gv-arrive-tag {
  position: absolute;
  top: -10px;
  right: 12px;
  padding: 1.5px 8px;
  border-radius: 999px;
  border: 1px solid var(--gv-btn-border);
  /* the button tint is translucent in dark: back it, or the tile edge shows through */
  background: linear-gradient(var(--gv-btn-bg), var(--gv-btn-bg)), var(--gv-panel);
  color: var(--gv-btn-text);
  font-size: 11px;
  font-weight: 600;
  line-height: 16px;
  letter-spacing: 0.02em;
  transform-origin: 100% 100%;
}

@media (prefers-reduced-motion: reduce) {
  .gv-tile,
  .gv-tile.snapping {
    transition: box-shadow 0.2s ease, border-color 0.2s ease;
  }
  .gv-tile.locked,
  .gv-tile.arriving,
  .gv-arrive-fx,
  .gv-arrive-sheen::before {
    animation: none;
  }
}
</style>
