/**
 * Private access for a self-serve instance (trinity-enterprise#1420).
 *
 * The person makes the instance answer only over Tailscale. The record of where
 * that stands lives on Trinity's gateway; the instance reads it on every call
 * and the page shows only what it read (`GET /api/enterprise/assistant/private-access`).
 * Everything here turns that record into words. Nothing here keeps a state.
 */

/**
 * How the person answered the card, kept in this browser. Since trinity-enterprise#1505 the card is
 * never offered unprompted: the assistant shows it when the person asks to connect their own agent.
 */
export const PRIVATE_OFFER_KEY = 'trinity-assistant-private-offer'

export function markPrivateOffer(answer) {
  try {
    localStorage.setItem(PRIVATE_OFFER_KEY, answer)
  } catch { /* it may be offered once more; harmless */ }
}

export const OFFER_LABEL = 'Make this instance private'
/** Under the card the assistant shows when the person asked to connect their own agent (ent#1505). */
export const ASKED_NOTE = 'So your own agent can reach it. You can reopen it to the internet in Settings.'
/** Settings' note while the instance is public (ent#1505: a choice for connecting your own agent, not a recommendation). */
export const OFFER_NOTE = 'Makes this instance answer only on your own Tailscale network, so your own agent can reach it. Chat-app connections and webhooks stop while it is private.'
export const MARK = 'Private: Tailscale only'

/** What closing changes and what stops, in three lines, said before the person confirms. */
export const COSTS = [
  'Only your devices with Tailscale on can open this instance, your phone included. A free Tailscale account is enough.',
  'Anything that calls it from the internet stops: Slack, Telegram and WhatsApp connections, webhooks, public chat links, outside MCP clients and other companies\' agents.',
  'The assistant, model calls, mail and scheduled runs keep working. You can reopen it to the internet in Settings.',
]

export const TAILSCALE_DOWNLOAD = 'https://tailscale.com/download'

/**
 * What the person needs before any link is issued (trinity-enterprise#1548), in order, each with how and a direct
 * link: the gateway's one source (trinity-gateway private_steps.py), carried on the record as `prepare` and passed
 * on by the instance only well formed. The assistant is given the same steps. [] when the record carries none.
 */
export function prepareSteps(record) {
  if (!ownTailnet(record) || !Array.isArray(record?.prepare)) return []
  return record.prepare.filter((s) => s && typeof s.title === 'string' && typeof s.how === 'string'
    && typeof s.link === 'string' && s.link.startsWith('https://') && typeof s.link_label === 'string')
}
/** Said under the list: what comes after it, and when the link's 30 minutes start. */
export const PREPARE_THEN = 'Then press Make it private, open the sign-in link it shows and sign in with that same login. The link works for 30 minutes from when it is shown.'

/**
 * The setting HTTPS certificates are switched on at (ent#1548): Tailscale's own link from what `serve` printed
 * (`switch.fix_url`), else the admin console's DNS page from the steps; '' when neither.
 */
export function httpsFixLink(record) {
  const sw = ownTailnet(record) ? record?.switch : null
  if (!sw || sw.fix !== 'https_certificates') return ''
  if (typeof sw.fix_url === 'string' && sw.fix_url.startsWith('https://login.tailscale.com/f/')) return sw.fix_url
  return prepareSteps(record).find((s) => s.key === 'https')?.link || ''
}
export const HTTPS_FIX_LABEL = 'Switch on HTTPS certificates'
/**
 * The host signed in and stays on the person's network, waiting for HTTPS certificates (ent#1548): Tailscale's
 * serve waits for them itself (cmd/tailscale/cli/serve_v2.go), so no new sign-in is needed.
 */
export const NEEDS_HTTPS = 'You signed in, and this instance is on your Tailscale network. Tailscale serves it there only once HTTPS certificates are on for that network: switch them on with the button below (in the admin console, DNS, HTTPS Certificates, Enable HTTPS). This instance waits up to 30 minutes and goes on by itself. You do not sign in again.'

const NAMES = { chat: ['chat connection', 'chat connections'], webhooks: ['webhook', 'webhooks'], public_links: ['public chat link', 'public chat links'] }

