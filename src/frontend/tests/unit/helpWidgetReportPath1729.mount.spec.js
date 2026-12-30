// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1729 — what the Help widget's report form sends
 * and what it tells the reporter.
 *
 * - The title leaves the browser as one plain line: no line break, and nothing
 *   that renders as a link, an image or a heading. The review screen shows the
 *   cleaned title, because it promises to show exactly what will be sent.
 * - A Bug or Feature report the intake holds for a person to read comes back
 *   with no issue link. The success screen says it went to the team, and that
 *   nothing is public until a person has read it. When the intake does return
 *   a link, the screen still shows it.
 * - A refusal over the limit names the limit only when the refusal carries the
 *   numbers; otherwise it says plainly that no more reports are taken for now,
 *   without blaming this instance for a limit it may not have reached.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const get = vi.fn()
vi.mock('@/api', () => ({ default: { get: (...a) => get(...a) } }))

const LAUNCHER = '[aria-label="Open help chat"]'

let wrapper
async function openOn(tab) {
  vi.resetModules()
  get.mockReset()
  get.mockResolvedValue({ data: { version: '1', help: { docs_qa: true, bug_reporting: true } } })
  const { default: HelpChatWidget } = await import('../../src/components/HelpChatWidget.vue')
  wrapper = mount(HelpChatWidget, { attachTo: document.body })
  await flushPromises()
  await wrapper.get(LAUNCHER).trigger('click')
  await flushPromises()
  const t = wrapper.findAll('[role="tab"]').find((x) => x.text() === tab)
  await t.trigger('click')
  await flushPromises()
}

const button = (label) => wrapper.findAll('button').find((b) => b.text().includes(label))

async function review(title, description = 'It broke when I clicked Save.') {
  await wrapper.get('input[type="text"]').setValue(title)
  await wrapper.get('textarea').setValue(description)
  await button('Review').trigger('click')
  await flushPromises()
}

function reply(status, body) {
  global.fetch.mockResolvedValueOnce({ status, ok: status >= 200 && status < 300, json: async () => body })
}

async function submit() {
  await button('Submit report').trigger('click')
  await flushPromises()
}

const sentBody = () => JSON.parse(global.fetch.mock.calls[0][1].body)

beforeEach(() => { localStorage.clear(); global.fetch = vi.fn() })
afterEach(() => wrapper?.unmount())

describe('the title is sent as one plain line', () => {
  it('drops link, image, tag and heading markup, keeping the words', async () => {
    await openOn('Bug')
    await review('## Save fails [see here](https://x.example/a) ![shot](https://x.example/a.png) <img src=x>')
    const plain = 'Save fails see here shot img src=x'
    expect(wrapper.text()).toContain(plain)
    expect(wrapper.text()).not.toContain('](')
    reply(200, { ok: true, type: 'bug', deduped: false })
    await submit()
    expect(sentBody().title).toBe(plain)
  })

  it('a title that is only markup is refused on the form, before review', async () => {
    await openOn('Feature')
    await review('![](https://x.example/p.png) <>')
    expect(wrapper.text()).toContain('The title needs some words')
    expect(button('Submit report')).toBeUndefined()
  })
})

describe('a held report says where it went', () => {
  it.each([
    ['Bug', 'bug'],
    ['Feature', 'feature'],
  ])('%s with no issue link: sent to the team, read before anything is public', async (tab, type) => {
    await openOn(tab)
    await review('Save fails on the Files tab')
    reply(200, { ok: true, type, deduped: false })
    await submit()
    expect(wrapper.text()).toContain('Sent to the Trinity team')
    expect(wrapper.text()).toContain('A person reads it before anything is made public')
    expect(wrapper.text()).not.toContain('filed')
    expect(wrapper.find('a[href^="https://github.com/"]').exists()).toBe(false)
  })

  it('a repeat of a held report says it was already received', async () => {
    await openOn('Bug')
    await review('Save fails on the Files tab')
    reply(200, { ok: true, type: 'bug', deduped: true })
    await submit()
    expect(wrapper.text()).toContain('Already received')
    expect(wrapper.find('a[href^="https://github.com/"]').exists()).toBe(false)
  })

  it('when the intake returns an issue, the link is still shown', async () => {
    await openOn('Bug')
    await review('Save fails on the Files tab')
    reply(200, { ok: true, type: 'bug', deduped: false, issue_url: 'https://github.com/abilityai/trinity/issues/1' })
    await submit()
    expect(wrapper.get('a[href="https://github.com/abilityai/trinity/issues/1"]').text()).toContain('View the GitHub issue')
  })

  it('feedback is unchanged: sent privately', async () => {
    await openOn('Feedback')
    await review('Nice work on the dashboard')
    reply(200, { ok: true, type: 'feedback', deduped: false })
    await submit()
    expect(wrapper.text()).toContain('feedback sent')
  })
})

describe('over the limit', () => {
  it('names the limit when the refusal carries it', async () => {
    await openOn('Bug')
    await review('Save fails on the Files tab')
    reply(429, { ok: false, error: 'limit reached', limit: 3, window_hours: 24 })
    await submit()
    expect(wrapper.text()).toContain('3 reports every 24 hours')
    expect(wrapper.text()).not.toContain('Sent to the Trinity team')
  })

  it.each([
    ['no numbers', { ok: false, error: 'limit reached' }],
    ['numbers that are not whole and positive', { ok: false, limit: '3', window_hours: -1 }],
  ])('with %s, says only that no more reports are taken for now', async (_label, body) => {
    await openOn('Bug')
    await review('Save fails on the Files tab')
    reply(429, body)
    await submit()
    expect(wrapper.text()).toContain('No more reports can be sent right now')
    expect(wrapper.text()).not.toContain('this instance')
    expect(wrapper.text()).not.toMatch(/\d+ reports every/)
  })
})
