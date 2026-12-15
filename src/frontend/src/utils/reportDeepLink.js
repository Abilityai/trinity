// Report deep links: `/agents/:name?tab=reports&report=<id>` and
// `/operations?tab=reports&report=<id>` open one report. Pure helpers, so a
// link a store, a panel or a router-link builds is the same link.

// The report id a route asks for, or '' when it names none. Only a single
// string counts: a repeated `?report=a&report=b` names no one report.
export function reportDeepLinkId(query) {
  const raw = query?.report
  return typeof raw === 'string' ? raw.trim() : ''
}

// The agent Reports-tab link that opens one report.
export function agentReportPath(agentName, reportId) {
  const q = new URLSearchParams({ tab: 'reports', report: reportId }).toString().replace(/\+/g, '%20')
  return `/agents/${encodeURIComponent(agentName)}?${q}`
}
