# Creating Agents

Agents are created from templates or from scratch. Each agent runs as an isolated Docker container with its own filesystem, credentials, and MCP server configuration, on the runtime its template chooses: Claude Code, Gemini CLI, OpenAI Codex, or OpenCode.

> 📺 **Watch:** [Build an AI Recruiter Agent](https://youtu.be/K7hFWyFIf-Y) *(Jun 2026)* · [Build and Deploy Agents in Cursor](https://youtu.be/amqiysdlEWY) *(Apr 2026)* · [From Zero to Deployed](https://youtu.be/-TSZyekDS6o) *(Apr 2026)* · [all videos](../videos.md)

## Concepts

**Template sources** define where agent blueprints come from:

- **GitHub Template** -- A repository in `github:Org/repo` format. Supports a branch or a tag with `github:Org/repo@ref` (dots allowed, for example `@v1.2.0` or `@releases/v1.2.0`). A tag pins the agent to that release: it never pulls, neither on the automatic cycle nor from **Pull**, and moving it to another ref means recreating it. When a branch and a tag share a name, the branch wins. A ref that is neither is refused with `400` *Branch or tag '…' not found*. **Public** repos clone with **no GitHub token** -- Trinity clones them anonymously. This is **source-mode only**: an anonymous clone can't push back, so pushing, Working-Branch mode, and fork-to-own still require a token. Private repos require a GitHub PAT.
- **Admin-Configured Templates** -- GitHub repos configured by an admin in Settings. Metadata (name, description, resources, MCP servers) is fetched from each repo's `template.yaml` via the GitHub API and cached for 10 minutes. These appear as cards on the **Library** page's Agent Templates tab (`/library?tab=templates`; the old `/templates` path redirects there).
- **Local Templates** -- Auto-discovered from the `config/agent-templates/` directory and shown as a curated **Starter Templates** group on the Library's Agent Templates tab. The recommended starters (`scout`, `sage`, `scribe`) are ordered first; internal test and demo fixtures (marked `hidden: true` in their `template.yaml`) are hidden from the list but stay creatable by id.
- **From Scratch** -- Creates a minimal agent with a default `CLAUDE.md`.

**Where the GitHub template list comes from.** Trinity resolves it in order:

1. **Admin-configured list** — if an admin has curated GitHub templates in Settings, that list is authoritative and nothing else is consulted.
2. **Remote registry** — otherwise Trinity fetches a curated registry over HTTPS, so the starter catalogue can be refreshed without upgrading Trinity. The result is cached (about an hour) with a durable last-known-good copy, and every failure degrades quietly to the next tier.
3. **Bundled defaults** — the built-in list, which is empty by default.

A default install therefore shows starter templates plus whatever the registry offers, and never blocks agent creation on a registry being reachable.

**Template structure** follows a standard layout:

| File | Purpose |
|------|---------|
| `template.yaml` | Agent metadata: `display_name`, `description`, `resources`, `credentials`, `credential_setup`, `schedules`, `library_skills`, `run_limits`, `runtime` |
| `CLAUDE.md` | Agent instructions and system prompt |
| `.mcp.json.template` | MCP config template with `${VAR}` placeholders for credential injection |
| `.env.example` | Example credentials file listing required environment variables |
| `.trinity/setup.sh` | Optional. Installs packages and system dependencies on every container start. It runs after the agent server is up and is protected from the orphan-process sweep for as long as it runs, so a long install (large wheels, CUDA) is not killed mid-way; do not `exec` its last step, which drops that protection. Its exit code and times are written to `~/.trinity/setup-status.json`, and the compatibility report's soft check F-014 fails when the last run exited non-zero. The default temp directory (`~/.tmp`, except the Codex home inside it) is emptied at each boot |
| `avatar.webp` / `avatar.png` | Optional. Installed as the agent's avatar at creation and kept as its own (see [Agent Avatars](../advanced/agent-avatars.md)) |

All bundled templates ship the canonical `.gitignore`, so an agent created from one never auto-commits caches, virtualenvs, or local databases into its repository. An agent created from any GitHub repository with auto-sync on gets the same rules merged into its `.gitignore` right after creation, before the first sync cycle can commit runtime state or credential files. `.claude/settings.json` is not on that list, so a template's project settings are committed; Trinity keeps a copy out of a commit only when its content would break other clones or carries a credential — see [GitHub Sync](../integrations/github-sync.md#what-happens-to-claudesettingsjson).

**Runtime options** control which CLI the agent uses. An agent's runtime — Claude Code, OpenAI Codex, Gemini CLI, or OpenCode — is chosen via `runtime.type` in `template.yaml` (see [Agent Runtimes](agent-runtimes.md)):

- `claude-code` (default)
- `codex`
- `gemini-cli`
- `opencode` (its `runtime.model` is always `provider/model`)

The **Runtime** field in the New agent dialog lets you pick one and says what it needs. Left alone, the agent gets the instance default. A runtime the template declares wins over your choice.

**Display label vs. slug** distinguishes an agent's two names:

- The **`name`** is a lowercase-hyphens **slug**. It is immutable, guarantees uniqueness, and is what URLs, MCP tool names, schedules, and webhooks resolve to.
- The **display label** is a separate, editable, human-facing name. It is non-unique and presentation-only; when blank it renders as the slug. You can set it at creation via the optional `display_label` field (max 120 characters), and change it later — see [Managing Agents](managing-agents.md#display-label).

> **Agent `type` is retired.** Older templates and API calls could set a free-text
> agent `type` (default `business-assistant`). The field carried no behavior and is
> no longer accepted, stored, or returned anywhere — use **tags** to categorize
> agents instead (see [Managing Agents](managing-agents.md)). A `type:` line in an
> existing `template.yaml` is still parsed but ignored, so old templates keep working.

## How It Works

When you create an agent, Trinity performs these steps in order:

1. Template is cloned (GitHub) or copied (local/from-scratch).
2. `base_image` is validated against the allowlist. By default only `trinity-agent-base:*` is permitted. Admins can configure additional allowed images.
3. A Docker container is built from the base image.
4. Template files are copied into `/home/developer/` inside the container.
5. Credential requirements are extracted from `.mcp.json.template`.
6. If API subscriptions exist, one is auto-assigned via round-robin (fewest agents first).
7. The agent starts automatically.
8. The container is labeled for fleet management: `trinity.platform=agent`, `trinity.agent-name`, `trinity.template`.

### Compatibility Validation

Once an agent is running, Trinity validates its workspace against best-practice conventions and surfaces the results in **Settings › General** on the Agent Detail page (owners only). This is advisory — it never blocks creation or deployment.

The check covers things like a present and valid `template.yaml`, a non-gitignored `.claude/` directory, defined playbooks, and accidentally committed secrets, grouped into findings ranked HARD / SOFT / INFO. Claude-specific checks (such as `CLAUDE.md` and `.claude/` skills) are skipped for Codex and Gemini agents.

The panel headline counts only must-fix (HARD) findings: *N must-fix compatibility issues*, *No must-fix issues* followed by the number of recommendations, or *Compatible — all checks passing*. AI checks skipped for the same reason (for example, no Anthropic key) collapse into one line. A template with no `resources` block passes: the agent inherits the admin's fleet-wide default. A declared `resources` block is checked with the same rules agent creation uses, so the report accepts exactly the values creation accepts. Agents created from the bundled starters report no must-fix findings.

The 9 gitignore-related findings offer a one-click **Fix** button: Trinity rewrites the agent's `.gitignore` in place. The change is uncommitted until the agent's next git sync. Re-run the analysis at any time with **Re-run analysis**.

### Declared Schedules

A template can declare the recurring work its agent is designed to do, in a `schedules:` block in `template.yaml`:

```yaml
schedules:
  - name: daily-briefing
    cron: "0 9 * * *"
    message: /daily-briefing
    enabled: true
    timezone: Europe/London
    description: Morning summary of overnight activity
```

Trinity materializes these as real schedules at creation — through the UI, the API, and MCP alike. Before this, a template's declared schedules were design documentation that nothing acted on.

Rules worth knowing:

- `name`, `cron`, and `message` are required. `cron` must be a strict 5-field Unix expression (`@daily` and 6-field forms are rejected). `timezone` must be an IANA zone.
- Up to 20 schedules per template. Unknown keys are ignored, so a template may carry extra design metadata.
- A declared schedule always inherits the agent's execution timeout, so it can never exceed the agent's own cap.
- The block is treated as untrusted input: a malformed entry is dropped with a named error rather than failing the creation, and the errors surface in the template catalogue and the compatibility report.
- Any `id:` you write is ignored — Trinity mints its own schedule ids.

See [Scheduling](../automation/scheduling.md).

### Declared Plugins

A template can also declare which Claude Code marketplace plugins its agent depends on, in a `plugins:` block in `template.yaml`:

```yaml
plugins:
  marketplaces:
    - name: abilityai
      source: abilityai/abilities        # owner/repo shorthand, or an https:// URL
  installed:
    - trinity@abilityai                  # plugin@marketplace
    - agent-dev@abilityai
```

Trinity materializes the block at creation as a committed, secret-free `~/.trinity/plugins.yaml` in the agent's workspace, and on **every container boot** the agent re-installs anything declared but missing — headlessly, with no one at a terminal. That is what makes the plugin selection survive a rebuild onto a fresh volume or a move to another host: before this, plugins installed by hand lived only in gitignored Claude Code state and were lost the moment the workspace was reconstituted from git.

Rules worth knowing:

- Declare what the agent's skills actually use — each entry is a fetch at boot. Every marketplace named in `installed:` must appear under `marketplaces:`. Declaring `trinity@abilityai` is still recommended, but it is not what delivers it: the platform pre-installs that plugin in the agent image and re-ensures it on every boot whether or not it is declared, an omitted `trinity@abilityai` is never uninstalled, and a manifest that re-points the `abilityai` marketplace at another source is ignored — see [Plugins inside a deployed agent](../automation/abilities-marketplace.md#plugins-inside-a-deployed-agent).
- `plugin@marketplace` pins the plugin's *identity*, not a commit — a re-install fetches the marketplace's current content.
- Plugins installed later by hand (`/plugin install` inside the agent) are **not** captured back into the manifest; add them to `template.yaml` too or they will not survive a reconstitution.
- A private marketplace is fetched with the agent's GitHub token at boot; a public one needs only network access. On an air-gapped instance the boot log names what was withheld and startup continues — a plugin problem never fails the boot.
- Adding the block to an *existing* agent's `template.yaml` takes effect on its next restart. The abilities `/trinity:onboard` (in place) and `/trinity:sync plugins` skills can install the difference immediately — see [Abilities Marketplace](../automation/abilities-marketplace.md).
- The `enabledPlugins:` mapping shape from Claude Code's own `settings.json` (`trinity@abilityai: true`) is accepted as an alternative to `installed:`.

The manifest is agent-writable, so it is parsed defensively: names and marketplace sources are validated (no embedded credentials, no path traversal), a malformed block is reported rather than acted on, and every install runs with a timeout and never prompts.

### Declared Library Skills

A template can name skills from the platform skills library that its agent should hold, in a `library_skills:` list in `template.yaml`:

```yaml
library_skills:
  - user-research
  - research-planning
```

When an agent is created from the template, Trinity assigns each named skill the library has to the new agent, with the agent's owner as the assigner, and delivers them as soon as the agent is up. They are ordinary assignments from then on: they show on the agent's **Skills** tab, you can unassign them there, and they follow library updates like any other assigned skill. This is the alternative to copying the skills into the template's own `.claude/skills/`, which freezes them at the copied version.

Rules worth knowing:

- Names only, up to 50. Skill sets (`set:<name>`) are not accepted here and are reported as an error in the template catalogue.
- A name the library doesn't have is skipped and logged; the agent is still created. Make sure the skills source that provides them is added in **Settings → Agents → Skills Library** first.
- When an agent creates the agent, it needs the **Skill managers** permission (the same permission it needs to assign skills directly; see [Skills and Playbooks](../automation/skills-and-playbooks.md)). Without it, the agent is created with none of the declared skills, and the refusal is recorded in the audit log.
- Ephemeral agents don't get library skills.
- The list is read at creation only. Adding or removing names in `template.yaml` later doesn't change agents that already exist; assign or unassign on their Skills tab instead.
- If the agent takes longer than 15 minutes to come up, the skills stay assigned and are delivered on its next start.

See [Skills and Playbooks](../automation/skills-and-playbooks.md).

### Declared Run Limits

A template can declare the agent's turn and time limits in a `run_limits:` map in `template.yaml`:

```yaml
run_limits:
  max_turns_task: 300
  execution_timeout_sec: 3600
```

The keys are `max_turns_task`, `max_turns_chat` (1 to 500) and `execution_timeout_sec` (60 to 7200). A value out of range or an unknown key refuses the create (`400` from a template or a manifest, `422` from the request body); a turn limit below the platform default of 200 is raised to 200 and the create answer says so. The same map is accepted on an agent entry in a system manifest and in the `POST /api/agents` body, where it wins over the template's value field by field. See [Agent Guardrails](agent-guardrails.md#available-overrides).

### Deploy a bare repository, then onboard it in place

A `github:owner/repo` template does not need a `template.yaml` — Trinity creates the agent from the repository as it is. Because the `trinity@abilityai` plugin is pre-installed in the agent image and re-ensured on every boot, that agent can then make itself Trinity-compatible from inside its own container: run `/trinity:onboard` in its chat and choose **Onboard in place**. It writes `template.yaml`, `.env.example`, `.gitignore`, and `.mcp.json.template` and pushes them back to the repository (an agent with no push token prints the patch and says the result is container-local — in source mode, files written inside the container do not survive a reset unless pushed). The walkthrough lives in [Abilities Marketplace](../automation/abilities-marketplace.md) under the `trinity` plugin. Whether the pre-installed plugin was present, withheld (with the reason), or switched off is reported by the compatibility check on the Overview tab.

### Importing an Existing GitHub Repository

When you create an agent from a repository you already have — rather than a curated template — you choose **how** Trinity should take it on:

| Intent | What happens | Git sync |
|--------|--------------|----------|
| **Clone** | The default. Trinity clones the repository and keeps it wired to that remote. | Yes — on its own working branch when the repository is yours; otherwise pull-only (see below) |
| **Fork** | Trinity forks the repository into your own GitHub account first (requires the template to declare `fork_to_own`). | Yes — to your fork, with `upstream` pointing at the original |
| **Copy** | Trinity takes a one-time snapshot of the files, strips the `.git` history, and gives the agent a standalone workspace. | **No** — no remote, no token, no sync |

**Clone: agent or deployment.** A cloned repository is treated as an **agent** by default: it gets a working branch it alone writes, auto-sync, and paused schedules while sync fails — but only when your GitHub account owns the repository, the token is your own (not the platform-wide one), and it can push. A template picked from the list is a catalog entry and is always pull-only. The catalog is the admin-configured list, else the remote registry, plus the bundled defaults, matched by repository name (case and a trailing `.git` do not matter). A repository outside it — your own repo entered under **Import a GitHub repository** — is judged by the ownership and push checks above, not treated as a catalog template. Otherwise the agent is created pull-only, and the create response's `git_mode.reason` says why. Pass `kind: "deployment"` to run a codebase pull-only on purpose.

In the create dialog, a custom repository with the **Clone** intent asks **What is this repository?** — **An agent** (the repository is the agent's memory, skills and state, saved to its own branch) or **A deployment of a codebase** (a product the agent runs, which only pulls). The question is not asked for list templates, local or blank agents, copy, fork, or fork-to-own. After a GitHub-backed create, the dialog shows what Trinity decided and why, and warns plainly when an agent you asked for was created **pull-only**. The agent's **Git** tab then carries a badge: **Agent · own branch**, **Agent · own repo**, or **Pull-only**. Details: [GitHub Sync → Creating an agent with sync](../integrations/github-sync.md#creating-an-agent-with-sync).

**Copy** is the right choice when you want to start *from* someone's repository without staying attached to it. The agent gets the files and nothing else: no GitHub credentials are stored, no remote is configured, and the agent never appears on git-sync surfaces. If you later decide you do want a repository, use **Initialize GitHub Sync** on the agent's Git tab.

Creation refuses clearly rather than doing something surprising: an intent on a non-GitHub template, a fork without fork parameters, a copy or clone of a template that requires fork-to-own, and copy for an ephemeral agent all return a named error before anything is created. An unreadable or private source without a token is reported as "not found or private" — it never confirms whether a repository exists.

### Inline Compatibility Check

After creating an agent from a repository, the create dialog runs the compatibility check inline and shows the result before you leave. It waits for the agent to genuinely finish starting (not merely for the container to exist), then reports findings. If the agent fails to start, you are told so rather than left on a spinner.

The check is advisory — the agent exists either way, and you can re-run the analysis from the Overview tab at any time.

### UI Flow

1. Click **Create Agent** in the Dashboard header, or **Use Template** on the Library page. The **New agent** dialog opens at one fixed size: a source list on the left, the selected source and its details on the right. Each pane scrolls on its own; the header, the footer and the list never move, whatever you pick.
2. Pick a source in the left pane. **Search templates** narrows the list by name, description or repository. The list has a **Start** group — **Blank agent** (selected by default) and **Import a GitHub repository** — followed by **Featured** (fork-to-own templates), **Local templates** (the bundled starters) and **GitHub templates** (the admin-configured or registry list). The right pane names the selection with a badge (**Local template**, **GitHub template**, or **Your own copy** for a fork-to-own template) and its description. For **Import a GitHub repository**, a **Repository** field (`owner/repo` or a full GitHub URL) and the import intent (clone / fork / copy) appear under the name; a clone also asks **What is this repository?** (see above), and a fork or a fork-to-own template asks for the destination repository and a token.
3. Enter a **Name** — the name shown across the UI, for example `My Research Agent`. The **ID** row under the field previews the permanent slug Trinity will create (`my-research-agent`): spaces and other unsupported characters become hyphens and everything is lowercased. It is used in URLs, containers and API keys and cannot be changed later. Picking a GitHub source fills the Name in for you: **Import a GitHub repository** uses the repository name without the owner, and a GitHub template uses the `name:` in its `template.yaml`, else its repository name. A name you typed yourself is never replaced, and an ID you entered under **Edit** is kept. Blank and local templates start empty. **Edit** lets you type a different ID; **Use name** derives it from the name again. A name or ID with no ASCII letter or digit formats to nothing, so **Create agent** stays disabled and the field asks for at least one letter or number.
4. The read-only **Runtime** row says what the agent will run on: **Claude Code** for a blank agent, otherwise *set by the template* (or repository) — Claude Code unless its `template.yaml` declares another. There is no runtime picker in the dialog.
5. Click **Create agent**, then review the inline compatibility result and, for a GitHub-backed agent, the git-mode notice. The new agent appears on the Dashboard at once.

The typed name becomes the agent's **display label** when it differs from the ID and is at most 120 characters; a longer name is not an error — the agent is created and renders under its ID. The API receives what you typed (the name, or the ID you entered under **Edit**) and applies the same formatting itself, so the ID it creates is the one the dialog previewed. To change the label later, see [Managing Agents](managing-agents.md#display-label).

### API

```
POST /api/agents
Content-Type: application/json
Authorization: Bearer <token>
Idempotency-Key: <optional-unique-key>

{
  "name": "my-agent",
  "display_label": "My Agent",
  "template": "github:Org/repo@branch",
  "import_intent": "copy"
}
```

`import_intent` accepts `fork`, `copy`, or `clone`, and applies only to `github:` templates. `kind` accepts `agent` (the default) or `deployment` and decides whether a `github:` agent gets a working branch; the response's `git_mode` carries the decision and its `reason`. Omit it for the legacy behaviour. Supplying an `Idempotency-Key` makes a retried create safe: the same key within 24 hours replays the original response instead of creating a second agent, and a duplicate still in flight returns 409.

A copy-intent response carries an `import_snapshot` block recording the source repo, branch, commit SHA, and file count.

**Instructions at creation.** `custom_instructions` (a string, also a parameter of the MCP tool `create_agent`) gives the new agent its instructions in the same call. There is no field for it in the Create Agent dialog. Once the agent answers, the text is written into its `CLAUDE.md`: on its own when the agent has none, or added to a template's `CLAUDE.md` under the heading `## Instructions given at creation`. Blank text counts as none.

- An agent that stays git-synced with a repository (a `github:` template created as a clone or a fork) is refused with a `422` and the code `CUSTOM_INSTRUCTIONS_NOT_APPLICABLE` before anything is created, because its `CLAUDE.md` belongs to the repository. Put the instructions in the repository, or create with `import_intent: "copy"`.
- Otherwise the create answer carries `custom_instructions_delivery` with `written` (true or false), a `reason` and a `detail`. When `written` is false the agent **was still created**, without the instructions: check the field, do not assume. The reasons are `agent_not_ready` (it did not answer within two minutes), `claude_md_is_link`, `claude_md_changed`, `agent_refused` and `agent_unreachable`.
- When an agent's key creates a durable agent with instructions, that agent needs the `instructions.manage` permission on top of `agents.manage`.

### MCP

```
create_agent(name="my-agent", template="github:Org/repo@branch", import_intent="copy")
```

The MCP tool accepts `copy`, `clone` and `fork`, and the same optional `kind` (`agent` or `deployment`). A fork takes a `fork_to_own` block with `destination_repo` (`owner/name`) and `private` (default `true`), and never a token, because anything passed as a tool argument stays in the conversation's transcript. A fork spends your saved personal GitHub token (**Settings → MCP Keys → Personal GitHub Token**) only from a signed-in session, so a fork through the MCP tool is refused with `FORK_PAT_REQUIRED` for every key; create the fork in the web UI.

`list_agents`, `get_agent` and `get_agent_info` return each agent's create-time `kind` (`agent` or `deployment`). It is `null` when unknown — for example an agent created before the kind was recorded — and never guessed.

### Fork-to-Own Templates

Some templates are meant to be *owned* by the person deploying them, not run directly from the shared upstream repo. A template opts into this by declaring `fork_to_own: required` in its `template.yaml`. When you create an agent from such a template, Trinity copies the template into **your own** GitHub repository before building the container:

1. Trinity creates a destination repo under your account (**private by default**) using your GitHub PAT.
2. The template's default branch — with full history — is pushed into it. Your new agent's `origin` is this repo, so everything the agent commits stays in a repo you control.
3. Your PAT is saved as the agent's per-agent token, so restarts and recreations never fall back to a shared platform token.
4. A read-only `upstream` remote points back at the original template, so pulling in later template updates is a single `git pull upstream <branch>`.

**Prerequisite:** configure a GitHub PAT with repo-creation scope before creating the agent (see [GitHub PAT Setup](../integrations/github-pat-setup.md)). If the destination repo name is already taken, Trinity reuses it when it's empty or already holds the template's exact tip; if it's bound to another live agent or contains unrelated data, creation fails with a conflict so nothing is overwritten.

## For Agents

Agents created from templates inherit:

- The `CLAUDE.md` from the template as their system prompt.
- MCP server configuration from `.mcp.json.template`, with `${VAR}` placeholders resolved at runtime from injected credentials.
- Any files in the template repository, copied to `/home/developer/`.

The agent's container is labeled so it can be discovered and managed by the platform. After creation, credentials can be injected and the agent can be started, stopped, or scheduled independently.

## Limitations

- Agent names must be unique. The slug keeps only ASCII letters, digits, `-`, `_` and `.`; anything else becomes a hyphen, the result is lowercased, and it must start with a letter or digit.
- The `base_image` must match the configured allowlist. Requests for blocked images return HTTP 403.
- Private GitHub repositories require a GitHub PAT to be configured before use as a template source.
- A public GitHub template clones with no token, but only in **source mode**. The anonymous clone can't push, so pushing changes back, Working-Branch mode, and fork-to-own still require a token.
- Reading a public template's `template.yaml` at creation doesn't need a token either. When a token is present, Trinity tries your saved token, then the platform token, and when neither can read it, a tokenless read once the repository proves public. A token GitHub rejects as invalid is skipped for that create (never on a fork, and never for a rate limit or an outage). If nothing can read the template, the create is refused with `503` and the refusal lists every attempt by tier and outcome (`detail.attempts`) — never a token or a URL. The create response's `git_mode.token_tier` shows which token the agent was created with, and `git_mode.rejected_token_tier` shows any token that was skipped.
- Template metadata from GitHub is cached for 10 minutes. Changes to `template.yaml` may not appear immediately.
- A **copy**-intent agent has no upstream by design. If both its container and its workspace volume are lost, a rebuild produces an empty workspace rather than re-fetching — Trinity will not silently pull whatever the source repository looks like *now*. Export the agent's data periodically if that matters; the creation audit entry records the source repo and exact commit.
- An unresolvable or invalid local template id is rejected at creation rather than producing an empty agent.
- Declared `plugins:` are re-installed by the agent image at boot; agents built from an image that predates the feature keep whatever is on their volume but do not self-heal until the base image is rebuilt.

## See Also

- [Credential Management](../credentials/credential-management.md) -- How credentials are supplied to agents
- [GitHub PAT Setup](../integrations/github-pat-setup.md) -- Required for private templates and fork-to-own
- [Scheduling](../automation/scheduling.md) -- Running agents on a schedule
- [Abilities Marketplace](../automation/abilities-marketplace.md) -- The Claude Code plugins a template's `plugins:` block typically declares, and the skills that keep them in sync
