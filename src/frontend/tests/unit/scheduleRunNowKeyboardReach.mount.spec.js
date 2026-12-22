// @vitest-environment jsdom
/**
 * The Run now review can be read from the keyboard alone.
 *
 * The review exists to show the full run before it starts, and its prompt and
 * body scroll inside the dialog. A person without a pointer reaches both with
 * Tab, so the arrow and page keys scroll them, while the modal's contract
 * stays as it was: focus opens on Cancel (the safe action), Tab and
 * Shift+Tab never leave the dialog, and with the "changed" notice up focus
 * rests on Cancel and the notice's controls stay in the cycle.
 *
 * MOUNTED: the real ScheduleRunNowDialog inside the real BaseModal, keys sent
 * as keydown events the way the browser delivers them. jsdom has no layout,
 * so how much of the dialog fits at a given window size is measured in a real
 * browser, not here.
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

import ScheduleRunNowDialog from '../../src/components/ScheduleRunNowDialog.vue'

const schedule = {
  id: 'a', agent_name: 'fin', name: 'Daily digest', cron_expression: '0 9 * * *',
  message: Array.from({ length: 30 }, (_, i) => `line ${i + 1} of the prompt`).join('\n'),
  enabled: true, timezone: 'UTC', updated_at: '2026-11-01T08:00:00Z',
  allowed_tools: ['Read', 'Grep'], model: 'claude-sentinel-model',
  validation_enabled: true, deliver_to_workspace_email: null,
  runs_as: 'shared_person', created_by: 'Priya Q.', run_now_lifts: true,
}

async function flush () {
  for (let i = 0; i < 6; i++) { await nextTick(); await flushPromises() }
}

const review = () => document.querySelector('[data-testid="run-now-review"]')
const prompt = () => document.querySelector('[data-testid="run-now-review-prompt"]')
// The scrolling middle of the review: the element between the header and the
// footer that holds the prompt. Found by position, not by a name, so the test
// asks what the dialog does rather than what it is called.
const reviewBody = () => prompt().closest('section').parentElement
const cancel = () => document.querySelector('[data-testid="run-now-review-cancel"]')
const confirm = () => document.querySelector('[data-testid="run-now-review-confirm"]')
const noticeButtons = () => Array.from(document.querySelectorAll('[data-testid="run-now-review-error"] button'))

function press (key, { shiftKey = false } = {}) {
  const target = document.activeElement || document.body
  target.dispatchEvent(new KeyboardEvent('keydown', { key, shiftKey, bubbles: true, cancelable: true }))
}

function nameOf (el) {
  if (!el || el === document.body) return 'page'
  if (!el.closest('[role="dialog"]')) return 'outside the dialog'
  if (el === prompt()) return 'prompt'
  if (el === reviewBody()) return 'review body'
  if (el === cancel()) return 'Cancel'
  if (el === confirm()) return 'Run'
  const n = noticeButtons().indexOf(el)
  if (n === 0) return noticeButtons().length > 1 ? 'notice: reviewed' : 'notice: dismiss'
  if (n === 1) return 'notice: dismiss'
  return `other ${el.tagName.toLowerCase()}`
}

async function tabs (count, opts) {
  const seen = []
  for (let i = 0; i < count; i++) {
    press('Tab', opts)
    await nextTick()
    seen.push(nameOf(document.activeElement))
  }
  return seen
}

async function openReview (props = {}) {
  const w = mount(ScheduleRunNowDialog, {
    props: { modelValue: false, schedule, viewerEmail: 'owner@example.com', ...props },
    attachTo: document.body,
  })
  await flush()
  await w.setProps({ modelValue: true })
  await flush()
  return w
}

beforeEach(() => { document.body.innerHTML = '' })

describe('the Run now review from the keyboard', () => {
  it('opens with focus on Cancel', async () => {
    const w = await openReview()
    expect(nameOf(document.activeElement)).toBe('Cancel')
    w.unmount()
  })

  it('Tab reaches the scrolling body and the prompt, in reading order, and never leaves the dialog', async () => {
    const w = await openReview()
    expect(await tabs(8)).toEqual([
      'Run', 'review body', 'prompt', 'Cancel',
      'Run', 'review body', 'prompt', 'Cancel',
    ])
    w.unmount()
  })

  it('Shift+Tab walks the same cycle backwards', async () => {
    const w = await openReview()
    expect(await tabs(4, { shiftKey: true })).toEqual(['prompt', 'review body', 'Run', 'Cancel'])
    w.unmount()
  })

  it('the prompt is a named region a screen reader can find', async () => {
    const w = await openReview()
    const el = prompt()
    expect(el.tabIndex).toBe(0)
    expect(el.getAttribute('role')).toBe('region')
    const label = document.getElementById(el.getAttribute('aria-labelledby'))
    expect(label?.textContent.trim()).toBe('Prompt')
    expect(reviewBody().tabIndex).toBe(0)
    w.unmount()
  })

  it('with the "changed" notice up, focus rests on Cancel and Tab reaches the current version and the notice', async () => {
    const w = await openReview()
    await w.setProps({ error: 'This schedule changed after you opened this review. The current version is shown now.', reviewAgain: true })
    await flush()
    expect(nameOf(document.activeElement)).toBe('Cancel')
    expect(confirm().disabled).toBe(true)
    expect(await tabs(5)).toEqual(['review body', 'prompt', 'notice: reviewed', 'notice: dismiss', 'Cancel'])
    expect(await tabs(5, { shiftKey: true })).toEqual(['notice: dismiss', 'notice: reviewed', 'prompt', 'review body', 'Cancel'])
    w.unmount()
  })

  it('when the notice grows the footer, the footer with the focused Cancel is scrolled back into view', async () => {
    const scrolled = []
    const original = HTMLElement.prototype.scrollIntoView
    HTMLElement.prototype.scrollIntoView = function (opts) { scrolled.push([this, opts]) }
    try {
      const w = await openReview()
      // As the panel does it: the version shown is replaced first, the notice arrives after the reload.
      await w.setProps({ reviewAgain: true })
      await flush()
      expect(nameOf(document.activeElement)).toBe('Cancel')
      scrolled.length = 0
      await w.setProps({ error: 'This schedule changed after you opened this review. The current version is shown now.' })
      await flush()
      expect(scrolled).toHaveLength(1)
      const [el, opts] = scrolled[0]
      expect(el.contains(cancel())).toBe(true)
      expect(el.contains(document.querySelector('[data-testid="run-now-review-error"]'))).toBe(true)
      expect(el.contains(prompt())).toBe(false)
      expect(opts).toEqual({ block: 'nearest' })
      w.unmount()
    } finally {
      HTMLElement.prototype.scrollIntoView = original
    }
  })

  it('a notice does not move the view when focus is not on a button', async () => {
    const scrolled = []
    const original = HTMLElement.prototype.scrollIntoView
    HTMLElement.prototype.scrollIntoView = function () { scrolled.push(this) }
    try {
      const w = await openReview()
      await tabs(3)
      expect(nameOf(document.activeElement)).toBe('prompt')
      await w.setProps({ error: 'Something went wrong.' })
      await flush()
      expect(scrolled).toEqual([])
      w.unmount()
    } finally {
      HTMLElement.prototype.scrollIntoView = original
    }
  })

  it('reopening the review puts focus on Cancel again', async () => {
    const w = await openReview()
    await tabs(2)
    expect(nameOf(document.activeElement)).toBe('review body')
    await w.setProps({ modelValue: false })
    await flush()
    await w.setProps({ modelValue: true })
    await flush()
    expect(nameOf(document.activeElement)).toBe('Cancel')
    w.unmount()
  })
})
