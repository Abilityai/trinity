/**
 * Decidable logic behind the ent#582 credential steps (StepClaude, StepKeys)
 * and the Settings → Integrations key fields that reuse them.
 *
 * Format rules and every line of operator copy live here — `vitest.config.js`
 * runs `environment: 'node'` with no component mount, so a rule left in an SFC
 * is one no test can reach (the ent#392 / #2380 / ent#437 rule). Errors name the
 * problem, the fix and an example (design-system principle 17).
 *
 * Twin: `src/backend/services/platform_keys_service.py` and
 * `routers/subscriptions.py::test_subscription_token` hold the same rules and
 * the same words; the server re-checks because it is the boundary.
 */

export const SETTINGS_PATH = 'Settings → Integrations'

const DOCS_PAGE =
  'https://github.com/abilityai/trinity/blob/main/docs/user-docs/credentials/platform-keys.md'

// ent#581 spec comment 2, verbatim (markdown emphasis dropped — plain text).
export const OAT_IN_API_KEY_TAB =
  'That key was rejected. API keys start with sk-ant-api — this one starts with ' +
  'sk-ant-oat, which is a subscription token. Paste it on the Subscription token tab instead.'

// ---------------------------------------------------------------------------
// Claude — the one required credential
// ---------------------------------------------------------------------------

export const CLAUDE_TABS = [
  { id: 'subscription', label: 'Subscription token' },
  { id: 'api_key', label: 'API key' },
]

// trinity-enterprise#1388: the other ways to finish the required step. Both run
// on the OpenCode runtime. Claude stays first and is what the step opens on.
export const MODEL_SOURCE_TABS = [
  ...CLAUDE_TABS,
  { id: 'openrouter', label: 'OpenRouter' },
  { id: 'local', label: 'Local model' },
]

export const MODEL_SOURCE_COPY = {
  openrouter: {
    provider: 'OpenRouter',
    help: 'One key for many models, paid through your OpenRouter account.',
    defaultModel: 'anthropic/claude-sonnet-5',
    modelHelp: 'The model new agents run. Use its id from openrouter.ai/models.',
    providerUrl: 'https://openrouter.ai/keys',
    providerLabel: 'Create a key',
  },
  local: {
    provider: 'the model server',
    help: 'Ollama, or any server with an OpenAI-compatible API that needs no key.',
    defaultModel: '',
    modelHelp: 'A model that server already has, for example qwen3.6:27b.',
    providerUrl: 'https://docs.ollama.com/faq',
    providerLabel: 'Let Ollama accept other machines',
  },
}

const SOURCE_NAMES = { openrouter: 'OpenRouter', local: 'a local model', included: 'the models included with this instance' }

/** The line for an instance that already runs on a source other than Claude. */
export function modelSourceConnected(source) {
  const name = SOURCE_NAMES[source]
  return name
    ? `New agents run on ${name}, with the OpenCode runtime. Continue, or connect another source below.`
    : ''
}

/** What a validated save did. `saved` is the PUT /api/settings/model-source answer. */
export function modelSourceSavedText(saved) {
  const model = saved?.model ? ` with ${saved.model}` : ''
  const existing = existingOpenCodeText(saved)
  if (saved?.default_runtime !== 'opencode') {
    return (
      'Saved. New agents keep running on Claude Code; pick OpenCode when you create an agent to use this ' +
      `model, or change the default in Settings → Agents.${existing}`
    )
  }
  const seeded = saved.model_source === 'claude'
    ? ''
    : ' Agents that came with this install run on Claude Code and stay idle unless you also connect Claude.'
  return `Saved. New agents run on OpenCode${model}.${existing}${seeded}`
}

/**
 * The saved model is the default for every OpenCode agent, so the ones that
 * already exist run on it wherever a turn names no model of its own. The key
 * or address reaches them when they are stopped and started: that start
 * recreates the container. `opencode_agents` is absent on an older backend
 * and null when the server could not count.
 */
function existingOpenCodeText(saved) {
  const count = saved?.opencode_agents
  if (!Number.isInteger(count) || count < 1) return ''
  const who = count === 1 ? 'the 1 agent already on OpenCode' : `the ${count} agents already on OpenCode`
  const them = count === 1 ? 'it' : 'them'
  return ` This model is now also the default for ${who}. Restart ${them} so the new key or address reaches ${them}.`
}

/** `{field, message}` from a refused save; field '' when it belongs to no input. */
export function modelSourceRefusal(error) {
  const detail = error?.response?.data?.detail
  if (detail?.code !== 'model_source_refused') return null
  const field = ['api_key', 'base_url', 'model'].includes(detail.field) ? detail.field : ''
  return { field, message: detail.message || 'That source did not work.' }
}

