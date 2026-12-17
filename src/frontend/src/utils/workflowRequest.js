/**
 * trinity-enterprise#1749 — the two requests a workflow run raises: approve a
 * waiting step (`workflow_approval`) and retry-or-cancel a stopped run
 * (`workflow_stop`). The platform writes the decision in words in the title
 * and question; the structured `proposal` carries the ids for machines. The
 * Workspace Inbox card reads it here: whether an ask is one of the two, the
 * answer word a person reads for an option, and the run page to link.
 *
 * Proposal values are platform-written but travel through the ask payload, so
 * nothing here trusts them as a URL: only a path of the run page's own shape
 * is ever linked.
 */

export const WORKFLOW_REQUEST_KINDS = Object.freeze(['workflow_approval', 'workflow_stop'])

const RUN_PATH = /^\/enterprise\/workflows\/[A-Za-z0-9][A-Za-z0-9_-]*\/runs\/\d+$/
const SLUG = /^[A-Za-z0-9][A-Za-z0-9_-]*$/

export function isWorkflowRequest(ask) {
  const p = ask?.proposal
  return !!p && typeof p === 'object' && WORKFLOW_REQUEST_KINDS.includes(p.kind)
}

/** An option as the person reads it: the word with a capital. The value sent stays the option. */
export function workflowOptionWord(option) {
  const s = typeof option === 'string' ? option : ''
  return s ? s[0].toUpperCase() + s.slice(1) : s
}

/** The run page for this request, or null: `run_path` when it is a run page, else built from slug + number. */
export function workflowRunPath(ask) {
  if (!isWorkflowRequest(ask)) return null
  const p = ask.proposal
  if (typeof p.run_path === 'string' && RUN_PATH.test(p.run_path)) return p.run_path
  const n = p.run_no
  if (typeof p.workflow_slug === 'string' && SLUG.test(p.workflow_slug) && Number.isInteger(n) && n >= 0) {
    return `/enterprise/workflows/${p.workflow_slug}/runs/${n}`
  }
  return null
}

/**
 * Can this reader open the run page? A platform account above the
 * Workspace-only rung (the run API refuses `user` with `workspace_only`). A
 * Workspace client has no platform account. The entitlement is not read here:
 * the Workspace must not call the operator feature-flags route (#837), and the
 * run page's route already requires `workflow_runs`. The server still decides;
 * this only keeps a link a reader could never follow off the card.
 */
export function canOpenWorkflowRun(role) {
  return typeof role === 'string' && role !== '' && role !== 'user'
}

/**
 * trinity-enterprise#1749 follow-up — the sentence a workflow approval request
 * holds for the one person who cannot approve it (the run's starter, when the
 * step it releases cannot be undone), or null. The platform names that person
 * (`not_approvable_by`) and writes the words (`not_approvable_text`); the
 * request's own text is one text for every addressee, so this is how that one
 * person is told before they press anything. The server still refuses an
 * approval from them; this only says so first.
 */
export function workflowStarterNotice(ask, viewerEmail) {
  if (!isWorkflowRequest(ask) || ask.proposal.kind !== 'workflow_approval') return null
  const { not_approvable_by: who, not_approvable_text: text } = ask.proposal
  if (typeof who !== 'string' || typeof text !== 'string' || !who || !text) return null
  if (typeof viewerEmail !== 'string' || who.toLowerCase() !== viewerEmail.trim().toLowerCase()) return null
  return text
}
