/**
 * The browser-tab label for a route (#1418), named after the instance's short
 * product name (BRANDING-001; "Trinity" when unbranded).
 */
export function routeTitle(label, brandName = 'Trinity') {
  return label ? `${brandName} — ${label}` : `${brandName} — Agent Orchestration`
}
