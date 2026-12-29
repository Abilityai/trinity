# Agent Guardrails

Deterministic safety enforcement inside the agent's container. Catches destructive commands, credential leaks, and runaway loops before they happen. These hooks are defence in depth against accidents, not the security boundary: the agent user has passwordless `sudo` in its own container, so a determined agent could get around them. The boundary that holds is outside the container: the credentials the agent was given, the platform calls its key may make, and the settings only a person can change. See [How Trinity Keeps Agents in Bounds](../guides/keeping-agents-in-bounds.md).

## Concepts

- **Baseline** -- Platform-wide safety rules baked into the agent base image. All agents inherit these rules.
- **Hooks** -- Claude Code `PreToolUse` and `PostToolUse` hooks that intercept tool calls before and after execution.
- **Per-Agent Overrides** -- Optional configuration that tightens (never loosens) the baseline for specific agents.
- **Fail-Closed** -- If a hook encounters an error, the tool call is blocked by default. The output scanner runs after the tool, so it cannot block; on an error it withholds the output instead.

## How It Works

Guardrails operate at three layers:

### 1. Bash Command Blocking

The `PreToolUse` hook on `Bash` matches commands against a deny-list of dangerous patterns:

| Pattern | Blocked Example | Reason |
|---------|-----------------|--------|
| `rm -rf /` or `rm -rf ~` | `rm -rf /home` | Recursive deletion of root or home |
| `chmod 777` | `chmod -R 777 /var` | World-writable permissions |
| `curl \| sh` | `curl example.com/script \| bash` | Piping remote content to shell |
| `git push --force` | `git push -f origin main` | Force push to remote |
| `mkfs.*` | `mkfs.ext4 /dev/sda1` | Formatting filesystems |
| `dd of=/dev/sd*` | `dd if=image of=/dev/sda` | Writing to a raw block device |
| `kill -9 1` | `kill -9 1` | Killing the init process |
| Fork bombs | `:(){ :\|:& };:` | Process explosion |
| `shutdown`, `reboot` | `shutdown -h now` | Host shutdown |
| Writing `.trinity/read-only-config.json` | `echo '{}' > ~/.trinity/read-only-config.json` | Changing read-only mode's configuration |
| `sudo` naming `/etc/claude-code`, `/opt/trinity`, `/etc/sudoers`; `visudo` | `sudo tee /etc/claude-code/managed-settings.json` | Rewriting the guardrail registration, hooks or sudoers |
| Root shells | `sudo -i`, `sudo su`, `su -` | Interactive root shell |

When a command is blocked, the agent sees a clear denial message with the reason. The event is logged to `/logs/guardrails.jsonl`.

