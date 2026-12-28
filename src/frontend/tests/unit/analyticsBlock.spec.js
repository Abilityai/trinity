// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — the sensitive containers carry `data-analytics-block`.
 *
 * The recorder does not serialise a blocked subtree at all (proven over the
 * real SDK in productAnalyticsMasking.spec.js). This guard keeps the attribute
 * on the containers that hold private content: chat transcripts and
 * composers, the assistant panel's messages, agent output and logs, the file
 * viewer, the terminal, credential forms and lists, operator queue items,
 * report bodies and canvases; and, in the operator's own Workspace (review
 * #4), the conversation's message list, the room transcript, the file
 * preview, the credential field and the inbox reading pane.
 *
 * @source-text-pin: a named-file allowlist, held equal to the tree in both
 * directions. A file that loses the attribute fails; a file dropped from the
 * list while it still carries it fails too, so the list cannot shrink
 * silently. Mounting sixteen panels with their stores proves no more than
 * that the attribute is on their root; two mounts below prove it renders.
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, relative, resolve } from 'node:path'
import ReportRenderer from '../../src/components/reports/ReportRenderer.vue'
import ChatBubble from '../../src/components/chat/ChatBubble.vue'

// vitest runs from the frontend root (vitest.config.js); jsdom's import.meta.url is not a file URL.
const SRC = resolve(process.cwd(), 'src')

const BLOCKED = [
  'components/AgentTerminal.vue',
  'components/CredentialSetupChecklist.vue',
  'components/CredentialsPanel.vue',
  'components/FilesPanel.vue',
  'components/LogsPanel.vue',
  'components/TerminalPanelContent.vue',
  'components/assistant/AssistantCredentialField.vue',
  'components/canvas/CanvasBlock.vue',
  'components/canvas/CanvasPanel.vue',
  'components/chat/ChatBubble.vue',
  'components/chat/ChatInput.vue',
  'components/chat/ChatMessages.vue',
  'components/file-manager/FilePreview.vue',
  'components/operator/QueueCard.vue',
  'components/operator/QueueItemDetail.vue',
  // The operator's own Workspace (review #4): it is measured, so its content is blocked too.
  'components/portal/PortalConversation.vue',
  'components/portal/PortalCredentialField.vue',
  'components/portal/PortalDeliverables.vue',
  'components/portal/PortalFilePreview.vue',
  'components/portal/PortalInboxPane.vue',
  'components/portal/PortalRoom.vue',
  'components/reports/ReportRenderer.vue',
  'views/ExecutionDetail.vue',
]

function vueFiles(dir) {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name)
    return statSync(path).isDirectory() ? vueFiles(path) : name.endsWith('.vue') ? [path] : []
  })
}

function templateOf(path) {
  const text = readFileSync(join(SRC, path), 'utf8')
  const start = text.indexOf('<template>')
  const end = text.lastIndexOf('</template>')
  return start >= 0 && end > start ? text.slice(start, end) : ''
}

describe('the named containers', () => {
  it.each(BLOCKED)('%s carries data-analytics-block in its template', (path) => {
    expect(templateOf(path)).toMatch(/\sdata-analytics-block[\s>=]/)
  })

  it('every file in the tree that carries it is on the list (the list equals the tree)', () => {
    const carrying = vueFiles(SRC)
      .map((p) => relative(SRC, p).split('\\').join('/'))
      .filter((p) => /\sdata-analytics-block[\s>=]/.test(templateOf(p)))
      .sort()
    expect(carrying).toEqual([...BLOCKED].sort())
  })
})

describe('the attribute renders around the content', () => {
  it('a report body sits inside a blocked element', () => {
    const w = mount(ReportRenderer, { props: { displayHint: 'markdown', payload: { markdown: 'quarterly figures' } } })
    expect(w.get('[data-analytics-block]').text()).toContain('quarterly figures')
  })

  it.each(['user', 'assistant', 'system'])('a %s chat message sits inside a blocked element', (role) => {
    const w = mount(ChatBubble, { props: { role, content: 'private words' } })
    expect(w.get('[data-analytics-block]').text()).toContain('private words')
  })

  it('a self-task result sits inside a blocked element', () => {
    const w = mount(ChatBubble, { props: { role: 'assistant', source: 'self_task', content: 'private words' } })
    expect(w.get('[data-analytics-block]').html()).toContain('private words')
  })
})