/** The warning when something here uses the public door now, or '' when nothing does. */
export function inUseWarning(inUse = []) {
  const parts = (inUse || []).filter((u) => NAMES[u?.kind] && u.count > 0)
    .map((u) => `${u.count} ${NAMES[u.kind][u.count === 1 ? 0 : 1]}`)
  if (!parts.length) return ''
  const list = parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`
  const one = parts.length === 1 && parts[0].startsWith('1 ')
  return `In use here now: ${list}. ${one ? 'It stops' : 'They stop'} working when the public door closes.`
}

/** States in which the pool is doing something: the page reads the record again until it is done. */
export const WORKING = ['asked', 'closing', 'reopening']

/**
 * The own-tailnet method (trinity-enterprise#1456): the instance joins the person's own Tailscale
 * tailnet from a sign-in link it makes itself. `record.switch` is the host's answer: waiting (the
 * link is out), joined (with the instance's address on their tailnet), join_failed, left, error.
 */
export const OWN_TAILNET = 'own_tailnet'
export function ownTailnet(record) {
  return record?.method === OWN_TAILNET
}
export function switchState(record) {
  return ownTailnet(record) ? record?.switch?.state || '' : ''
}
/** The instance's address on the person's tailnet, once it has joined; '' before. */
export function tailnetAddress(record) {
  const url = switchState(record) === 'joined' ? String(record.switch.url || '') : ''
  return url.startsWith('https://') ? url : ''
}
/** Whether the page keeps reading the record: the pool is working, or the sign-in link waits to be used. */
export function stillMoving(record) {
  return WORKING.includes(record?.state) || ['waiting', 'needs_https'].includes(switchState(record))
}
const ON_RECORD = ['not_asked', 'asked', 'invited', 'accepted', 'proven', 'closing', 'closed', 'reopening']

/**
 * Whether there is anything to show: offered, or a record already under way. A door already closed
 * reopens with the switch off; a join under way can always go back to the public address
 * (trinity-enterprise#1505), so its panel never disappears under the person.
 */
export function shown(record) {
  if (!record || !ON_RECORD.includes(record.state)) return false
  return record.available === true || record.state !== 'not_asked'
}

/**
 * Why there is nothing to follow, and what to do, for a card the assistant showed where private access
 * cannot be shown (trinity-enterprise#1505: never an empty card).
 */
export const REPORT_HINT = 'To ask the Trinity team about it, tell me "report a problem".'
export function unavailableWords(record) {
  if (record?.unreachable) return 'Couldn\'t reach Trinity to read where private access stands. Nothing changed. Try again in a moment.'
  if (record?.switch_missing) {
    return `This instance's server is not set up to join your own Tailscale network, so it cannot be made private here yet. Nothing changed: it stays public and works as before. ${REPORT_HINT}`
  }
  return `Private access is not offered on this instance right now, so your own agent cannot connect to it yet. Nothing changed: it stays public and works as before. ${REPORT_HINT}`
}

/** The own-tailnet join can still go back to the public address: asked, under way, or failed, never once the door closes. */
export function canStayPublic(record) {
  return ownTailnet(record) && ['asked', 'invited', 'accepted', 'proven'].includes(record?.state)
}

/** The one setting to change when Tailscale would not serve the instance (the host's `fix`). */
export const HTTPS_FIX = 'Your Tailscale network did not allow HTTPS certificates in time, so Tailscale would not serve this instance there and it went back to its public address. Switch them on (in the Tailscale admin console, open DNS and turn on HTTPS Certificates), then ask for a new sign-in link.'

/** The host's failed join, when it answered after the latest ask (an older failure is not this one). */
export function hostFailure(record) {
  const sw = ownTailnet(record) ? record?.switch : null
  if (!sw || !['join_failed', 'error'].includes(sw.state)) return null
  const at = Date.parse(sw.at || '')
  const since = Date.parse(record?.updated_at || '')
  if (Number.isFinite(at) && Number.isFinite(since) && at < since) return null
  return sw
}

/** What Tailscale printed when it would not serve the instance, as the host kept it; '' when nothing. */
export function tailscaleSaid(record) {
  const sw = hostFailure(record)
  return sw?.said ? String(sw.said).slice(0, 600).trim() : ''
}

/* The reasons the host's switch (scripts/deploy/tailnet-switch.sh) writes, where the words depend on them. */
export const LINK_NOT_USED = 'the login link was not used in time'
export const NO_LOGIN_LINK = 'tailscale gave no login link'
export const NOT_SERVED = 'tailscale could not serve this instance on the tailnet'
// trinity-enterprise#1510: the login ended before the person signed in, and the two ways it can.
export const LOGIN_STOPPED = 'tailscale stopped waiting for the sign-in'
export const WENT_HOME = 'the host went back to its starting tailnet while the link waited'
// Signed in at the window's end, and tailscale never ran on the new profile in the grace: serving never ran.
export const NOT_STARTED = 'the sign-in went through but tailscale did not start on the new tailnet in time'
// The sign-in went through, with an account on the network the instance already starts on (walk of 2026-12-06):
// Tailscale kept it there under that account. Not "went back", and serving never ran.
export const SAME_TAILNET = 'you signed in to the network this instance was already on; sign in with your own Tailscale account'