export const CLAUDE_TAB_COPY = {
  subscription: {
    label: 'Subscription token',
    placeholder: 'sk-ant-oat01-…',
    help:
      'Uses your Claude Pro or Max plan. On a computer with Claude Code signed in to that plan, ' +
      "run 'claude setup-token' and paste the token it prints. No terminal? Use the API key tab.",
    providerUrl: 'https://code.claude.com/docs/en/authentication#generate-a-long-lived-token',
    providerLabel: 'How to get a token',
  },
  api_key: {
    label: 'Anthropic API key',
    placeholder: 'sk-ant-api03-…',
    help:
      'Pay-as-you-go through the Anthropic Console. Create a key in your browser — no terminal needed.',
    providerUrl: 'https://console.anthropic.com/settings/keys',
    providerLabel: 'Create a key',
  },
}

export const CLAUDE_DOCS_URL = `${DOCS_PAGE}#claude`

/** Client-side format check for the Claude step; '' when it passes (or is empty). */
export function claudeCredentialError(tab, raw) {
  const v = (raw || '').trim()
  if (!v) return ''
  if (tab === 'api_key') {
    if (v.startsWith('sk-ant-oat')) return OAT_IN_API_KEY_TAB
    if (!v.startsWith('sk-ant-')) {
      return (
        "That doesn't look like an Anthropic API key. API keys start with sk-ant-api " +
        '(for example sk-ant-api03-…). Create one at console.anthropic.com → API Keys.'
      )
    }
    return ''
  }
  if (v.startsWith('sk-ant-api')) {
    return (
      "That's an API key, not a subscription token. Subscription tokens start with " +
      "sk-ant-oat01- and come from 'claude setup-token'. Paste it on the API key tab instead."
    )
  }
  if (!v.startsWith('sk-ant-oat01-')) {
    return (
      "That doesn't look like a subscription token. Tokens start with sk-ant-oat01- — run " +
      "'claude setup-token' on a computer signed in to your Claude plan and paste what it prints."
    )
  }
  return ''
}

/** The tab a pasted value clearly belongs on instead, or null — powers "Move it there". */
export function claudeTabFor(tab, raw) {
  const v = (raw || '').trim()
  if (tab === 'api_key' && v.startsWith('sk-ant-oat')) return 'subscription'
  if (tab === 'subscription' && v.startsWith('sk-ant-api')) return 'api_key'
  return null
}

/**
 * The name a first-run subscription is registered under. An upsert key: a
 * second token pasted here REPLACES the first for every agent using it, so the
 * copy below says "replace", never "add".
 */
export const FIRST_RUN_SUBSCRIPTION_NAME = 'primary'

/** Shown when the instance already had a Claude credential before this step. */
export const CLAUDE_ALREADY_CONNECTED =
  'This instance already has a Claude credential, so agents can run. Continue, or paste a new one ' +
  `below: a token is saved as the "${FIRST_RUN_SUBSCRIPTION_NAME}" subscription and an API key as ` +
  'the platform key, replacing whatever is saved there now for every agent that uses it.'

/**
 * The line after a validated save. `connectedAgents` is the save response's
 * `connected_agents` (subscription POST / anthropic-key PUT): how many agents
 * that had no Claude credential now use this one. Anything but a count — an
 * older backend, a malformed body — gets wording that claims neither outcome.
 */
export function claudeSavedText(connectedAgents) {
  const later = `Manage it later in ${SETTINGS_PATH}.`
  if (!Number.isInteger(connectedAgents) || connectedAgents < 0) return `Saved. ${later}`
  if (connectedAgents === 0) return `Saved. New agents will use it. ${later}`
  const agents = connectedAgents === 1 ? '1 agent' : `${connectedAgents} agents`
  return (
    `Connected ${agents} that had no Claude credential — running ones restart in the ` +
    `background, which takes about a minute. ${later}`
  )
}

// ---------------------------------------------------------------------------
// The optional keys
// ---------------------------------------------------------------------------

