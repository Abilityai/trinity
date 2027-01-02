/**
 * The agent Settings home (trinity-enterprise#887, trinity#966): which panes
 * the rail shows, and which pane a URL lands on.
 *
 * A PURE module for the same reason `agentTabs.js` is one (#2918): the rail's
 * gate and the deep-link resolver are predicates that must be executed by their
 * spec, not matched out of an SFC's text.
 *
 * The decision on trinity#966 names six panes, each answering one question;
 * trinity-enterprise#951 split Credentials out of Storage as a seventh.
 * A pane that has not landed yet is simply not in this list (step-by-step
 * delivery), and a pane whose rows are all gated away for this viewer is
 * hidden rather than shown blank.
 */

/**
 * Every pane, in rail order. `keywords` feed the rail's "Find a setting" box:
 * the words a person would type for a control that lives in the pane, so a
 * search for "timeout" finds General even though the word is not in its name.
 */
export const SETTINGS_SECTIONS = Object.freeze([
  {
    id: 'general',
    label: 'General',
    question: 'What this agent is',
    keywords: [
      'name', 'display name', 'label', 'id', 'rename', 'avatar', 'description', 'tags',
      'runtime', 'model', 'funding', 'subscription', 'api key', 'timeout', 'execution',
      'capacity', 'parallel', 'memory', 'cpu', 'resources',
      'template', 'technical details', 'reset', 'delete', 'danger',
    ],
  },
  // trinity-enterprise#951: its own pane, not a section of Storage — what an
  // operator opens most often after creating an agent, and a different
  // question from what the agent keeps on disk.
  {
    id: 'credentials',
    label: 'Credentials',
    question: 'What secrets it runs with',
    keywords: [
      'credentials', 'secrets', 'env', '.env', 'environment variables', 'mcp.json',
      'quick inject', 'inject', 'upload', 'service account', 'certificate', 'ssh',
      'export', 'import', 'encrypted', 'backup',
    ],
  },
  {
    id: 'guardrails',
    label: 'Guardrails',
    question: 'What it may do',
    keywords: [
      'guardrails', 'max turns', 'rules', 'permissions', 'change itself', 'self-change',
      // trinity-enterprise#341: read-only mode is a tool-access profile here.
      'tool access', 'tools', 'profile', 'read-only', 'read only', 'send', 'disallowed',
      'skills', 'approval', 'autonomy', 'unprompted', 'cross-model', 'validation',
      'circuit breaker', 'reliability',
    ],
  },
  {
    id: 'people',
    label: 'People',
    question: 'Who works with it',
    keywords: [
      'people', 'access', 'operators', 'share', 'primary', 'approver', 'collaborator',
      'viewer', 'role', 'invite', 'seat', 'members',
    ],
  },
  {
    id: 'channels',
    label: 'Channels',
    question: 'Where outsiders reach it',
    keywords: [
      'channels', 'voice', 'slack', 'telegram', 'whatsapp', 'public', 'sharing', 'links', 'portal', 'clients',
      'roster', 'pending', 'requests', 'policy', 'restricted', 'open', 'instructions', 'model',
    ],
  },
  {
    id: 'integrations',
    label: 'Integrations',
    question: 'What calls it, what it calls',
    keywords: [
      'integrations', 'mcp', 'expose', 'access key', 'key', 'client', 'permissions',
      'agent to agent', 'a2a', 'payments',
    ],
  },
  {
    id: 'storage',
    label: 'Storage',
    question: 'What it keeps and shares',
    keywords: [
      'storage', 'repository', 'repo', 'git', 'github', 'token', 'pat', 'auto-sync',
      'sync', 'freeze', 'folders', 'shared folders',
      'file sharing', 'files', 'download links',
    ],
  },
])

export const DEFAULT_SECTION = 'general'

/**
 * The providers in General's "Your own model provider" list, by id and by name:
 * the backend's `ACCOUNT_PROVIDERS` (`agent_opencode_provider_service.py`),
 * copied because the search has to work before that row has loaded its list.
 * `test_ent1914_owner_provider_account.py` compares the two.
 */
const BUILTIN_PROVIDER_NAMES = Object.freeze([
  'azure', 'azure-cognitive-services', 'azure cognitive services',
  'amazon-bedrock', 'amazon bedrock',
  'google-vertex', 'google vertex ai',
  'google-vertex-anthropic', 'google vertex ai (anthropic)',
  'snowflake-cortex', 'snowflake cortex',
  'cloudflare-ai-gateway', 'cloudflare ai gateway',
  'gitlab', 'gitlab duo',
])

/** Whether General shows the "Your own model provider" row for this agent. */
export function hasOwnProviderRow(agent) {
  return agent?.runtime === 'opencode' && !!agent.can_share && !agent.is_system
}

/**
 * Where an old `?tab=` value lands inside Settings. Its counterpart is
 * `TAB_ALIASES` in `agentTabs.js`, which maps the same ids to the `settings`
 * tab; this decides the pane. Nothing bookmarked breaks.
 */
export const LEGACY_TAB_SECTIONS = Object.freeze({
  info: 'general',
  guardrails: 'guardrails',
  credentials: 'credentials',
  folders: 'storage',
  access: 'people',
  sharing: 'channels',
  channels: 'channels',
})

/**
 * The panes this viewer gets, in rail order.
 *
 * The system agent has no people, channels or storage of its own to manage
 * (its tabs for those were never shown), so it gets General, Guardrails and
 * Integrations — the migration-map ruling on trinity#966 — plus Credentials,
 * whose tab it always had (trinity-enterprise#951).
 *
 * `ownProvider` (`hasOwnProviderRow`) adds that row's words to General, so the
 * search never answers "bedrock" with a pane that has nothing about it.
 */
export function settingsSections({ isSystem = false, ownProvider = false } = {}) {
  const systemPanes = ['general', 'credentials', 'guardrails', 'integrations']
  return SETTINGS_SECTIONS
    .filter((s) => !isSystem || systemPanes.includes(s.id))
    .map((s) => (ownProvider && s.id === 'general'
      ? { ...s, keywords: [...s.keywords, 'provider', ...BUILTIN_PROVIDER_NAMES] }
      : s))
}

/**
 * The pane a URL names: an explicit `section`, else the pane a legacy `tab`
 * aliases to, else General. A value naming no visible pane falls back to the
 * first visible one rather than to a blank pane.
 */
export function resolveSettingsSection(query = {}, sections = SETTINGS_SECTIONS) {
  const ids = sections.map((s) => s.id)
  const fallback = ids.includes(DEFAULT_SECTION) ? DEFAULT_SECTION : ids[0] || null
  const requested = query.section || LEGACY_TAB_SECTIONS[query.tab] || null
  return requested && ids.includes(requested) ? requested : fallback
}

/** Filter the rail by the "Find a setting" box. An empty query keeps every pane. */
export function filterSections(sections, query) {
  const q = String(query || '').trim().toLowerCase()
  if (!q) return sections
  return sections.filter((s) =>
    s.label.toLowerCase().includes(q)
    || s.question.toLowerCase().includes(q)
    || s.keywords.some((k) => k.includes(q))
  )
}
