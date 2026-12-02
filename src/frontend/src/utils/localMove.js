/**
 * The steps that bring in the agents a person already runs in Claude Code on
 * their own machine (trinity-enterprise#1353). The assistant asks for them
 * with a `local-move` card that carries nothing it wrote: every command and
 * the instance's address are written here, so a model can never put a command
 * of its own in front of the person.
 *
 * The person runs them locally: the analysis reads their agents and writes a
 * report they read first; the move shows a plan and waits for their yes, then
 * asks again before deploying here. Secrets stay on their machine: the move
 * leaves real `.env` files behind, and the assistant asks for each agent's
 * credentials in its masked field once the agents are here.
 *
 * `access` is what GET /api/settings/mcp-external-access answered: `true`
 * (on), `false` (off: an outside client is refused until an admin turns it on)
 * or `null` (could not be read: the step stays, worded as a check).
 *
 * `door` is where private access stands on a self-serve instance
 * (trinity-enterprise#1421), from `localMoveDoor`: `'closed'` (Tailscale only:
 * outside access came on with the door, so its step goes, unless an admin
 * turned it off by hand), `'offer'` (public, private access on offer: making it
 * private is recommended first, and the old way still follows) or null.
 * `connectOnly` keeps the steps that connect and drops bringing agents in: the
 * same card, offered by the closed door as "Connect your own agent".
 */
export const MCP_KEYS_PATH = '/settings?tab=mcp-keys'
export const PRIVATE_ACCESS_PATH = '/settings?tab=general#private-access'
export const OWN_AGENT_TITLE = 'Connect your own agent'
export const OWN_AGENT_NOTE = 'Claude Code, or any agent that speaks MCP, on a machine with Tailscale on. It signs in as you and can do what you can do here; keys, credentials and sharing stay in this browser.'

const BEFORE_CLOSED = ['not_asked', 'asked', 'invited', 'accepted', 'proven']

/** The door as the card reads it, from the private-access record, or null. */
export function localMoveDoor(record) {
  if (record?.state === 'closed') return 'closed'
  if (record?.available === true && BEFORE_CLOSED.includes(record.state)) return 'offer'
  return null
}

export const PLUGIN_COMMANDS = Object.freeze([
  '/plugin marketplace add abilityai/abilities',
  '/plugin install agent-dev@abilityai',
  '/plugin install create-agent@abilityai',
  '/plugin install trinity@abilityai',
])

export function localMoveSteps(address, access, { door = null, connectOnly = false } = {}) {
  const steps = []
  if (door === 'offer') {
    steps.push({
      key: 'private',
      title: 'Recommended: make this instance private first',
      text: 'Then only your devices with Tailscale on reach it, and your Claude Code connects over Tailscale with no outside access to turn on. You can also carry on below without it.',
      link: { label: 'Make it private', href: PRIVATE_ACCESS_PATH },
    })
  }
  // Closed: outside access came on with the door, so an unread switch is taken as on.
  if (access !== true && !(door === 'closed' && access !== false)) {
    steps.push({
      key: 'access',
      title: 'Let your Claude Code reach this instance',
      text: access === false
        ? 'Outside access is off on this instance, so your machine would be refused. An admin turns on External MCP access in Settings → MCP Keys.'
        : 'If connecting is refused with external_mcp_access_off, an admin turns on External MCP access in Settings → MCP Keys.',
      link: { label: 'Open MCP Keys', href: MCP_KEYS_PATH },
    })
  }
  steps.push(
    {
      key: 'plugins',
      title: 'In Claude Code on your machine, add the plugins',
      commands: PLUGIN_COMMANDS.slice(),
    },
    {
      key: 'connect',
      title: 'Connect to this instance',
      commands: ['/trinity:connect'],
      text: `When it asks for the address, give it ${address}. It emails a code to the address you sign in with here.`,
    },
  )
  if (connectOnly) return steps
  steps.push(
    {
      key: 'analyse',
      title: 'Look at your agents',
      commands: ['/agent-dev:agent-fleet-analysis ~/path/to/your/agents'],
      text: 'It writes a report on your machine: which agents are worth moving and what each needs. Read it first; nothing moves yet.',
    },
    {
      key: 'move',
      title: 'Move the ones you choose',
      commands: ['/agent-dev:agent-fleet-migrate'],
      text: 'It shows a plan and waits for your yes, then asks again before anything is deployed here. Each agent goes to a GitHub repository of its own first: that needs the GitHub CLI signed in on your machine and a GitHub read token on this instance (Settings → MCP Keys → Personal GitHub Token).',
    },
  )
  return steps
}

export const LOCAL_MOVE_SECRETS =
  'Your .env files and keys stay on your machine. Once your agents are here, I ask for what each one needs in a masked field, never in this chat.'