export const KEY_PROVIDERS = {
  github: {
    id: 'github',
    title: 'GitHub access token',
    label: 'Personal access token',
    placeholder: 'ghp_… or github_pat_…',
    enables: 'Lets agents clone private repositories and push their work to GitHub.',
    skipConsequence:
      'Without it, agents use public templates only and cannot push to GitHub.',
    providerUrl: 'https://github.com/settings/tokens/new?scopes=repo&description=Trinity',
    providerLabel: 'Create a token',
    docsUrl: `${DOCS_PAGE}#github-access-token`,
  },
  resend: {
    id: 'resend',
    title: 'Email provider (Resend)',
    label: 'Resend API key',
    placeholder: 're_…',
    enables:
      'Sends the one-time codes for email sign-in — for you and for anyone you share an agent with.',
    skipConsequence:
      'Without it, nobody can sign in with an email code: only the admin password works. No email is sent, and the code is not in the backend log.',
    providerUrl: 'https://resend.com/api-keys',
    providerLabel: 'Create a key',
    docsUrl: `${DOCS_PAGE}#email-provider-resend`,
  },
  gemini: {
    id: 'gemini',
    title: 'Gemini',
    label: 'Gemini API key',
    placeholder: 'AIza…',
    enables: 'Powers voice conversations with agents and generates agent avatars.',
    skipConsequence:
      'Without it, voice is off and agents get no generated avatars — the starter fleet shows initials instead of pictures.',
    providerUrl: 'https://aistudio.google.com/apikey',
    providerLabel: 'Create a key',
    docsUrl: `${DOCS_PAGE}#gemini`,
  },
}

export const KEY_ORDER = ['github', 'resend', 'gemini']

/** Where to do it later — every skip names its destination. */
export function laterHint() {
  return `Skip it for now and add it later in ${SETTINGS_PATH}.`
}

/** Client-side format check for an optional key; '' when it passes (or is empty). */
export function keyFormatError(provider, raw) {
  const v = (raw || '').trim()
  if (!v) return ''
  if (provider === 'github' && !(v.startsWith('ghp_') || v.startsWith('github_pat_'))) {
    return (
      "That doesn't look like a GitHub token. Tokens start with ghp_ or github_pat_ — " +
      'create one at github.com/settings/tokens with the repo scope.'
    )
  }
  if (provider === 'resend' && !v.startsWith('re_')) {
    return "That doesn't look like a Resend API key. Resend keys start with re_ — create one at resend.com/api-keys."
  }
  if (provider === 'gemini' && !(v.startsWith('AIza') || v.startsWith('AQ.'))) {
    return (
      "That doesn't look like a Gemini API key. Keys from Google AI Studio start with AIza or AQ. — " +
      'create one at aistudio.google.com/apikey.'
    )
  }
  return ''
}

// `Name <addr@domain>` or a bare address — the backend's `from_address_domain`.
const FROM_RE = /^(?:[^<>]*<)?\s*[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+\s*>?$/

/** The Resend sender address; '' when it passes. */
export function fromAddressError(raw) {
  const v = (raw || '').trim()
  if (FROM_RE.test(v)) return ''
  return (
    'Enter the address sign-in codes are sent from, on a domain you have verified in ' +
    'Resend — for example noreply@your-domain.com.'
  )
}

/**
 * A placeholder sender (the compose default `noreply@trinity.example.com`, or any
 * `example.com` address) is never a working proposal — Resend refuses it — so the
 * field opens empty rather than pre-filled with something guaranteed to fail.
 */
export function prefillFromAddress(current) {
  const v = (current || '').trim()
  return /@([^@>\s]+\.)?example\.com>?$/i.test(v) ? '' : v
}

/**
 * Reduce a key-test response to what the field shows.
 * `{valid, error?, warning?, verified_domains?, has_repo_access?}` →
 * `{ok, error, warning, field}`. `field` says which input the error belongs
 * under: Resend answers `verified_domains` only once it ACCEPTED the key, so a
 * failure carrying it is about the sender address, not the key.
 */
export function describeKeyTest(provider, result) {
  if (!result || result.valid !== true) {
    return {
      ok: false,
      error: result?.error || "The key couldn't be checked — try again in a moment.",
      warning: '',
      field: provider === 'resend' && Array.isArray(result?.verified_domains) ? 'from' : 'key',
    }
  }
  let warning = result.warning || ''
  if (provider === 'github' && result.has_repo_access === false) {
    warning =
      "This token can't reach your repositories — give it the repo scope (classic) or " +
      'Contents access (fine-grained) so agents can clone and push.'
  }
  return { ok: true, error: '', warning, field: '' }
}

/** One line for a configured key: where it resolves from, masked. */
export function configuredLine(status) {
  if (!status?.configured) return ''
  const where = status.source === 'settings' ? 'saved in Settings' : 'from the server environment'
  return `Configured ${status.masked ? `(${status.masked}) ` : ''}— ${where}.`
}
