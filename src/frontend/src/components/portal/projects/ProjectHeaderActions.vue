<!--
  The project page's action row (#5090): ONE row from `sm` up, whatever the
  number of actions, with a counted overflow menu for the ones that do not fit.

  Since #4597 the row sits above the project name. It used to wrap, so between
  640 and 1024px it took two or three lines and the name moved down with it, by
  a different amount per project (three to seven actions, by state and
  permission) — principle 30. Here the row cannot wrap (`sm:flex-nowrap`), its
  labels cannot break (`sm:whitespace-nowrap`), and it is one fixed height
  (`sm:h-11`, the ghost select's 44px — the row's tallest control), so the
  name's top edge is the same at every width and for every set.

  The fit is MEASURED, the priority+ split OverflowTabs and NavBar already
  perform, and by the same arithmetic (`utils/overflowFit.js`): a hidden mirror
  row draws every movable button at its real width plus a worst-case trigger,
  and the actions that fit stay. Fixed breakpoints could not hold: the set
  changes with state and permission, the labels change with state (Start /
  Stop / Reopen project, Archive / Restore), and the width left for the row
  depends on the sidebar and the scrollbar. Neither existing primitive can be
  mounted for this row — OverflowTabs renders tabs that emit a selection,
  NavBar's are router links — so this is the DOM half for an action row, and
  its menu keeps their disclosure contract: a plain panel (not role="menu") of
  controls in tab order after the trigger, focus to the first one on open,
  Escape closes and returns focus to the trigger, a press outside closes, and
  so does tabbing out of the trigger or the panel.

  Which actions leave the row is decided by order and width alone:
    - `pinned` never leaves (the primary verb, principle 11);
    - `keep` leaves last (the Mode select: its value is state the row shows),
      and only when it does not fit even beside the primary and the trigger —
      the panel is a disclosure of controls, so the same select works there;
    - the rest leave from the end of the row.
  An action's `id` names its SLOT, not its verb: Start and Stop project are one
  id, Archive and Restore another, so when the project's state flips the same
  button is patched in place and keeps the focus (principle 5).
  A `slot` item is a control the parent renders in the slot named by its id;
  it is drawn in exactly one place, the row or the panel, never both, and its
  width is read where it is drawn (a native select is as wide as its widest
  option, so the width does not change with the chosen value).

  Below `sm` nothing of this applies: the row wraps under the content as it
  always did, every action inline, no trigger.
