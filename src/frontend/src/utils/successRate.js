/**
 * The frontend's reading of a success rate (#5127).
 *
 * The backend rates FINISHED runs only: success / (success + failed). A
 * running, queued, skipped or cancelled run is in neither part, and a window
 * with no finished run has no rate. That arrives as `null`, and a surface
 * shows it as unavailable ("—"), never as 0%.
 */

// A run that finished without succeeding. `error` is the older spelling.
export const FAILED_STATUSES = ['failed', 'error']

/** Whole-number percent for a rate on the 0–100 scale, or null when there is none. */
export function ratePercent(rate) {
  if (rate === null || rate === undefined || rate === '') return null
  const n = Number(rate)
  return Number.isFinite(n) ? Math.round(n) : null
}

/** "87%" or "—". */
export function rateLabel(rate) {
  const percent = ratePercent(rate)
  return percent === null ? '—' : `${percent}%`
}

/** The same rule over a list of runs the page already holds: percent or null. */
export function finishedSuccessPercent(runs) {
  let success = 0
  let failed = 0
  for (const run of runs || []) {
    if (run?.status === 'success') success += 1
    else if (FAILED_STATUSES.includes(run?.status)) failed += 1
  }
  const finished = success + failed
  return finished ? Math.round((success / finished) * 100) : null
}
