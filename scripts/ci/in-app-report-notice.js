/**
 * What the in-app report workflow does when an issue labelled `source:in-app`
 * is opened (abilityai/trinity-enterprise#1729).
 *
 * 1. Hold it out of the backlog until a person has read it. An in-app issue
 *    with no priority label gets `status-incubating`, which every backlog,
 *    roadmap and claim query already leaves out. Triage gives it a priority
 *    and takes the label off; this never removes it.
 * 2. Tell a person about a burst the same day. When BURST_COUNT in-app issues
 *    from the same author open within WINDOW_HOURS, the issue that brought
 *    the count to BURST_COUNT is assigned to the maintainer named in the
 *    repository variable `IN_APP_REPORT_NOTIFY`, which sends them GitHub's
 *    assignment notification. Once one issue in the window is assigned to
 *    them, the window counts as told, so a long burst notifies once.
 *
 * Only labels, numbers, authors, dates and assignees are read. The issue's
 * title and body are never read, logged or evaluated: they are text from
 * whoever filed the report.
 *
 * CommonJS on purpose: `actions/github-script` loads this with `require()`.
 * The decisions are pure functions so a test can run them; `run` does the
 * API calls.
 */

const SOURCE_LABEL = 'source:in-app';
const HOLD_LABEL = 'status-incubating';
const PRIORITY_PREFIX = 'priority-';
const BURST_COUNT = 3;
const WINDOW_HOURS = 24;
const LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$/;

const labelNames = (issue) =>
  ((issue && issue.labels) || []).map((l) => (typeof l === 'string' ? l : l && l.name)).filter(Boolean);

/**
 * Should this issue get the hold label?
 * @returns {{hold: boolean, reason: string}}
 */
function holdDecision(issue) {
  const names = labelNames(issue);
  if (!names.includes(SOURCE_LABEL)) return { hold: false, reason: 'not an in-app issue' };
  if (names.some((n) => n.startsWith(PRIORITY_PREFIX))) return { hold: false, reason: 'already triaged' };
  if (names.includes(HOLD_LABEL)) return { hold: false, reason: 'already held' };
  return { hold: true, reason: 'unread in-app issue' };
}

/**
 * Is this a burst, and whom does it go to?
 * @param {object} p
 * @param {object[]} p.issues   in-app issues (any state) the API returned
 * @param {object}   p.trigger  the issue that was just opened
 * @param {string}   p.notify   the maintainer's GitHub login, or ''
 * @param {Date}     p.now
 * @returns {{action: 'none'|'told'|'tell'|'nobody', count: number, target?: number}}
 */
function burstDecision({ issues, trigger, notify, now }) {
  const cutoff = now.getTime() - WINDOW_HOURS * 3600 * 1000;
  const author = trigger && trigger.user && trigger.user.login;
  const byNumber = new Map();
  for (const i of [...(issues || []), trigger]) {
    if (!i || i.pull_request) continue;
    if (!labelNames(i).includes(SOURCE_LABEL)) continue;
    if (!i.user || i.user.login !== author) continue;
    const created = Date.parse(i.created_at);
    if (!(created >= cutoff)) continue;
    byNumber.set(i.number, i);
  }
  const inWindow = [...byNumber.values()].sort((a, b) => a.number - b.number);
  const count = inWindow.length;
  if (count < BURST_COUNT) return { action: 'none', count };
  const who = LOGIN.test(notify || '') ? notify.toLowerCase() : '';
  if (!who) return { action: 'nobody', count };
  const told = inWindow.some((i) => (i.assignees || []).some((a) => a && String(a.login).toLowerCase() === who));
  if (told) return { action: 'told', count };
  return { action: 'tell', count, target: inWindow[BURST_COUNT - 1].number };
}

async function run({ github, context, core, notify, now = new Date() }) {
  const issue = context.payload.issue;
  const { owner, repo } = context.repo;

  const hold = holdDecision(issue);
  if (hold.hold) {
    await github.rest.issues.addLabels({ owner, repo, issue_number: issue.number, labels: [HOLD_LABEL] });
    core.info(`#${issue.number}: ${HOLD_LABEL} added (${hold.reason})`);
  } else {
    core.info(`#${issue.number}: no hold label (${hold.reason})`);
  }
  if (!labelNames(issue).includes(SOURCE_LABEL)) return;

  const since = new Date(now.getTime() - WINDOW_HOURS * 3600 * 1000).toISOString();
  const issues = await github.paginate(github.rest.issues.listForRepo, {
    owner, repo, labels: SOURCE_LABEL, state: 'all', since, per_page: 100,
  });
  const burst = burstDecision({ issues, trigger: issue, notify, now });
  core.info(`${burst.count} in-app issue(s) from this author in the last ${WINDOW_HOURS} hours`);

  if (burst.action === 'nobody') {
    core.setFailed(
      `${burst.count} in-app issues opened within ${WINDOW_HOURS} hours, and the repository ` +
      'variable IN_APP_REPORT_NOTIFY names no one to tell. Set it to a maintainer\'s GitHub login.'
    );
    return;
  }
  if (burst.action === 'told') {
    core.info('the maintainer was already told about this window');
    return;
  }
  if (burst.action !== 'tell') return;

  const res = await github.rest.issues.addAssignees({
    owner, repo, issue_number: burst.target, assignees: [notify],
  });
  const assigned = ((res && res.data && res.data.assignees) || [])
    .some((a) => a && String(a.login).toLowerCase() === notify.toLowerCase());
  if (!assigned) {
    core.setFailed(
      `${burst.count} in-app issues opened within ${WINDOW_HOURS} hours, but #${burst.target} could ` +
      'not be assigned to the login in IN_APP_REPORT_NOTIFY. Check that it is a maintainer of this repository.'
    );
    return;
  }
  core.notice(`${burst.count} in-app issues within ${WINDOW_HOURS} hours: #${burst.target} assigned to the maintainer on watch`);
}

module.exports = {
  SOURCE_LABEL, HOLD_LABEL, BURST_COUNT, WINDOW_HOURS, holdDecision, burstDecision, run,
};