/** A failed join in words that say which part failed: the sign-in, the serving after it, or the host. */
export function failureWords(failure) {
  const reason = String(failure?.reason || '').slice(0, 200)
  const again = 'You can ask for a new sign-in link.'
  if (!reason || reason === LINK_NOT_USED) return `The sign-in link was not used in time. ${again}`
  if (reason === NO_LOGIN_LINK) return `The sign-in did not finish: ${reason}. ${again}`
  if (reason === LOGIN_STOPPED) return `The sign-in did not finish: Tailscale on this instance stopped waiting for it. ${again}`
  if (reason === WENT_HOME) return `The sign-in did not finish: this instance went back to its own network while the link waited. ${again}`
  if (reason === SAME_TAILNET) return 'You signed in to the network this instance was already on. Sign in with your own Tailscale account: ask for a new sign-in link.'
  if (reason === NOT_STARTED) return `You signed in, but Tailscale on this instance did not start on your tailnet in time. ${again}`
  if (reason === NOT_SERVED || failure?.said) return `You signed in, but Tailscale could not serve this instance on your tailnet. ${again}`
  return `Connecting did not work: ${reason}. ${again}`
}

/**
 * The host's Tailscale key on the person's tailnet (trinity-enterprise#1537). The host signs in
 * interactively, so its key expires on that tailnet's schedule: 180 days unless the tailnet sets a
 * shorter time. When it expires Tailscale disconnects the machine. Nobody is prompted, and only a
 * new sign-in on the host brings it back, which the person cannot do from here. Only the tailnet's
 * admin can turn expiry off for one machine, in the admin console. Said once at the join; the panel
 * warns ahead of the expiry the host reports (`switch.key_expiry`, '' when the key does not expire).
 */
const KEY_EXPIRY_FIX = 'switch off key expiry for it in your Tailscale admin console (Machines, this machine\'s menu, Disable key expiry)'
export const KEY_EXPIRY_NOTE = `Tailscale disconnects this machine when its key expires, by default after 180 days; to stop that, ${KEY_EXPIRY_FIX}.`
export const KEY_WARN_DAYS = 30
const DAY_MS = 24 * 60 * 60 * 1000

/** The warning about the host's key, or '' when it is far off, not known, or does not expire. */
export function keyExpiryWarning(record, now = Date.now()) {
  if (switchState(record) !== 'joined') return ''
  const at = Date.parse(String(record.switch.key_expiry || ''))
  if (!Number.isFinite(at)) return ''
  const date = new Date(at).toISOString().slice(0, 10)
  const back = 'Only a new sign-in on the server itself brings it back, and that cannot be done from here.'
  const shut = ['closing', 'closed', 'reopening'].includes(record.state)
  const after = shut ? ' Its public door is closed, so nobody can open it until the Trinity team reopens it.' : ''
  if (at <= now) return `This instance's Tailscale key expired on ${date}, so Tailscale disconnected it from your Tailscale network. ${back}${after}`
  const days = Math.ceil((at - now) / DAY_MS)
  if (days > KEY_WARN_DAYS) return ''
  return `This instance's Tailscale key expires on ${date}, in ${days} ${days === 1 ? 'day' : 'days'}. Then Tailscale disconnects it from your Tailscale network. ${back}${after} To stop that, ${KEY_EXPIRY_FIX}.`
}

/** Whether the "Make it private" offer stands: available and still public, not yet asked. */
export function offerable(record) {
  return record?.available === true && record.state === 'not_asked'
}

/** The close button is only ever live once the gateway records the proof. */
export function canClose(record) {
  return record?.available === true && record.state === 'proven'
}

export function isClosed(record) {
  return record?.state === 'closed'
}

/**
 * One line per step, from the record: install Tailscale, open the invitation,
 * check my connection, close the public door. Each is
 * `{ key, title, status, text }` with status done | current | waiting | todo.
 */