-->
<template>
  <div
    ref="rowEl"
    class="relative flex flex-wrap items-center gap-2 sm:justify-end sm:flex-nowrap sm:whitespace-nowrap"
    :class="actions.length ? 'sm:h-11' : ''"
  >
    <template v-for="a in shownActions" :key="a.id">
      <div v-if="a.slot" :data-action-slot="a.id" :data-action-id="a.id" :data-action-pinned="a.pinned ? '' : undefined">
        <slot :name="a.id" />
      </div>
      <BaseButton
        v-else
        :variant="a.variant"
        :loading="a.loading"
        :loading-label="a.loadingLabel"
        :data-testid="a.testid"
        :data-action-id="a.id"
        :data-action-pinned="a.pinned ? '' : undefined"
        @click="a.run"
      >{{ a.label }}</BaseButton>
    </template>

    <BaseButton
      v-if="hiddenActions.length"
      variant="ghost"
      data-testid="project-actions-more"
      :aria-label="`${moreText} actions`"
      :aria-expanded="String(open)"
      :aria-controls="MENU_ID"
      @click="toggleMenu"
      @keydown="onKeydown"
      @focusout="onFocusOut"
    >
      {{ moreText }}
      <svg
        class="w-3.5 h-3.5 transition-transform"
        :class="open ? 'rotate-180' : ''"
        fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" aria-hidden="true"
      >
        <path stroke-linecap="round" stroke-linejoin="round" d="M19 9l-7 7-7-7" />
      </svg>
    </BaseButton>

    <!-- The panel: right-aligned under the row's right edge, where the trigger is.
         Capped like OverflowTabs' panel (70vh, scrolls inside), and also to the
         room left below it on screen: on a 667x375 phone a six-item panel
         ended 27px below the edge, and a touch scroll begun outside the row,
         the only way to reach it, closes the menu. -->
    <div
      v-if="open && hiddenActions.length"
      :id="MENU_ID"
      ref="menuEl"
      data-testid="project-actions-menu"
      class="absolute right-0 top-full z-20 mt-1 w-max min-w-[12rem] max-h-[70vh] overflow-y-auto py-1 bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-md shadow-lg dark:shadow-gray-900"
      :style="menuMaxHeight ? { maxHeight: menuMaxHeight } : undefined"
      @keydown="onKeydown"
      @focusout="onFocusOut"
    >
      <template v-for="a in hiddenActions" :key="a.id">
        <div v-if="a.slot" class="px-2" :data-action-slot="a.id" :data-action-id="a.id">
          <slot :name="a.id" />
        </div>
        <button
          v-else
          type="button"
          :data-testid="a.testid"
          :data-action-id="a.id"
          class="block w-full whitespace-nowrap px-4 py-2 text-left text-sm transition-colors text-gray-700 dark:text-gray-200 hover:bg-gray-100 dark:hover:bg-gray-700"
          @click="choose(a)"
        >{{ a.label }}</button>
      </template>
    </div>

    <!-- Hidden zero-layout mirror: every movable button at its real width and
         the widest trigger this row can need, so an action that lives in the
         menu is still measurable. `visibility: hidden` keeps the boxes
         measurable; the 0×0 clipped wrapper takes no layout. -->
    <div
      aria-hidden="true"
      class="pointer-events-none"
      style="position: absolute; top: 0; left: 0; width: 0; height: 0; overflow: hidden; visibility: hidden;"
    >
      <div ref="mirrorEl" class="flex gap-2 whitespace-nowrap" style="width: max-content;">
        <BaseButton
          v-for="a in movableButtons"
          :key="`m-${a.id}`"
          :data-measure-action="a.id"
          tabindex="-1"
          :variant="a.variant"
          :loading="a.loading"
          :loading-label="a.loadingLabel"
        >{{ a.label }}</BaseButton>
        <BaseButton ref="measureMoreEl" data-measure-more tabindex="-1" variant="ghost">
          {{ moreMeasureText }}
          <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" aria-hidden="true"><path d="M19 9l-7 7-7-7" /></svg>
        </BaseButton>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import BaseButton from '@/components/base/BaseButton.vue'
import { computeInlineCount } from '@/utils/overflowFit'
import { moreLabel } from '@/utils/navLinks'

const props = defineProps({
  // [{ id, label, variant, testid, run, pinned?, keep?, loading?, loadingLabel? }]
  // or { id, slot: true, pinned?, keep? } for a control the parent renders in
  // the slot named `id`.
  actions: { type: Array, required: true },
})

const MENU_ID = 'project-actions-menu'
// Tailwind's `sm`: the row's one-line behaviour starts exactly where its
// `sm:` classes do.
const SM_QUERY = '(min-width: 640px)'

const rowEl = ref(null)
const menuEl = ref(null)
const mirrorEl = ref(null)
const measureMoreEl = ref(null)
const open = ref(false)
// The open panel's max-height, set once it is drawn (see fitMenu).
const menuMaxHeight = ref(null)
// Gap kept between the panel and the screen's bottom edge, and the least
// height it keeps (two items) when it opens almost at the bottom.
const MENU_EDGE_GAP = 8
const MENU_MIN_HEIGHT = 96
// The ids the last measure put in the menu. Empty (all inline) before the
// first measure; the first measure runs before the first paint (mounted is
// synchronous), and the row's fixed height means even a late re-measure
// changes what is in the row, never where the name is.
// Kept by id, not as a count of how many fit: when the set changes, the
// render before the re-measure keeps every action where it was and draws a
// new one in the row. A count measured for the old set would cut the new
// one at the wrong place, and the action holding focus could be dropped
// from the row for that one render (Restore becoming Archive brings back
// Mode, Edit and Add milestones ahead of it), sending focus to the page.
const measuredHidden = ref(new Set())
// Last width a slot control was drawn at in the row, by id.
const slotWidths = new Map()