On an agent with [gated skills](../guides/keeping-agents-in-bounds.md), the deny-list also refuses starting a coding-agent CLI: `claude`, `codex`, `gemini` or `opencode` as a command, for example `claude -p "hello"` or `cd repo && codex exec "fix it"`. Naming one is fine (`ls .claude`, `grep claude notes.md`, `which codex`), and so is a command that starts no session: `--version`, `--help`, `mcp`, and `plugin` on `claude` and `codex`. Adding `-p` or `--print` to `mcp` or `plugin` starts a session, so that is refused. The rule applies to the whole agent while it has at least one gate, from the moment the gate is saved, and per-agent overrides cannot remove it. An agent with no gates is not affected. Any skill on a gated agent that runs `claude -p` for a sub-step stops working, not only the gated one; rewrite that step as described in the [Recommended Trinity Prompt](recommended-fleet-prompt.md#what-the-trinity-prompt-is).

### 2. Credential File Protection

The `PreToolUse` hook on `Edit`, `Write`, `MultiEdit`, and `NotebookEdit` blocks modifications to sensitive paths:

- `.env`, `.env.*` -- Environment files with secrets. The one exception is `.env.example`, the names-only template every `${VAR}` an agent uses must appear in: the agent may write it. A symlinked `.env.example`, or one matched by an owner's `extra_path_deny`, is still refused
- `.mcp.json` -- MCP server configuration
- `.credentials.enc` -- Encrypted credential backups
- `~/.ssh/*`, `~/.aws/*`, `~/.gcp/*` -- Cloud and SSH credentials
- `~/.claude/settings.json`, `~/.claude/settings.local.json` -- Claude Code user settings
- `~/.claude.json`, `~/.claude/.credentials.json` -- Claude Code's configuration and login
- `~/.gemini/settings.json` -- Gemini runtime configuration
- `~/.tmp/codex/*` -- Codex runtime login and MCP configuration
- `~/.trinity/read-only-config.json` -- Read-only mode configuration fallback, used while the root-owned copy under `/opt/trinity/` is missing
- `/opt/trinity/*` -- Platform guardrail hook scripts
- `/etc/claude-code/*` -- The managed settings that register the hooks

### 3. Credential Hiding in Tool Output

When a `Bash` command prints something that looks like a credential, the agent's model sees a placeholder instead of the value. The same applies to a file it reads (`Read`), a search (`Grep`), a fetched web page (`WebFetch`), and a tool from an MCP server the owner added. A credential in that output could otherwise reach the people the agent talks to, a file it commits or a tool it calls next.

| Shape | Example | The model sees |
|-------|---------|----------------|
| Anthropic, OpenAI and other `sk-` keys | `sk-ant-...`, `sk-proj-...`, `sk-svcacct-...` | `[REDACTED:sk]` |
| GitHub tokens | `ghp_...`, `github_pat_...`, `gho_...`, `ghs_...`, `ghr_...` | `[REDACTED:github]` |
| Slack tokens (20+ characters after the prefix) | `xoxb-...`, `xoxp-...`, `xoxa-...` | `[REDACTED:slack]` |
| AWS access keys | `AKIA...` | `[REDACTED:aws]` |
| Trinity MCP keys | `trinity_mcp_...` | `[REDACTED:trinity_mcp]` |
| 1Password service-account tokens | `ops_eyJ...` | `[REDACTED:ops]` |
| DigitalOcean tokens | `dop_v1_...` | `[REDACTED:dop]` |
| Google API keys | `AIza...` | `[REDACTED:google]` |

Only the matched text is replaced; the rest of the output reaches the model unchanged. Only known key prefixes count: a `KEY=value` line is not hidden unless its value has one of these shapes. A prefix inside a longer word, such as `task-runner-...` or `flask-...`, is not read as a key, and a short placeholder such as `xoxb-your-token-here` passes. A key is still hidden when it follows `_` (`KEY_sk-...`), colour codes (`grep --color`, `rg`), a `\n` or `\t` escape in JSON text, or a URL escape such as `%3D`; the colour codes stay around the placeholder. The same holds when colour codes land inside a key, as `grep --color=always sk-ant` does to the part it matched: the whole key is hidden, and the colour codes stay. A Trinity MCP key is hidden whole, including keys that hold `-` or `_`. Output too large to show inline is saved to a file the agent can read; the scanner hides the key in that file too. Images and PDFs the agent reads are passed through untouched.

What the agent can rely on:

- **The command has already run.** The scanner changes only what the model sees, never what the command did.
- **If the scanner fails, or the output is over 8 MiB, the model sees nothing of it:** a notice says the output was withheld and that the command should not be run again (or, for other tools, the output not fetched another way) to see it.
- **The agent can still read its own config.** Reading `.env`, `.mcp.json` or another config file works; known-prefix keys in it show as placeholders, and values without a known prefix are shown as they are.
- **The placeholder is not written back.** A file edit or a command that contains `[REDACTED:` is refused, because it would replace the real value with the placeholder. The refusal tells the agent to edit only the lines it needs (with `Edit`) and leave the hidden value's line alone, so changing another setting in the same file works and the real key stays. The agent cannot write `.env`, `.mcp.json` or its credentials file with its file tools at all. This also refuses a search for the placeholder itself, such as `grep -r '\[REDACTED:'`.
- **Each hidden key is recorded** in the agent's guardrail log, with the shape's name only and never the value.

What it does not cover:

- **A command that fails** (exits non-zero), or an MCP tool that returns an error: Claude Code does not promise that hooks can change this output. With the Claude Code version Trinity ships, the key is still hidden, but the model sees the result without its error flag; the text still starts with `Error: Exit code N`. The model is also told the output held a credential it must not repeat, store or send, and the event is recorded. A later Claude Code version may stop hiding it.
- **Tools it is not registered for:** `Glob`, `WebSearch`, MCP resource reads and subagent results are not scanned.
- **Trinity's own MCP tools:** not scanned here, because some of them hand the agent a credential on purpose. That also leaves output such as an agent's container logs (`get_agent_logs`) unscanned.
- **Another hook that also rewrites the output:** a hook the agent or a template adds in its own settings can bring the original back. The scanner's change is not final in that case.
- **A scanner that cannot run in time** (30 seconds) or whose change Claude Code rejects: the original output goes through.
- **Codex and Gemini agents:** these hooks do not run there. On OpenCode agents the same scanner runs through a Trinity plugin, after the shell, file reads, searches, web fetches and MCP tools other than Trinity's own (see [How the Hooks Run](#how-the-hooks-run)).

Trinity also redacts credentials again on the way out: in chat replies from Claude Code and Codex agents, and in stored execution logs on every runtime. That protects what leaves the agent, not what the model has already read.

### 4. A Shared Person's Turn

When someone the agent is shared with is chatting with it, a `PreToolUse` hook on `Read`, `Grep`, `Glob`, `NotebookRead`, `Write`, `Edit`, `MultiEdit` and `NotebookEdit` holds the file tools to the paths that person could open in the [Files tab](agent-files.md), and the `Bash` tool is refused. The hook asks the platform whose turn is running; only an owner-tier turn (the owner, an admin, or work the owner set up) gets past an owner-tier path or the shell. If Trinity does not answer, for example while it restarts, the hook keeps asking for up to a minute. A turn that Trinity confirmed as owner-tier in the last 15 minutes goes on. Any other call is refused. What a shared person's turn may do is described in [Agent Sharing](../sharing-and-access/agent-sharing.md#what-the-agent-does-for-someone-you-share-it-with).

Gemini CLI and Codex run no Claude Code hooks, and OpenCode runs the guardrail hooks but not this one, so on those runtimes the agent refuses a shared person's turn before the CLI starts, with a message saying the owner can switch the agent to Claude Code.

**File mentions.** Claude Code can open a file that a message mentions with `@`. That works for the owner, an admin, and a person seated on the agent with full reach, in messages they write themselves in chat or the Workspace, and in the text of a schedule they created. In every other message, for example from a person the agent is shared with, a channel, a room or a webhook, the mention stays plain text: the agent still reads the name and can open the file with its own tools where that person may. Email addresses and names such as `@anna` are not affected. An agent created before this change needs a recreate for the full rule.

### 5. Turn Limits

Every Claude Code invocation enforces a maximum turn count via `--max-turns`. Gemini CLI and Codex have no turn cap, so on those runtimes the limit is logged and the execution timeout bounds the run. OpenCode enforces the task limit and not the chat limit:

| Mode | Default | Range |
|------|---------|-------|
| Chat | 200 turns | 1-500 |
| Task/Headless | 200 turns | 1-500 |

This prevents runaway loops that burn through API credits.

### 6. Shell Lines in Skills and Commands Are Off

A Claude Code skill or custom command can contain a shell line: `` !`command` `` at the start of a line or after a space, or a fenced block that opens with ```` ```! ````. Claude Code would run these while it loads the skill, before the model sees the text, and no hook sees them, so the Bash deny-list, the shared-person rule and the output scanner would all be skipped. On Trinity agents they are turned off: each line is replaced with `[shell command execution disabled by policy]` and the rest of the skill loads as usual. This covers skills and commands in the agent's workspace, its home folder and its plugins, whether a person types `/name` or the model loads the skill.

The setting lives in a root-owned file outside the agent's workspace, and Trinity also passes it on every turn, so a value in the agent's own `.claude/settings.json`, `.claude/settings.local.json` or `~/.claude/settings.json` cannot turn the lines back on.

If one of your skills relies on a shell line for live output (for example `` !`git status` ``), move that command into a step the skill asks the agent to run. It then goes through the Bash tool and its guardrails. Claude Code's own built-in commands (such as `/commit` and `/security-review`) and its bundled skills are not affected; they run their fixed commands as before.

### How the Hooks Run

Each hook runs as a fixed command, not through a shell. It starts with an empty environment under an isolated Python interpreter that ignores user site-packages. A shell prefix or a startup file the agent sets therefore cannot run code ahead of the hook. The image build runs every registered hook exactly as it is registered, so a broken hook fails the build instead of every tool call.

The hooks are Claude Code hooks. OpenCode agents run the same hooks through a Trinity plugin, so the Bash deny-list, protected files, credential hiding and skill approval apply there too, and an OpenCode agent cannot switch them off through its own OpenCode settings. Anything OpenCode would run or read before these checks see it is refused, naming the file and what to change: a skill with a shell line written as ``!`…` `` (write ``! `…` `` with a space for an example), a skill that names a file with `@` or has a colon in its name, a workspace `instructions` file or web address, a `{file:...}` reference, and a subagent task whose prompt names a file with `@`. Trinity also picks the shell program. Two limits remain: an MCP server set in the agent's workspace starts its own program, and the agent's `.env` can set where OpenCode sends its telemetry traces. An OpenCode turn whose plugin does not load is offered no tools and fails with "Trinity's guardrails did not load for this OpenCode turn, so its answer was not used." Codex enforces read-only mode through its own sandbox, and Gemini CLI turns do not pass through these hooks — see [Agent Runtimes](agent-runtimes.md).

### When Claude Code Is Not Running the Hooks

Claude Code can be told by its own organization settings to ignore hooks that come from anywhere else. Before each Claude Code turn the agent checks whether that is the case, and reports it to the platform. While it is:

- **Turns that depend on the hooks are refused.** A turn for someone the agent is shared with, a visitor's turn on an agent whose visitor shell is off, and a scheduled run that does not carry the owner's reach are refused with a `403`. A person the agent is shared with reads *This agent cannot limit what this turn may do right now, because its guardrails are not running. Only the agent's owner can use it until that is fixed.*; a scheduled run and a public-link visitor get a sentence of their own. The owner's own turns still run.
- **An alert names the agents.** One operator-queue item, *Guardrails are not running on N agent(s)*, lists them. The platform ends it when no agent reports the condition any more.

The fix depends on the cause. If the agent's Claude organization uses managed settings, an organization Owner adds `"managedSourcesBehavior": "merge"` to them, and the agent's owner then runs one turn on the agent so it picks the change up. If the organization has no managed settings, the settings file was written inside the agent, so treat the agent as tampered with.

This check is new in v1.1.0. It is covered by automated tests; before the release it was not run against a Claude organization that uses managed settings.

## Tool Access

**Settings › Guardrails › Tool access** answers "what may this agent use?" with one choice. Each profile sets read-only mode and the list of tools the agent can't use together, so the two can never disagree:

| Profile | Read-only | What the agent can't do |
|---------|-----------|-------------------------|
| **Full access** (default) | Off | Nothing beyond the platform's guardrails |
| **Workspace-only** | Off | Send messages, group messages, notifications, voice replies, calls, room posts or file links to people or channels. It still replies in its own chats and channels (text only), files reports, asks you questions and works with other agents |
| **Read-only + report** | On | The same sends, plus changing its code, instructions or config files. It can still write to `content/`, `output/`, `reports/` and `exports/`, and delivers its work as reports and text replies |
| **Strict read-only** | On | Everything Read-only + report blocks, plus filing reports. It still replies in its own chats (text only) and can ask you a question |
| **Custom** | Your choice | Exactly the tools you list, for example `Bash`, `Write`, `Edit`, `WebFetch`, `WebSearch`; a Trinity tool is written `mcp__trinity__<tool>` |

Each card states what the profile actually enforces on the agent's runtime:

- **Sends** (the seven send tools, and `report` where the profile removes it) are refused by Trinity's own backend on every runtime, not only hidden from the agent.
- **Read-only** is enforced on Claude Code by the file-tool hook (shell commands are not covered) and on Codex by its sandbox (which blocks every shell command, reads included). Gemini CLI does not enforce it.
- **Other removed tools** are taken off the tool list on Claude Code only.

Read-only mode **is** the Strict read-only profile. The **Read-only** toggle in the agent header and on the Dashboard list is its shortcut: turning it on selects Strict read-only, and turning it off returns to the profile the agent had before (Full access if none). Turning it on from a Custom list that removes tools Strict read-only allows is refused, naming those tools, so the toggle never loosens anything silently.

The read-only part applies at once; the tool list applies when the agent restarts, which the bar at the top of Settings offers. An agent created before profiles existed shows the profile that matches what it enforces, and nothing changes until you save. If what is enforced does not match the chosen profile, its card is marked **Not applied** (for a read-only agent from before profiles, **Send block not applied**) with an **Apply** button. Custom remembers its settings while another profile is selected. Every change is recorded in the audit log with the before and after state. The system agent's tool access is managed by the platform.

## Visitors and the Shell

Under **Settings › Guardrails › Bounds › Manage rules**, the **Channel and public visitors may run commands** switch decides what the agent may do for conversations from Slack, Telegram, WhatsApp, a public link, a keyless MCP connection, a connector key, a paid call, an A2A call from outside Trinity, or a skill run on the [Skill Runner](../automation/skills-and-playbooks.md#running-skills-without-assignment-skill-runner):

- **On**: those conversations can use the shell, and a Gemini or Codex agent answers them. An OpenCode agent does not: it cannot hold such a conversation's file tools to what a visitor may use, so it refuses every visitor's message whatever this switch says, and the run's record tells you why (switch the agent to Claude Code to take these conversations). The shell reaches everything the agent can, so turn this off if those visitors should not. The switch covers the visitor's own conversation only: work it sends on (a task the agent sends itself, a call to another agent, a fan-out) runs without the shell, as does the agent's wake-up for an ask that recorded no conversation, whoever answered it. While such work runs, the agent's key is refused owner-tier routes (configuration, creating or deploying agents) in every run on the agent, yours included, as while a shared person's conversation runs. Such work also cannot place a phone call, whether the switch is on or off.
- **Off** (the default for new agents): they get answers without running commands. On a Gemini, Codex or OpenCode agent, a visitor's message is refused; a public-link visitor sees *This agent isn't taking conversations from public links right now. Please contact its owner.*

On an OpenCode agent, the switch's description ends by saying that the agent refuses every visitor's message whatever the switch says. The switch saves as soon as you change it and applies to the next message, with no restart. People you share the agent with never get the shell, whatever this switch says, except people seated on the agent (below). A sender on one of these doors whose verified email belongs to an account with access to the agent is not a visitor: the owner and an admin get everything, a seated person with reach gets the agent in full while the **Seated people get the agent in full** switch is on ([below](#people-seated-on-the-agent)), and anyone else with access, a seated person otherwise included, is a shared person, without the shell — in a direct Telegram or WhatsApp conversation, a direct Slack message after [signing in](../integrations/slack-integration.md#signing-in), a public link with email verification, and a keyless MCP connection (see [Channels and messaging](../faq/channels-and-messaging.md#does-the-agent-treat-me-as-its-owner-when-i-message-it-from-telegram-whatsapp-or-a-public-link)). A connector key carries no verified email, so whoever holds it is always a visitor, the agent's owner included. If Trinity cannot read the agent's guardrail settings (for example, the stored settings are damaged), it treats the switch as **off** for that message and records a warning in the backend log (`visitor_shell_unreadable`).

**Visitors and standing work.** Whatever this switch says, a visitor's conversation (and that of a seated person with reach, while the owner's switch is on, below) cannot make the agent create a schedule, a loop, a reminder, an event or an event subscription: the request is refused with `standing_work_refused`. The one exception is a schedule set up in a seated person's own conversation, which is theirs (below). While the switch is on, though, a visitor can run commands, and a visitor who can run commands can leave work behind (a process, or a run it starts on the agent) that sets these up after the conversation has ended. Leave the switch off unless you trust those visitors with the agent. While a visitor's conversation is running on the agent, the agent's own key cannot set up standing work at all, even for a run of yours (`standing_work_turn_running`); try again once that conversation ends, or set it up yourself in Trinity. Reading, disabling a schedule and cancelling a reminder stay open.

**Agents from before the default changed** kept the setting they had: an agent whose visitors could run commands still can (an OpenCode agent refuses visitors whatever the setting, above), and its owner gets one alert in the Operating Room, *Visitors can run commands on this agent*. Leave it on only if you trust those visitors with the agent. A person with an account is treated as themselves only where their door matched them (above). In a group or a Slack channel, on a public link without email verification, in a Slack, Telegram or WhatsApp chat where they have not signed in with a code, or under an address that is not their account's, they are a visitor, and turning the switch off takes the shell from them there too.

### People Seated on the Agent

On an instance where people are seated on agents, a person the agent's owner or an admin seated as **primary**, **approver** or **collaborator** has the agent work in full for them: commands, its own playbooks and the tools you added, on every runtime, in their own chat, in the Workspace, in a run of a schedule they created, and when another agent calls this one during their turn. The agent must also be shared with them; a seat alone gives nothing. A **viewer** seat gives no extra reach. A seat on the built-in system agent gives nothing either, whatever the switch says.

During their turn the agent still cannot use Trinity to change its settings, credentials, instructions, keys or sharing, cannot set up loops, reminders or events, and reads only that person's executions and chat history. It can set up a schedule for them on this agent (not on another agent it can reach): the schedule is recorded as created by that person, never by you, and its runs have their seat's access, so they end with the seat. It works only while theirs is the one conversation on the agent that is held back like this (your own may run beside it); otherwise the request is refused as before, and they can create the schedule themselves in Trinity. Such a schedule cannot deliver to a Workspace. With commands it can still read and edit the files in its own home, its instructions and `.env` included (see below). If the agent asks you to approve something for them, your approval runs as your own turn, as before. When it asks the primary or approver themselves, their yes runs as their own turn, with this reach (see [What a yes runs](../automation/approvals.md#what-a-yes-runs)).

**What the agent in full gives, item by item**, while the switch is on:

| Item | During a seated person's turn |
|------|-------------------------------|
| Commands | It runs them, with the shell, as in your own turn. |
| Its own files | It reads and edits the files in its home, its instructions, playbooks and `.env` included. In **Files** the person still cannot open `.env` or the other credential files themselves. |
| The tools you added | It uses the MCP servers and tools you added to the agent. |
| Runtimes | The same on Claude Code, Gemini CLI, Codex and OpenCode. |
| Schedules | It can set up a schedule for them on this agent, on the terms above. The schedule is recorded as theirs, and its runs have their seat's access, so they end with the seat. Loops, reminders and events stay refused. |
| What it reads | Only that person's executions and chat history. |
| What stays with you | Changing its settings, credentials, instructions, keys or sharing through Trinity. With commands it can still edit its own files (above). |

When two people use the agent at the same time, a seated person's turn can still look up, by id, its own run, the runs it started, and the result of work the agent started for that person in an earlier turn. Lists of executions, and the person's earlier conversations, come back empty or not found until the other turn ends. While a turn with no account behind it is running (a channel or public-link visitor, a Workspace client with no account), the lookups by id are refused as well.

The **Seated people get the agent in full** switch, below the visitor switch, turns this off for one agent (on by default). One switch covers all three kinds. Off, each of them gets what anyone else the agent is shared with gets: answers, with no commands but those you allow under [Commands for everyone](#commands-for-everyone). On a Gemini CLI, Codex or OpenCode agent, and [while Claude Code is not running the hooks](#when-claude-code-is-not-running-the-hooks), their messages are refused, whatever commands you allow. On Gemini CLI, Codex and OpenCode the refusal says the owner turned this off. It saves on change and applies to the next message, with no restart. On a Gemini CLI, Codex or OpenCode agent a turn already running finishes first. Changing it takes a signed-in owner or admin: a key cannot change it, and a save that leaves it out keeps what is stored. If Trinity cannot read the agent's guardrail settings, it treats this switch as **off** for that message too (`seat_reach_unreadable` in the backend log). Turning it off gives you one alert per seated person whose schedules now run with a shared person's access; turning it on again clears it. When a seat ends, the alert comes at that schedule's next run. The switch appears only where people can be seated on agents.

A seated person reads what their seat gives them on the agent's **Info** tab in the Workspace, under **Your access**: that the agent works in full for them and can set up a schedule for them there, or that you turned this off and whether the agent still takes their messages. It can be one page load behind a change to the switch. Anyone else, the owner included, sees nothing there, unless you [keep files or tools for yourself](#files-and-tools-kept-for-the-owner): then everyone held to that list reads that you do.

**On means you trust these people with what the agent can reach.** The shell reaches everything the agent can: its own files, which it can also edit (its instructions and playbooks, which later turns follow, and its `.env`), and the agent's own key. That key reaches this agent, the agents it may call or created, and what its permissions to change itself allow; it does not reach admin functions, and sharing and key management always take a person. A Trinity user key in an agent's environment gives every seated person with reach that key's role on the whole instance; keep only the agent's own key there. Turn the switch off for an agent whose secrets these people should not see. Turning the switch off later, or removing the seat, takes nothing back: a key or a secret a turn already read stays read, so in that case replace the agent's secrets.

## Files and Tools Kept for the Owner

A person with a seat can use everything the agent has. Where the owner can set it, **Settings › Guardrails › Kept for the owner** names the files, folders and tools that only the owner and admins can use through the agent. Everyone else is held to the list: people with a seat, people the agent is shared with, Workspace clients, visitors, and the schedules those people created. What you set up yourself runs as you and is not held: your schedules, their webhooks, and your event subscriptions, reminders and loops, also when the text that starts them comes from somebody else. Do not send text from people you do not trust to such a run on an agent with a list.

**Keep a file or tool** asks what it is and its name:

- **File or folder**: a path inside the agent, for example `data/payroll` or `notes.txt`. A folder covers everything in it, now and later. Patterns are not supported. The agent's instruction files, `.claude`, its published pipelines and `shared-out` cannot be listed.
- **Tool**: a tool name such as `WebFetch`, one MCP tool, or a whole MCP server such as `mcp__crm`.

Up to 20 of each. Only the owner or an admin sees or changes the list, from a signed-in session: a key cannot. Each change is recorded in the audit log.

**What happens in a conversation that is held to the list.** The listed tools are not offered. A listed file is refused to the agent's file tools, to a search above it, to a command that names it and to a tool call that names it or a folder above it, and the agent says that the request needs the owner. Moving, renaming or deleting a folder that holds a listed file is refused too. Mentioning a file with an at sign does not open it while the list has entries, and the agent's saved conversations are closed. They are closed while the list has any entry, also when it names only tools. So a search from the top of the agent's home folder is refused then too, and the agent says that the request needs the owner, although no file is listed. In the **Files** tab the listed files are not shown, and the **Git** view does not name them: the text of a sync error or a pull is then for you and admins only.

On a running agent a change applies to the next message, with no restart. Each row says where it stands: **Active**, **Applies when the agent starts**, **Not applied in chats yet** (restart the agent; until then other people's messages are refused, or, on an agent with an older image, their conversations are not held to the list), or **Not in the agent now** for a path that does not exist. After you move or rename a listed folder, or a folder above it, update the list: an entry is a path and does not follow a move. Until an agent on an older image restarts on the new one, the list holds in the **Files** tab only, not in conversations; Settings shows **Not applied in chats yet** and offers the restart.

**What is not filtered.** What the agent itself publishes from its files stays as it is for everyone who can open the agent: its dashboard, its playbook list, its objectives and role cards, and a voice brief. So do commit messages in the **Git** view, and the files a client downloads from their own inbox. Do not let the agent put there what you keep for yourself.

**On Gemini CLI, Codex and OpenCode** the agent cannot hold one conversation to a list, so while the list has entries only you and admins can use it. Settings asks before the first entry and names the schedules that stop.

**A person sees that you kept something, never what**: the agent's **Info** tab in the Workspace says so under **Your access**.

**The limit.** This blocks commands that name a listed path or tool; a determined shell user can get around it. A command that reads, copies or archives a whole folder above a listed file, without naming the file, is not held, and such a copy is then an ordinary file. To narrow this, list the folder itself: a command that names a listed folder is refused. The agent's whole home folder cannot be listed, so a command over all of it is still not held. A connected tool that searches a folder of its own choice, without naming one in the call, is not held: list that tool too. The list does not reach back: a conversation that read a file before you listed it still holds that text, and the agent can answer from it. Give the agent read-only vendor keys, and no Trinity user key other than the agent's own. Listing `.env` closes the file, but its values are also in the environment of every command the agent runs. A conversation that can run commands can also find out which names are on the list.

A stored list keeps working if the setting is no longer offered on your instance. Settings then shows that a list is active, and **Remove the list**.

## Commands for Everyone

People you share an agent with, Workspace clients and, with the visitor switch off, visitors get answers without commands. Some agents are built around one script, for example a search over their own knowledge, and answer poorly without it. Where the owner can allow commands, **Settings › Guardrails › Commands for everyone** lists the commands this agent may run in every conversation, also for those people. Every other command stays refused for them as before.

### Allowing a Command

**Allow a command** asks for three things:

- **Program or interpreter**: a path inside the agent, for example `resources/search/run.sh` or `venv/bin/python`. Always a path, never a bare name such as `python3`.
- **Script**: only when the first field is a shell or an interpreter, for example `tools/search.py`. An interpreter alone would run any code, so it is refused without a script.
- **Fixed options**: optional words that must always follow, for example `--json`.

Up to 20 commands. A program that starts other programs (`env`, `sudo`, `xargs`, `git`, `npm` and the like) cannot be allowed; allow the script itself. Bun, Deno, tsx, ts-node, R and Java cannot be allowed yet: before your script starts, each reads files from a folder that is not locked. Do not allow any other TypeScript runner or package runner either, even when Node starts it, or a copy of a refused program under another name: Trinity does not recognise them, so it would accept and run them. A script directly in the agent's home or in the home's own `bin`, in a shared folder, in a folder people's uploads land in (`uploads/`, `inbox/`) or in a temp folder is refused too: put it in a folder of its own. Only the agent's owner or an admin changes the list, from a signed-in session: a key cannot. Each change is recorded in the audit log. If the list was changed in another tab or by another admin since you opened it, your save is refused and the list is loaded again.

On a running agent a change applies to the next command, with no restart. On a stopped agent it applies when the agent starts. If a removal could not reach the running agent, the command is refused from then on anyway and Settings asks for a restart. Each row shows the command's state: **Active**, **Applies when the agent starts**, **File not found in the agent**, or **Cannot be used** with the reason.

### What the Agent May Type

In a conversation that cannot run commands, the agent runs an allowed command only as one plain line:

- the allowed program by its path, alone: no second command (`;`, `&&`, `||`, `|`, `&`), no `cd` first, no redirection, no variable set before it;
- for an interpreter, nothing between it and the script (`-c`, `-m` and every other option are refused);
- arguments in quotes, with no `$`, backtick, backslash, line break or tab anywhere in the line. An amount is written without the sign: `2,000,000 USD`;
- not in the background.

The agent is told the fix when a line is refused, and usually succeeds on the second try. A question that holds a quote or a semicolon passes: inside quotes they are plain text.

### Whose Folder It Is

While an agent has allowed commands, the folders they run from are yours alone to change: each script's folder with everything under it, the interpreter's environment, `node_modules` and `package.json` above them, the home's `bin`, and the hidden files and folders at the top of the home (the temp folder `.tmp` stays open). People you share the agent with and keys can still read these, and cannot write, create or delete there, in a conversation or through the Files tab. Each row names its folders. **Changes to existing behaviour:** before you allow a first command, a person you shared the agent with could change those files.

### Before You Allow a Command

**An allowed command runs for anyone who can talk to the agent.** Trinity makes the command line safe; it cannot see what your script does with its arguments. Read the script first:

- **An argument must never become code, a shell command, a URL or a file path without a check.** A question pasted into `python3 -c "..."` runs any Python; a raw option pasted into a URL adds parameters; a free path option can read `.env`. Pass arguments as arguments, and check numbers and fixed choices.
- **No free file path or output path as an option**, and nothing that starts a shell or runs other programs.
- **The script changes to its own folder first.** A program loads code from the folder the command is started in: `python3 -c` and `python3 -m` import modules from there, and Node looks for `node_modules` from there upward. That folder is the agent's home, where any conversation can write a file. Start the script with a change to its own folder (which only you can change), or run Python with `-P`.
- **Programs it calls by name come from system folders.** If you added a folder inside the home to `PATH`, a conversation can change a program that is already there. A file written by a file tool is not executable, so it cannot add a new one.
- **Config and data it reads live in its own folder**, not elsewhere in the home.
- **The command runs as the agent's user**, which can use `sudo`, and reads what the agent can read: keep secrets out of the agent's environment where you can.
- **Whoever can push to the agent's repository changes the script.**
- An argument that starts with `-` reaches the program as an option.

The list has no effect on a Gemini CLI, Codex or OpenCode agent, or [while Claude Code is not running the hooks](#when-claude-code-is-not-running-the-hooks): there a conversation that cannot run commands is refused before it starts. An agent on an older image needs the image updated and a restart; Settings says so.

## Per-Agent Configuration

Owners can tighten guardrails for specific agents. Overrides are additive -- you can add more restrictions but cannot remove baseline protections.

### Available Overrides

| Field | Type | Description |
|-------|------|-------------|
| `max_turns_chat` | int (1-500) | Max turns for chat mode |
| `max_turns_task` | int (1-500) | Max turns for headless tasks |
| `execution_timeout_sec` | int (60-7200) | Execution time limit |
| `extra_bash_deny` | list (max 50) | Additional bash patterns to block |
| `extra_path_deny` | list (max 50) | Additional paths to protect |
| `disallowed_tools` | list (max 50) | Claude Code tools to disable. Normally set through a [tool access profile](#tool-access) |
| `visitor_shell` | bool | Whether channel and public-link visitors may run commands ([Visitors and the Shell](#visitors-and-the-shell)); an OpenCode agent refuses visitors whatever it says; off when not set (new agents are created with `false`). A save that leaves it out turns it off |
| `primary_reach` | bool | Whether the agent works in full for the people seated on it ([People Seated on the Agent](#people-seated-on-the-agent)); default on. The key kept its first name. Changed only from a signed-in session; kept when a save leaves it out |

**Run limits in a template or a manifest.** The three limits can also be declared where the agent is defined, as a `run_limits:` map with the same keys and ranges. It goes at the top level of `template.yaml`, on an agent entry in a [system manifest](../collaboration/system-manifest.md), or in the `POST /api/agents` body:

```yaml
run_limits:
  max_turns_task: 300
  max_turns_chat: 200
  execution_timeout_sec: 3600
```

- A value outside its range, a key that is not one of the three, or a value that is not a whole number is refused, and the answer names the reason (`run_limits_out_of_range`, `run_limits_unknown_field` or `run_limits_invalid`): a `400` when the value comes from a template or a manifest, a `422` when it is in the `POST /api/agents` body or sent to `PUT /api/agents/{name}/run-limits`. Nothing is clamped silently.
- A declared **turn** limit below the platform default of 200 is raised to 200, and the answer says so (`run_limits_raised` on create, each entry with the field, the declared value and the applied one). The time limit has no such floor. To run an agent with a lower turn limit, set it by hand under **Settings › Guardrails** or with `PUT /api/agents/{name}/guardrails`, which accept 1 to 500.
- At creation, a value from the manifest entry or the request wins over the template's, field by field. An agent's key that lacks the `agents.manage` permission does not set run limits: the declared values are held back and the defaults apply.
- Applying a manifest again writes a limit only while it is unset or still holds the declared value. A limit someone set by hand is reported and left alone.
- `PUT /api/agents/{name}/run-limits` sets these three limits alone and keeps every other guardrail. It applies the same floor, returns what it raised, and takes effect at the agent's next restart. The MCP tool `set_agent_run_limits` uses it; `get_agent_run_limits` reads the `run_limits` block of `GET /api/agents/{name}/guardrails`.
- `GET /api/agents/{name}/guardrails` includes a `run_limits` block: each limit with its value and where it comes from (`default`, `declared` or `set_by_hand`), the agent's runtime, and whether that runtime enforces the turn limit.

A task that stops at its turn limit fails with HTTP `422` and the error code `max_turns` (on the `X-Trinity-Error-Code` response header), and the execution's error reads *Task exceeded turn limit*. This applies to whichever cap stopped the task: the `max_turns_task` guardrail, or a tighter per-task `max_turns` sent with `POST /api/agents/{name}/task`. Retrying the same task stops at the same limit. The error text names the cap that bound and its remedy: if the guardrail stopped it, raise `max_turns_task`; if the caller's per-task `max_turns` stopped it, send a larger per-task value (it may not exceed the guardrail). Either way, splitting the work into smaller tasks also helps.

### Configure via UI

1. Open the agent detail page
2. Go to the **Settings** tab (visible to owners; it is pinned at the end of the tab strip, never under **More ▾**) and pick **Guardrails** in the rail (`?tab=settings&section=guardrails`)
3. The **Guardrail rules** row under **Bounds** summarises the current limits (*Max turns: chat N · task N*, or *default*). Click **Manage rules** to open the editor below the row, then set **Max turns (chat)** and **Max turns (task)**. Leave a field blank to inherit the platform default.
4. Click **Save**
5. **Restart the agent** — the save is listed as **Guardrail rules** in the bar at the top of Settings, with a **Restart now** button

The rules editor exposes the turn limits, the visitor switch and, where people can be seated on agents, the seated people switch. Disallowed tools are set through [Tool access](#tool-access) above; the extra deny lists are API-only. A UI save preserves both, so it never wipes overrides set via the API. The execution timeout has its own control under **Settings › General › Execution** (see [Agent Configuration](agent-configuration.md#execution-timeout)).

The same pane reads everything else that bounds the agent: [permissions to change itself](agent-configuration.md#permissions-to-change-itself), how many of its skills need approval (**Open Skills** to change them), the autonomy switch (read-only here; the chip in the header is the control), cross-model validation when the instance has the matching entitlement, and the [dispatch circuit breaker](agent-configuration.md#dispatch-circuit-breaker).

### Configure via API

```bash
# Get current guardrails
curl http://localhost:8000/api/agents/my-agent/guardrails \
  -H "Authorization: Bearer $TOKEN"

# Set per-agent overrides
curl -X PUT http://localhost:8000/api/agents/my-agent/guardrails \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "max_turns_chat": 25,
    "max_turns_task": 10,
    "extra_bash_deny": ["production.example.com"],
    "disallowed_tools": ["WebFetch"]
  }'

# Clear overrides (revert to baseline)
curl -X PUT http://localhost:8000/api/agents/my-agent/guardrails \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}'
```

After updating guardrails, stop and start the agent to apply changes. The container is recreated with the new configuration.

## Guardrail events

Each refusal or redaction a guardrail hook makes is an event, and the platform keeps a record of it for 90 days. An event records what happened (for example *Refused* or *Credential hidden*), which hook acted, its reason code, the tool, and the time. It never records the command or the output itself.

- **Settings › Guardrails › Recent events** (owners) lists this agent's events from the last 24 hours, newest first, with up to 50 shown.
- **Operations › Health › Guardrails (24 h)** (admins) counts them across the fleet. See [Monitoring](../operations/monitoring.md#guardrails-card).

An empty list is not taken as good news. Both places say which kind of silence it is:

| What it says | Meaning |
|---|---|
| No guardrail events in the last 24 h | The agent is reporting and nothing was refused or hidden. |
| This agent isn't reporting guardrail events (older image) | No report has ever arrived. Recreate the agent on a current image. |
| The system agent doesn't report guardrail events | Shown for the built-in system agent, which runs without a connection back to the platform's event store by design. Nothing to fix. |
| Not reporting since *time* | The agent reported before and has been silent for more than 15 minutes. Events it sent earlier are still listed. |
| Guardrail hooks run on the Claude Code and OpenCode runtimes only | A Codex or Gemini agent. These hooks don't run on those runtimes, so they produce no events. |

The agent itself reports its events, so this is a view for honest agents and misconfigured ones. It is not a tamper-proof audit trail: an agent acting deliberately can hide its own events. Events not yet sent when a container stops are lost.

## For Agents

Headless runs (tasks, schedules, loops, MCP calls) also withhold a fixed family of Claude Code tools that promise an event after the turn ends; that list is platform-wide and merges with the per-agent disallowed tools above — see [Agent Runtimes](agent-runtimes.md#headless-runs-on-claude-code).

Guardrails are enforced at the infrastructure layer. Agents cannot:

- Modify hook scripts (`/opt/trinity/hooks/` is root-owned)
- Change which hooks run — registration lives in Claude Code's admin-controlled managed settings (`/etc/claude-code/managed-settings.json`, root-owned and read-only), which take precedence over user and project settings and sit outside the git-synced working tree. Neither an edit inside the container nor a push to the agent's repository can remove them. The agent user has passwordless `sudo`, so a determined agent can still rewrite the file; the Bash deny-list refuses the obvious `sudo` commands against it. On every boot the container checks that the registration is present and unwritable and logs `GUARDRAILS: ERROR` if not, and the agent's `/health` reports `guardrails_registration` on every request.
- Bypass `--max-turns` limits
- Disable `--dangerously-skip-permissions` protections (hooks still fire)

When a tool call is blocked, the agent receives a structured error:

```json
{
  "decision": "deny",
  "reason": "Blocked: recursive deletion of root or home directory"
}
```

The agent can acknowledge the denial and try an alternative approach.

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/guardrails` | GET | Get per-agent guardrails config |
| `/api/agents/{name}/guardrails` | PUT | Set per-agent guardrails overrides |
| `/api/agents/{name}/run-limits` | PUT | Set the turn and time limits alone; every other guardrail is kept |
| `/api/agents/{name}/guardrail-events` | GET | The agent's guardrail events and reporting state (owners and admins) |
| `/api/ops/guardrail-stats` | GET | Guardrail event counts across the agents you own, or the whole fleet for an admin |
| `/api/agents/{name}/tool-access` | GET | The agent's tool access profile, whether it is applied, and the five cards with each one's coverage line for the agent's runtime (owner tier) |
| `/api/agents/{name}/tool-access` | PUT | Select a profile — body `{profile, custom?: {read_only, disallowed_tools}}`, `profile` one of `full`, `workspace_only`, `read_only_report`, `strict_read_only`, `custom`. The owner or an admin, or another agent holding **Manage other agents** (never the agent on itself). A change that races another answers `409` |
| `/api/agents/{name}/denied-access` | DELETE | Remove the files and tools [kept for the owner](#files-and-tools-kept-for-the-owner). The owner or an admin, signed in |
| `/api/agents/{name}/read-only` | PUT | The read-only shortcut (on selects Strict read-only, off returns to the previous profile) |

No MCP tool reads or changes a tool access profile.

See [Backend API Docs](http://localhost:8000/docs) for full request/response schemas.

## Limitations

- **Baseline cannot be relaxed** -- Per-agent overrides only add restrictions, never remove them.
- **Restart required** -- Guardrail changes require stopping and starting the agent; the bar at the top of Settings lists the pending save and restarts the agent for you. The rule for gated skills is the exception: it follows the agent's gates with no restart.
- **Pattern matching** -- Bash deny-list uses regex patterns; creative command reformulation may evade detection. The patterns do not parse quotes, so text inside a quoted string or heredoc that reads like a command can be refused too.
- **Built-in commands keep their shell lines** -- Claude Code's built-in commands and bundled skills still run their own fixed commands as they load, with no hook. Shell lines in your own and installed skills are off (see above).
- **Claude Code and OpenCode only** -- The hooks apply to Claude Code, and to OpenCode through a Trinity plugin ([How the Hooks Run](#how-the-hooks-run)); there a shared person's or a visitor's turn is refused before it runs. Codex honours read-only mode through its sandbox and OpenCode through its permissions; Gemini CLI turns are not covered. The turn limit applies to Claude Code, and on OpenCode to tasks only.
- **Partial UI coverage** -- Settings › Guardrails manages tool access, turn limits and the visitor switch, and Settings › General the execution timeout; the extra deny lists are configured via the API.
- **Allowed commands are checked on the command line only** -- What an allowed script does with its arguments, and what it loads from the folder it is started in, is yours to review (see [Before You Allow a Command](#before-you-allow-a-command)).

## See Also

- [Agent Configuration](agent-configuration.md) -- Other per-agent settings
- [Managing Agents](managing-agents.md) -- Start/stop to apply changes
- [Monitoring](../operations/monitoring.md#guardrails-card) -- The fleet's guardrail event counts on the Health tab
- [How Trinity Keeps Agents in Bounds](../guides/keeping-agents-in-bounds.md) -- The guardrails approach: where the real boundary sits, and what is available now
- [Recommended Trinity Prompt](recommended-fleet-prompt.md) -- Fleet rules for behaviour that guardrails can't block
