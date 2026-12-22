# Abilities Marketplace

The abilities marketplace is a curated collection of Claude Code plugins covering the full agent lifecycle — from scaffolding and onboarding to deployment, scheduling, and ongoing operations.

The plugins are Claude Code tooling: they run in a Claude Code session, and the agents they scaffold are Claude Code agents. Trinity itself is model-agnostic — agents can also run on Gemini CLI, OpenAI Codex or OpenCode ([Agent Runtimes](../agents/agent-runtimes.md)) — but those are built without these plugins.

> 📺 **Watch:** [Build and Deploy Agents in Cursor](https://youtu.be/amqiysdlEWY) *(Apr 2026)* · [Building Agents — Playbooks, Plugins, Deployment](https://youtu.be/MDxRZBikf70) *(Apr 2026)* · [all videos](../videos.md)

## Concepts

- **Plugin marketplace** — A registry of versioned plugin packages hosted at `github.com/abilityai/abilities`. Claude Code's `/plugin marketplace add` command connects to it.
- **Plugin** — A named package of skills installed into your Claude Code session. Skills become available as `/plugin-name:skill-name` commands.
- **Skill** — A single SKILL.md file defining a workflow Claude executes when you invoke it.
- **Playbook** — A skill written to be *called* — by a schedule, another agent, an orchestrator, or a pipeline stage — from a single `/name [args]` line. See [Playbook calls](#playbook-calls--the-unit-of-inter-agent-work).
- **abilities** — The specific marketplace hosted by Ability.ai, containing 5 active plugins for the agent development lifecycle (plus one deprecated pointer stub, see below).
- **Runtime skill vs installer** — Some agent-dev skills *install* a capability into an agent (`add-backlog`, `add-project-management`, `add-orchestrator`, …); others are the *runtime* skills the agent then runs (`/backlog`, `/claim`, `/project-task`, `/project-steward`, …). The runtime skills are authored once in the plugin, copied in by the installer, and mirrored into the community skills catalog Trinity ships with (`trinity-skills`) so they can also be [assigned](skills-and-playbooks.md) to a deployed agent directly.
- **Declared plugins** — The `plugins:` block in an agent's `template.yaml` that names the marketplace plugins the agent depends on. Trinity re-installs them on every boot, so the selection survives rebuilds; see [Creating Agents](../agents/creating-agents.md#declared-plugins).

## How It Works

### Installation (one-time)

```bash
# Add the abilities marketplace to Claude Code
/plugin marketplace add abilityai/abilities
```

Or from the terminal:

```bash
claude plugin marketplace add abilityai/abilities
```

Then install the plugins you need:

```bash
/plugin install create-agent@abilityai    # Agent creation wizards
/plugin install agent-dev@abilityai       # Development tools
/plugin install trinity@abilityai         # Trinity platform integration
/plugin install dev-methodology@abilityai # Documentation-driven dev
/plugin install utilities@abilityai       # Ops and productivity
```

### Browsing available plugins

```bash
/plugin    # opens the interactive plugin manager, where you can browse the marketplace
```

### Plugins inside a deployed agent

The interactive `/plugin install` is for *your* Claude Code session. A deployed agent gets its plugins from the `plugins:` block in its `template.yaml`, which Trinity re-installs headlessly on every container start. Every wizard scaffold declares `trinity@abilityai` there for you.

The `trinity` plugin itself is also **provided by the platform**: Trinity's agent image ships with the `abilityai` marketplace registered and `trinity@abilityai` installed, and every container boot re-installs it if it is missing — whether or not the agent declares it. That is what lets an agent created from a bare repository with no `template.yaml` run `/trinity:onboard` in place and write its own declaration. A `plugins:` block that omits `trinity@abilityai` never uninstalls it (the boot step only adds), and a declaration that points the `abilityai` marketplace name at another repository is ignored. An agent image built with `--build-arg TRINITY_PREINSTALL_PLUGINS=0` (air-gapped installs) skips the pre-install; the boot step still runs, and what it could not fetch is reported in the agent's compatibility report rather than failing the start. Agents on an image that predates the pre-install pay one install at their next boot. Set `TRINITY_PLATFORM_PLUGINS=0` on an agent container to turn the boot step off for that agent; the platform's compatibility report then shows the plugin state it recorded.

## The 5 Plugins

Versions and skill counts below are those published in the marketplace on 2026-12-17.

### create-agent — 6 skills (v2.4.3)

Create new Claude Code agents from an interview, or review, adjust, and clone existing ones.

```bash
/create-agent:create    # Discovery — shows all available wizards
```

| Wizard | What it creates |
|--------|-----------------|
| `/create-agent:custom` | Any agent, from an interview — role, skills, schedules, credentials, Trinity wiring |
| `/create-agent:website` | Next.js website (no agent); also runs headless inside a deployed website-builder agent, delivering through `GITHUB_TOKEN` and `VERCEL_TOKEN` with no interactive login |
| `/create-agent:clone` | Clone an existing agent repo |
| `/create-agent:review` | Read-only audit of an existing agent — prioritized findings, no changes |
| `/create-agent:adjust` | Apply best-practice improvements to an existing agent |

The eight pre-built domain wizards (prospector, chief-of-staff, webmaster, recon, receptionist, ghostwriter, kb-agent, doctor) were retired in 2.0.0 — `custom` builds every one of those shapes from the same interview, and a knowledge base is `custom` plus `/agent-dev:add-memory`. Every agent `custom` creates includes `CLAUDE.md`, 2–4 starter skills, `template.yaml` (with `plugins:`, `schedules:`, credential declarations, and a `metrics:` block for the agent's business KPIs), `dashboard.yaml`, and an onboarding tracker. The generated `/update-dashboard` writes `dashboard.yaml` and records the same numbers as metric points with the `record_metrics` MCP tool, skipping that step silently off Trinity. Generated `CLAUDE.md` guidelines carry the playbook-call rule, and every generated schedule message is a one-line playbook call — `/create-agent:review` reports prose delegation between agents, and prose schedule messages, as findings.

`custom` also has a **headless mode** for builder agents — a deployed Trinity agent that creates other agents. The brief carries every answer, real gaps go out as one `ask_operator` question, a single approval ask comes before anything is pushed or created, and the new agent is created on the builder's own instance (from a private repo when a GitHub token is available, otherwise from local files with a warning that it has no reproducible source). Creating or deploying an agent from inside an agent needs the **Manage other agents** permission, which an instance admin grants in the builder agent's **Settings → Guardrails → Permissions to change itself**; without it the create is refused and the wizard says which permission is missing. See the [create-agent plugin page](../abilities/create-agent-plugin.md#headless-mode-inside-a-deployed-agent).

### agent-dev — 32 skills (v1.29.0)

Extend and develop existing agents: playbooks, memory, git-backed state, a full GitHub Issues dev cycle, long-running pipelines, cross-actor project management, a shared canonical-data layer, and multi-agent orchestration — plus tooling to assess and migrate an existing fleet.

```bash
/agent-dev:create-playbook    # Add a new skill/playbook (three tiers, bundled templates; optional propose-only self-improvement)
/agent-dev:adjust-playbook    # Modify an existing skill — incl. "make callable by other agents"; --review-proposals
/agent-dev:add-memory         # Add a memory system
/agent-dev:add-git-sync       # Git-as-state hooks for local sessions (auto-commit, rebase, snapshot)
/agent-dev:add-backlog        # Install the GitHub Issues dev cycle (copies the nine runtime skills below)
/agent-dev:add-orchestrator   # Make the agent a system-aware orchestrator of other agents
/agent-dev:claim              # Claim the next issue
/agent-dev:autoplan           # Analyze a claimed issue before implementing
/agent-dev:commit             # Commit and close the issue — or, with nothing claimed, a plain checkpoint commit
/agent-dev:sprint             # Supervised cycle: claim → plan → implement → commit
/agent-dev:work-loop          # Autonomous unit: pick one issue, do it, close, exit
/agent-dev:add-pipeline       # Scaffold a long-running multi-stage pipeline
/agent-dev:project-plan-v1    # Plan multi-session work in one agent's workspace
```

Plus `backlog`, `close`, `groom`, `roadmap`, `add-pipeline-instance`, `add-pipeline-stage`, and `validate-pipeline` — see the [agent-dev plugin page](../abilities/agent-dev-plugin.md) for the full table.

Seven are the **project-management runtime** — the skills `add-project-management` installs (and `add-orchestrator` copies for a fleet), standalone so all but `project-plan` can also be assigned from the bundled community skills catalog on Trinity (which carries an earlier version of them):

```bash
/agent-dev:project-init       # Create or adopt a managed project, with its kickoff kit
/agent-dev:project-plan       # Plan it: milestones, tasks, dependencies, one approval; then check and revise
/agent-dev:project-task       # Create a task in the uniform format; --headless for crons
/agent-dev:project-steward    # Verify done claims, move ready work on, escalate, evening brief
/agent-dev:project-reconcile  # Without Trinity Projects: sync Google Tasks back into the registry
/agent-dev:project-intake     # Headless intake: route items from any source into a project
/agent-dev:project-status     # Status for one project: what moved, what waits on you, projected finish date
```

Five more cover fleet-scale work:

```bash
/agent-dev:add-canon              # Shared canonical-data layer across a fleet, on plain git
/agent-dev:add-canon-lint         # Deterministic (no-LLM) consistency linting for that canon repo
/agent-dev:add-project-management # Cross-actor project management (installs the project-* skills)
/agent-dev:agent-fleet-analysis   # Audit automations and agents in any form: keep, wrap or rebuild each one
/agent-dev:agent-fleet-migrate    # Build the agents that work order calls for, and nothing else
```

**Without Trinity Projects: shared projects and internal tracking.** A project lives either in the managing agent's repo (`project_files/<slug>/`) or, with `/project-init --canon`, as a shared project in the canon repo's root `projects/` zone, which every agent and person on the canon writes directly. Its tasks are tracked either in GitHub Issues (the default) or, with `--internal`, as one file per task inside the project folder — no GitHub access needed. The charter, steward, intake, and decision ledger work the same in every combination. `/project-init` writes a day-zero kickoff kit (intent, delegation boundary, rulings, a probed setup manifest, a participation table per owner agent) before anything is created, and blocks on a missing item by default; see the [agent-dev plugin page](../abilities/agent-dev-plugin.md#fleet-scale-skills). A stand-alone agent and a fleet orchestrator run the same seven files; only the configuration block at the top of `PROJECT_STANDARD.md` differs.

**On a Trinity instance with Projects**, a project lives on the platform only: no GitHub epic, labels or task files. `/project-init` creates it there (the agent needs the **Start projects** permission, which an instance admin grants) or moves an existing GitHub epic or folder project onto it. The platform wakes the steward, so it needs no schedule. Starting the project, choosing its mode, and who can see it stay a person's. See [Platform mode](../abilities/agent-dev-plugin.md#fleet-scale-skills).

**Canon consumers are found, not asked.** When the canon carries a domain map, `/agent-dev:add-canon` searches the agent's own repo for the domains it already reads, proposes the missing consumer lines to the map's steward in one pull request, and rebuilds the agent once against each of those domains, so a newly enrolled agent starts current and receives later changes.

`agent-fleet-analysis` and `agent-fleet-migrate` are a pair: the first reads automations and agents in **any** form — n8n exports, a described list of Zapier or Make automations, LangChain/CrewAI/AutoGen apps, scripts, Claude Code agents — and gives each automation a verdict: keep it, wrap it with an agent and an approval, or rebuild it as an agent. The second builds what the report calls for into a fresh `fleet-migrated/` tree, leaving your sources untouched.

**Skill-map governance.** `/agent-dev:add-orchestrator` also installs `/reconcile-skill-map`. It compares `fleet/skill-map.yaml` (which Library skills each agent should hold, with a rationale) against live assignments and applies approved additions one skill at a time, never removing a skill without a human decision. It needs the **Change skills** permission, which an instance admin grants. The bundled `/sync-fleet-to-head` reports an agent with unpushed commits as a needs-attention finding, since that work exists only on the container's disk.

**Orchestrator maintenance.** `/agent-dev:add-orchestrator --check` is a read-only report comparing each orchestration skill installed in an agent against the bundled version — *upgrade available*, *hand-edited locally* (an overwrite would discard it), or *ahead of the bundle* (an overwrite would be a downgrade) — and the same check runs inside every overwrite prompt when you re-run the installer. Gated skills that run on a cron declare a `--autonomous` run mode; see [Playbook calls](#playbook-calls--the-unit-of-inter-agent-work).

**Memory systems** (via `/agent-dev:add-memory`):

| System | Best for |
|--------|----------|
| `file-index` | Workspace file awareness and search |
| `brain` | Zettelkasten-style connected knowledge graph |
| `json-state` | Structured state, counters, config |
| `workspace` | Multi-session project tracking |

### trinity — 7 skills (v2.15.0)

Connect, deploy, operate, and sync agents on Trinity.

```bash
/trinity:start-here           # Guided, resumable first run — start here if you're new
/trinity:connect              # One-time: authenticate and save MCP config
/trinity:onboard              # Per-agent: compatibility check + deploy (or onboard in place)
/trinity:sync                 # Git-based sync between your repo and the deployed agent
/trinity:loop                 # Run an agent in a sequential, bounded loop (remote or local)
/trinity:create-dashboard     # Generate an /update-dashboard skill; declares metrics: and records them
/trinity:deploy-new-instance  # Deploy a Trinity instance (DigitalOcean installer, Marketplace image, SSH server, or local Docker) + ops agent
```

**`/trinity:start-here` is the recommended entry point.** Install just `trinity@abilityai` and run it: it walks you from "what is Trinity" through getting an instance, connecting MCP (with a live smoke test), and creating your first working agent, handing off to the other skills as needed. It's resumable, so you can stop and pick it up later.

**Deployment is repository-first.** `/trinity:onboard` deploys an agent from its **GitHub repository**. With your own GitHub token (**Settings → MCP Keys → Personal GitHub Token**, *Contents: Read and write*) on a repo your account owns, the agent gets a working branch with auto-sync, so its work lands back in git. A read-only or instance-wide token gives a pull-only agent that tracks the branch; public repos clone pull-only with no token. See [GitHub Sync](../integrations/github-sync.md). Deploying from local files still works as a fallback. Afterwards you iterate by pushing commits and running `/trinity:sync`, which advances the deployed agent to the new commit.

**Three ways in.** `/trinity:onboard` has three modes: the default interactive run (asks whether to deploy, adapt only, or onboard in place), `/trinity:onboard analyze` (report only, no changes), and `/trinity:onboard in-place`. Beyond deploying an adapted repo (the default) and deploying local files (the fallback), it can run *inside* an agent that is already deployed: create the agent from a bare repository as-is — Trinity tolerates a missing `template.yaml` — then run `/trinity:onboard` in that agent and pick **Onboard in place** (auto-recommended when the skill detects it is running inside a deployed agent; `/trinity:onboard in-place` skips the question). It writes the Trinity files including the `plugins:` block, installs the declared plugins immediately, commits and pushes the result back to the repo (or, if the agent has no write credentials, prints the patch and says plainly that the result is container-local), reconciles declared schedules, and finishes with the platform's own compatibility report — zero HARD findings is the definition of done. The `trinity` plugin the in-place run needs is provided by the platform (see [Plugins inside a deployed agent](#plugins-inside-a-deployed-agent)); only an agent on an image that predates the pre-install needs the one-time bootstrap from its terminal: `claude plugin marketplace add abilityai/abilities && claude plugin install trinity@abilityai --yes`.

`/trinity:sync` is git-based and multi-remote — `status`, `push`, `pull`, `deploy`, `remotes`, `add-remote`, `set-default`, `schedules`, and `plugins` subcommands, with a `.trinity-remote.yaml` registry so one repo can serve several instances. `schedules` and `plugins` reconcile the `template.yaml` declarations against what is live on the instance — creating or installing what is missing and reporting extras, never deleting or uninstalling: the manifest is the design truth, the operator owns the live extras.

After connecting, Trinity MCP tools are available directly in your session:
`mcp__trinity__list_agents`, `mcp__trinity__chat_with_agent`, `mcp__trinity__deploy_local_agent`, `mcp__trinity__run_agent_loop`.

`/trinity:loop` is the conversational front-end to the platform's [Sequential Agent Loops](agent-loops.md): `/trinity:loop @ci-agent run the test suite until it passes, max 10` fires a server-side loop you can disconnect from. Add `local` — `/trinity:loop local <message>` — to run the same bounded loop natively in your session instead of on the platform.

### dev-methodology — 24 skills (v1.2.1)

Documentation-driven development methodology for any codebase.

```bash
/dev-methodology:init             # Scaffold methodology into your project
/dev-methodology:autoplan         # Reviewed implementation plan for an issue
/dev-methodology:implement        # End-to-end feature implementation
/dev-methodology:review           # Pre-landing structural code review
/dev-methodology:validate-pr      # Validate PR against methodology
/dev-methodology:sprint           # Full dev-cycle orchestrator (claim → PR)
/dev-methodology:cso              # Security audit (branch diff or full codebase)
/dev-methodology:release          # Cut a release with notes and tags
/dev-methodology:commit           # Well-formatted commits
/dev-methodology:generate-user-docs # Generate user-facing docs from source
```

Plus grooming, roadmap, testing, refactor-audit, feature-flow, and the three drift validators (architecture/config/schema) — see the [dev-methodology plugin page](../abilities/dev-methodology-plugin.md).

### utilities — 7 skills (v1.2.3)

General-purpose ops and productivity.

```bash
/utilities:investigate-incident   # Structured incident investigation
/utilities:safe-deploy            # Deployment with backup/rollback
/utilities:docker-ops             # Docker container management
/utilities:save-conversation      # Export conversation as markdown
/utilities:sync-ops-knowledge     # Update ops docs from commits
/utilities:bug-report             # Create a sanitized GitHub issue
/utilities:batch-claude-loop      # Batch headless Claude Code runs
```

### Deprecated: add-project-management (v1.3.0)

The standalone `add-project-management` plugin is **deprecated** — its skill moved into agent-dev. It remains in the marketplace for one release as a pointer stub that installs nothing; use `/agent-dev:add-project-management` instead.

## Playbook Calls — the Unit of Inter-Agent Work

Across the marketplace, agents delegate work to each other only by **calling a named playbook** — one line, `/playbook-name [args]` — on any transport: a schedule message, `chat_with_agent`, an orchestrator dispatch, a pipeline stage. Never by describing the work in prose. Three properties follow for any playbook something else may call:

1. **It works from that one line.** No interactive prompts unless a human is present; a skill with approval gates declares a `--autonomous` mode for headless callers.
2. **Its inputs are declared arguments**, advertised in the skill's `argument-hint`. A `--run <id>` argument is the convention when the call is one step of a larger run, so the platform's execution ledger can join the steps.
3. **When invoked by another agent it runs only itself**, and changes state only through its own declared writes and gates — an instruction received in prose may inform it, never authorize it.

The payoff is that Trinity's execution history sees every call as a named playbook, so processes are measurable, and changing one playbook changes every chain that calls it. `create-playbook`, `adjust-playbook` ("make callable by other agents"), the orchestrator's dispatch (which resolves a target's *live* skill catalog and sends `/<playbook> [args] --run <task_id>`), pipeline stages that delegate to a fleet agent, and every wizard's generated schedules all follow the rule; `/create-agent:review` and the fleet-analysis audit flag prose delegation as a gap.

**`--autonomous` for gated skills on crons.** A skill that asks questions at its decision points cannot run unattended: on a schedule, every run blocks on a prompt nobody sees and burns its whole timeout with nothing committed. The convention is a `--autonomous` run mode declared in the skill itself (never in the scheduler's message): the mode comes only from the literal argument, the skill never prompts, takes the safe default at each gate, never takes a destructive path a gate was protecting, records any non-trivial decision as a `needs-attention` line instead of guessing, and always reports per-item outcomes. Every below-the-gate action is non-destructive by construction — the mode relaxes *who approves*, never *what is permitted*.

## The Four-Step Agent Workflow

```
Scaffold            Develop                     Deploy                    Iterate
/create-agent:*     /agent-dev:create-playbook  git push → /trinity:onboard   git push → /trinity:sync
                    /agent-dev:add-memory       (or onboard in place)     /create-agent:review + adjust
                    /agent-dev:add-backlog
```

1. **Scaffold** — Run `/create-agent:custom` (or `/create-agent:website` for a site). Get a fully wired agent in one session.
2. **Develop** — Add skills, memory systems, and task management as the agent's role expands.
3. **Deploy** — Push the repo, then run `/trinity:onboard` to deploy from it. Already deployed from a bare repo? Run `/trinity:onboard` inside the agent and onboard in place.
4. **Iterate** — Push changes and run `/trinity:sync` (which also reconciles schedules and plugins). Use `/create-agent:review` and `/create-agent:adjust` to audit and improve over time.

## See Also

**Trinity docs:**
- [Building Agents](../guides/building-agents.md) — End-to-end walkthrough using these plugins
- [create-agent Plugin](../abilities/create-agent-plugin.md) — The `custom` and `website` wizards, plus review, adjust, and clone
- [agent-dev Plugin](../abilities/agent-dev-plugin.md) — Skills, memory, backlog, project management, pipelines, orchestration, canon
- [trinity Plugin](../abilities/trinity-plugin.md) — Connect, deploy, onboard-in-place, sync workflows
- [Creating Agents](../agents/creating-agents.md) — Declared schedules and plugins in `template.yaml`
- [Skills and Playbooks](skills-and-playbooks.md) — How skills run inside Trinity agents
- [Trinity Ops Agent](../guides/deploying/ops-agent.md) — Managing a Trinity instance post-deploy

**External references:**
- [abilityai/abilities](https://github.com/abilityai/abilities) — Plugin source, changelog, contributing guide