const movable = computed(() => props.actions.filter((a) => !a.pinned))
// The order the row is packed in: `keep` first, then the rest in row order.
const packOrder = computed(() => [...movable.value.filter((a) => a.keep), ...movable.value.filter((a) => !a.keep)])
const movableButtons = computed(() => movable.value.filter((a) => !a.slot))
const hiddenIds = computed(() => new Set(packOrder.value.filter((a) => measuredHidden.value.has(a.id)).map((a) => a.id)))
// Both lists keep the row's order.
const shownActions = computed(() => props.actions.filter((a) => !hiddenIds.value.has(a.id)))
const hiddenActions = computed(() => props.actions.filter((a) => hiddenIds.value.has(a.id)))
const moreText = computed(() => moreLabel(hiddenActions.value.length))
// The widest trigger this row can need: every movable action hidden.
const moreMeasureText = computed(() => moreLabel(movable.value.length))

function wide() {
  return typeof window.matchMedia === 'function' ? window.matchMedia(SM_QUERY).matches : true
}

const widthOf = (el) => (el ? el.getBoundingClientRect().width : 0)

function measure() {
  const row = rowEl.value
  if (!row || !mirrorEl.value) return
  // Not laid out yet (or hidden): draw everything, the first-paint answer.
  if (!(row.clientWidth > 0)) {
    measuredHidden.value = new Set()
    return
  }
  for (const el of row.querySelectorAll(':scope > [data-action-slot]')) slotWidths.set(el.dataset.actionSlot, widthOf(el))
  if (!wide()) {
    measuredHidden.value = new Set()
    closeMenu()
    return
  }
  const gap = parseFloat(getComputedStyle(row).columnGap) || 0
  // The pinned controls are always in the row: measure them where they are,
  // and take them, each with the gap that follows it, out of the width.
  const pinned = [...row.querySelectorAll(':scope > [data-action-pinned]')]
    .reduce((sum, el) => sum + widthOf(el) + gap, 0)
  const mirrored = new Map([...mirrorEl.value.querySelectorAll('[data-measure-action]')]
    .map((el) => [el.dataset.measureAction, widthOf(el)]))
  const itemWidths = packOrder.value.map((a) => (a.slot ? slotWidths.get(a.id) : mirrored.get(a.id)))
  // A slot control that arrived while the row was full has never been drawn,
  // so its width is unknown: draw everything once, then measure again.
  if (itemWidths.some((w) => w === undefined)) {
    measuredHidden.value = new Set()
    nextTick(measure)
    return
  }
  const inline = computeInlineCount({
    containerWidth: row.clientWidth - pinned,
    itemWidths,
    moreWidth: widthOf(measureMoreEl.value?.$el),
    gap,
    keepOne: false,
    // No sub-pixel allowance: a row that is short by less than a pixel still
    // pushes its first control past the page's left edge (measured at 640px:
    // 0.5px over, drawn 1px into the padding). Hiding one more is the safe side.
    epsilon: 0,
  })
  measuredHidden.value = new Set(packOrder.value.slice(inline).map((a) => a.id))
  if (!hiddenActions.value.length) closeMenu()
}

// The set, a label or a spinner changes a width: re-measure after the mirror
// has drawn it.
const signature = computed(() => props.actions
  .map((a) => `${a.id}:${a.label ?? ''}:${a.variant ?? ''}:${a.loading ? 'l' : ''}`).join('|'))
watch(signature, () => measure(), { flush: 'post' })

let ro = null
let raf = null
function onResize() {
  if (raf != null) return
  raf = requestAnimationFrame(() => {
    raf = null
    measure()
  })
}

function trigger() {
  return rowEl.value?.querySelector('[data-testid="project-actions-more"]')
}