export function steps(record) {
  const state = record?.state
  const order = ['not_asked', 'asked', 'invited', 'accepted', 'proven', 'closing', 'closed']
  const at = state === 'reopening' ? order.indexOf('closed') : order.indexOf(state)
  const proven = at >= order.indexOf('proven')
  const invited = at >= order.indexOf('invited')
  // Taken, not merely read: a link read a moment ago is still the person's step now.
  const read = proven || state === 'accepted'

  const install = { key: 'install', title: 'Install Tailscale and sign in', status: proven ? 'done' : invited || state === 'asked' ? 'current' : 'todo',
    text: proven ? '' : 'On each device you use. A free personal account is enough.' }
  const invite = { key: 'invitation', title: 'Open your invitation',
    status: read ? 'done' : state === 'asked' ? 'waiting' : invited ? 'current' : 'todo',
    text: read ? '' : state === 'asked' ? 'Trinity is preparing your invitation. This takes under a minute.' : invited ? 'Shown once, here. Open it and accept, signed in to Tailscale.' : '' }
  const check = { key: 'check', title: 'Check my connection', status: proven ? 'done' : invited ? 'current' : 'todo',
    text: proven ? '' : invited ? 'With Tailscale on, open this instance through Tailscale in this browser, then press Check.' : '' }
  const close = { key: 'close', title: 'Close the public door',
    status: state === 'closed' ? 'done' : ['closing', 'reopening'].includes(state) ? 'waiting' : proven ? 'current' : 'todo',
    text: state === 'closing' ? 'Closing. In about a minute this address works only with Tailscale on.'
      : state === 'reopening' ? 'Reopening to the internet. This takes about a minute.'
        : state === 'closed' ? MARK : '' }
  if (ownTailnet(record)) ownTailnetWords(record, install, invite, check)
  return [install, invite, check, close]
}

/** The invitation and check steps on the own-tailnet method: a sign-in link, then a new address. */
function ownTailnetWords(record, install, invite, check) {
  const state = record.state
  const host = switchState(record)
  const address = tailnetAddress(record)
  const proven = ['proven', 'closing', 'closed', 'reopening'].includes(state)
  const invited = state === 'invited' || state === 'accepted'
  // ent#1548: the person's own computer on the same network, with the same login (Tailscale keeps one account
  // signed in on a device at a time, kb/1225).
  install.title = 'Tailscale on this computer, signed in'
  if (install.text) install.text = 'With the same personal login you use on the sign-in link below. While it is signed in, this computer is on no other Tailscale network.'
  invite.title = 'Connect this instance to your tailnet'
  if (proven || host === 'joined') {
    invite.status = 'done'
    invite.text = ''
  } else if (host === 'needs_https') {
    invite.status = 'current'
    invite.text = NEEDS_HTTPS
  } else if (hostFailure(record)) {
    // trinity-enterprise#1505: never a "preparing" that does not end. The host said why; a new link can be asked for.
    const failure = hostFailure(record)
    invite.status = 'current'
    invite.text = failure.fix === 'https_certificates' ? HTTPS_FIX : failureWords(failure)
  } else if (state === 'asked') {
    invite.status = 'waiting'
    invite.text = 'Trinity is preparing your Tailscale sign-in link. This takes a few seconds.'
  } else if (invited && !host) {
    invite.status = 'current'
    invite.text = 'The sign-in link is no longer waiting. Ask for a new one.'
  } else if (host === 'waiting' && signingIn(record)) {
    invite.status = 'current'
    invite.text = `${SIGNING_IN} ${KEY_EXPIRY_NOTE}`
  } else if (host === 'waiting') {
    invite.status = 'current'
    invite.text = `Open the link and sign in with your personal login, the same one as on this computer, then press Connect. If you have no Tailscale account yet, signing in there creates one. The link works for 30 minutes from when it is shown. ${KEY_EXPIRY_NOTE}`
  } else if (invited) {
    invite.status = 'current'
    invite.text = 'The sign-in link was not used in time.'
  }
  if (!proven) {
    check.status = address ? 'current' : 'todo'
    check.text = address
      ? 'With Tailscale on, open this instance at its new address in this browser, sign in there and press Check. The first visit can take 10 to 20 seconds.'
      : ''
  }
}

/**
 * trinity-enterprise#1510: the host waits on a sign-in link this instance has already handed out
 * (`invitation: 'read'`). The sign-in is under way on the Tailscale page the person opened; a page that does not
 * hold the link says so instead of offering it again.
 */
export const SIGNING_IN = 'Signing in: finish it on the Tailscale page you opened. This updates by itself once you have signed in.'
export const SIGNING_IN_LOST = 'Closed that page? Go back to the public address below, then ask again for a new sign-in link.'
export function signingIn(record) {
  return switchState(record) === 'waiting' && record?.invitation === 'read'
}

/** A failed pool step, in words, from the record's `reason`; '' when none. */
export function failedWords(record) {
  if (!record?.reason) return ''
  const what = { not_asked: 'Preparing the invitation', proven: 'Closing the public door', closed: 'Reopening' }[record.state]
  return `${what || 'The last step'} did not finish: ${String(record.reason).slice(0, 200)}. You can try again.`
}

/** What the assistant is told about it, in plain words, so it says the same. */
export function privateLine(record, what) {
  const where = record?.state === 'closed' ? 'private (Tailscale only)'
    : record?.state === 'proven' ? 'still public, with the person\'s Tailscale connection checked'
      : record?.state ? `still public (private access: ${record.state.replace('_', ' ')})` : 'public'
  return `${what} This instance is ${where}.`
}
