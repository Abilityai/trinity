// @vitest-environment jsdom
/**
 * The dashboard `link` widget. Its address is whatever the agent's
 * `dashboard.yaml` says, and that file can be older than the agent's own
 * validator (cached dashboards, older base images), so the panel decides at
 * render what becomes a link: a web address or a path in this app. Anything
 * else shows its label as text.
 *
 * MOUNTED through `DashboardPanel`, the same way as
 * `dashboardPanelBoundWidget.spec.js`, because the claim is about the rendered
 * anchor, not about a helper.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import DashboardPanel from '../../src/components/DashboardPanel.vue'
import { useAgentsStore } from '../../src/stores/agents'

vi.mock('../../src/components/SparklineChart.vue', () => ({
  default: { name: 'SparklineChart', template: '<div class="sparkline-stub" />' },
}))
vi.mock('axios', () => {
  const instance = {
    get: vi.fn(async () => ({ data: { skills: [] } })),
    post: vi.fn(async () => ({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})

function dashboard(widgets) {
  return {
    has_dashboard: true,
    stale: false,
    config: { title: 'Ops', sections: [{ title: 'Links', widgets }] },
    last_modified: '2026-12-16T09:00:00Z',
  }
}

async function mountPanel(widgets) {
  setActivePinia(createPinia())
  const store = useAgentsStore()
  store.getAgentDashboard = vi.fn(async () => dashboard(widgets))
  const wrapper = mount(DashboardPanel, { props: { agentName: 'link-agent', agentStatus: 'running' } })
  for (let i = 0; i < 4; i++) {
    await nextTick()
    await Promise.resolve()
  }
  return wrapper
}

const linkWidget = (wrapper) => wrapper.get('[data-testid="dashboard-link-widget"]')

beforeEach(() => { vi.clearAllMocks() })

describe('a link widget with a web address', () => {
  it('is a link to that address, in a new tab when external', async () => {
    const wrapper = await mountPanel([
      { type: 'link', label: 'Runbook', url: 'https://example.com/runbook', external: true },
    ])
    const a = linkWidget(wrapper).get('a')
    expect(a.attributes('href')).toBe('https://example.com/runbook')
    expect(a.attributes('target')).toBe('_blank')
    expect(a.text()).toContain('Runbook')
  })

  it('is a link in the same tab otherwise', async () => {
    const wrapper = await mountPanel([
      { type: 'link', label: 'Status page', url: 'http://status.example.com/' },
    ])
    const a = linkWidget(wrapper).get('a')
    expect(a.attributes('href')).toBe('http://status.example.com/')
    expect(a.attributes('target')).toBe('_self')
  })

  it('is linked in the form the browser reads it', async () => {
    const wrapper = await mountPanel([
      { type: 'link', label: 'Runbook', url: 'HTTPS://Example.COM:443/Runbook' },
    ])
    expect(linkWidget(wrapper).get('a').attributes('href')).toBe('https://example.com/Runbook')
  })
})

describe('a link widget with a path in this app', () => {
  it('is a link to that path', async () => {
    const wrapper = await mountPanel([
      { type: 'link', label: 'Files', url: '/agents/link-agent?tab=files' },
    ])
    expect(linkWidget(wrapper).get('a').attributes('href')).toBe('/agents/link-agent?tab=files')
  })
})

describe('a link widget with a mailto: or tel: address', () => {
  it.each(['mailto:someone@example.com', 'tel:+15550100'])('%s is a link to that address', async (url) => {
    const wrapper = await mountPanel([{ type: 'link', label: 'Contact', url }])
    expect(linkWidget(wrapper).get('a').attributes('href')).toBe(url)
  })
})

describe('a link widget whose address is none of these', () => {
  it.each([
    'data:text/plain,hello',
    'ftp://example.com/file',
    '//example.com/elsewhere',
    '/.//example.com',
    'https://example.com:bad/runbook',
  ])('%s shows the label as text and puts no href anywhere', async (url) => {
    const wrapper = await mountPanel([{ type: 'link', label: 'Open', url, style: 'button' }])
    const widget = linkWidget(wrapper)
    expect(widget.text()).toContain('Open')
    expect(widget.find('a').exists()).toBe(false)
    expect(widget.find('[href]').exists()).toBe(false)
  })

  it('leaves the widgets beside it alone', async () => {
    const wrapper = await mountPanel([
      { type: 'link', label: 'Open', url: 'data:text/plain,hello' },
      { type: 'link', label: 'Runbook', url: 'https://example.com/runbook' },
    ])
    const widgets = wrapper.findAll('[data-testid="dashboard-link-widget"]')
    expect(widgets).toHaveLength(2)
    expect(widgets[0].find('a').exists()).toBe(false)
    expect(widgets[1].get('a').attributes('href')).toBe('https://example.com/runbook')
  })
})