// A re-fit can remove the control that holds focus; focus would then fall to
// the page. Checked before the DOM changes (flush: 'pre'), while the old
// controls are still there:
//   - focus on an item inside the open menu whose action comes back into the
//     row (the row widened, with or without the trigger staying): focus
//     follows the action to its control in the row;
//   - focus on the trigger, and the trigger goes (everything fits again, or
//     Archive chosen from the menu left a set that fits): focus moves to the
//     row control of the action last chosen from the menu, or to the row's
//     last control, where the trigger was, when none was chosen since the
//     menu last opened. A dialog opened from the menu hands focus back to the
//     trigger when it closes, before the server has answered, so that flow is
//     covered too;
//   - focus on a row control that moves into the menu (the row narrowed):
//     focus moves to the trigger, which now stands in front of it.
// Focus anywhere else is left alone.
function focusLastControl() {
  const row = rowEl.value
  if (!row) return
  const controls = [...row.children]
    .filter((el) => el.getAttribute('aria-hidden') !== 'true' && el.id !== MENU_ID)
    .flatMap((el) => (el.matches('button, select') ? [el] : [...el.querySelectorAll('button, select')]))
  controls[controls.length - 1]?.focus()
}
function focusRowAction(id) {
  const el = id == null ? undefined : [...(rowEl.value?.children ?? [])].find((c) => c.dataset.actionId === id)
  const control = el?.matches('button, select') ? el : el?.querySelector('button, select')
  const fallback = trigger()
  if (control) control.focus()
  else if (fallback) fallback.focus()
  else focusLastControl()
}
// The action last chosen from the menu: focus waits on the trigger after it
// runs, and follows it into the row if the trigger goes.
let usedId = null
watch(hiddenIds, (hidden) => {
  const a = document.activeElement
  // Every control in the panel sits inside its action's [data-action-id] box.
  const fromMenu = menuEl.value?.contains(a) ? a.closest('[data-action-id]')?.dataset.actionId : undefined
  if (fromMenu && !hidden.has(fromMenu)) nextTick(() => focusRowAction(fromMenu))
  else if (a === trigger() && !hidden.size) nextTick(() => focusRowAction(usedId))
  const item = [...rowEl.value.children].find((el) => el.contains(a))
  if (hidden.has(item?.dataset.actionId)) nextTick(() => trigger()?.focus())
}, { flush: 'pre' })

// The panel never runs past 70% of the screen's height nor past its bottom
// edge; what does not fit scrolls inside the panel. Its top does not move
// when its height does, so one read is enough.
function fitMenu() {
  const m = menuEl.value
  if (!m) return
  const room = window.innerHeight - m.getBoundingClientRect().top - MENU_EDGE_GAP
  menuMaxHeight.value = `${Math.max(MENU_MIN_HEIGHT, Math.min(room, window.innerHeight * 0.7))}px`
}

function openMenu() {
  usedId = null
  open.value = true
  document.addEventListener('pointerdown', onPointerDown)
  window.addEventListener('resize', fitMenu)
  nextTick(() => {
    fitMenu()
    menuEl.value?.querySelector('button, select')?.focus()
  })
}

function closeMenu(returnFocus = false) {
  if (!open.value) return
  open.value = false
  menuMaxHeight.value = null
  document.removeEventListener('pointerdown', onPointerDown)
  window.removeEventListener('resize', fitMenu)
  if (returnFocus) trigger()?.focus()
}

function toggleMenu() {
  open.value ? closeMenu() : openMenu()
}

function onPointerDown(e) {
  if (rowEl.value && !rowEl.value.contains(e.target)) closeMenu()
}

function onKeydown(e) {
  if (e.key === 'Escape' && open.value) {
    e.preventDefault()
    closeMenu(true)
  }
}

// Tabbing out of the trigger or the panel closes the panel, so it never sits
// open over the page while focus is somewhere else. Moving between the
// trigger and its items does not, and neither does focus going nowhere (the
// window losing focus, or a click on an item in a browser that does not focus
// buttons on click, where closing first would swallow the click).
function onFocusOut(e) {
  const to = e.relatedTarget
  if (!open.value || !to) return
  if (trigger()?.contains(to) || menuEl.value?.contains(to)) return
  closeMenu()
}

// Focus goes back to the trigger BEFORE the action runs, so a dialog the
// action opens returns focus there when it closes.
function choose(a) {
  usedId = a.id
  closeMenu(true)
  a.run()
}

onMounted(() => {
  measure()
  if (typeof ResizeObserver !== 'undefined' && rowEl.value) {
    ro = new ResizeObserver(onResize)
    ro.observe(rowEl.value)
  }
  // A font swap changes text widths without resizing the row.
  document.fonts?.ready?.then(() => measure())
})

onUnmounted(() => {
  if (ro) ro.disconnect()
  if (raf != null) cancelAnimationFrame(raf)
  document.removeEventListener('pointerdown', onPointerDown)
  window.removeEventListener('resize', fitMenu)
})
</script>
