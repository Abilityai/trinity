# GitHub Personal Access Token Setup

Configure a GitHub Personal Access Token (PAT) to enable repository creation, code sync, and issue management for your Trinity agents.

## Concepts

- **Personal Access Token (PAT)** -- A GitHub credential that grants Trinity access to your repositories. Acts as a password for API access.
- **Classic Token** -- The traditional PAT format. Simpler to configure, grants broad access per scope.
- **Fine-Grained Token** -- Newer PAT format. Allows granular permissions on specific repositories.
- **Scopes** -- Permission categories that control what the token can do (read code, write issues, etc.).

## When You Need a PAT

A GitHub PAT is required for:

| Feature | Requires PAT |
|---------|--------------|
| Create new GitHub repo for an agent | Yes |
| Push agent code to GitHub | Yes |
| Pull updates from private repos | Yes |
| Create/update GitHub Issues from agents | Yes |
| Clone from public templates | No |
| Pull from public repos (read-only) | No |

> **The token needs the right scopes for each row above.** Trinity wires the managed token for **both** `git` **and** the `gh` CLI / REST API — but wiring only makes the token *available*; it can't grant scopes the token lacks. A git-contents-only PAT still 403s on Issues/PRs.

## What the PAT Authenticates: Git **and** the `gh` CLI

When an agent has a GitHub repo and a resolved PAT (per-agent override or the platform PAT), Trinity:

- hands it to **git** through a credential helper, so the agent repo's `origin` remote URL carries no token (`https://github.com/<org>/<repo>.git`), and
- exposes it inside the container as **`GITHUB_PAT`** *and* **`GH_TOKEN`** / **`GITHUB_TOKEN`** — the variables the `gh` CLI and GitHub REST API read.

So both work automatically:

| Operation | Auto-authenticated by Trinity's token? |
|-----------|----------------------------------------|
| `git` push / pull / clone (agent's own repo) | **Yes** — git asks Trinity's credential helper for the token on each operation |
| `gh issue`, `gh pr`, `gh api`, `gh repo` … | **Yes** — `GH_TOKEN`/`GITHUB_TOKEN` are set, and `gh` is preinstalled in the base image |
| GitHub REST API via `curl` / a github MCP server | **Yes** — `$GITHUB_PAT` (or `$GITHUB_TOKEN`) is in the environment |

Inside an agent with a valid PAT you can just run:

```bash
gh auth status          # → authenticated
gh issue list -R OWNER/REPO
gh api /user
curl -H "Authorization: Bearer $GITHUB_TOKEN" https://api.github.com/user
```

No `gh auth login`, no per-command `GH_TOKEN="$GITHUB_PAT" …` prefix.

**Scopes still matter.** A PAT scoped only for git contents can push code but will 403 on Issues/PRs. For issue management, make sure the token carries `repo` (classic) or **Issues: Read and write** (fine-grained) — see the scope tables above. Wiring makes the token available; it does not grant missing scopes.

> **Older agents:** the `gh` binary ships in the agent base image — an agent created before this change picks it up on the next **base-image rebuild + recreate**. `git` keeps working regardless; the `GH_TOKEN`/`GITHUB_TOKEN` env vars are also injected on the next agent restart/recreate.

### How git gets the token

Each time git fetches, pulls, or pushes, it asks a credential helper that ships in the agent image (`git-credential-trinity`, registered in the container's system git config) for the token. The token passes over the helper's standard input and output. It is not written into `.git/config`, and it does not show up in the container's process list or logs.

- **Where the helper looks.** It reads the agent's workspace `.env` first, then the container environment. A token you rotate, or set on the agent's **Git** tab, reaches `.env` straight away, so the next fetch or push uses it without a restart.
- **Which host it answers.** Only the configured git host: `github.com`, or `TRINITY_GIT_BASE_URL` on a self-hosted install, matched exactly. A remote on any other host gets no token from Trinity.
- **Pushing from the agent's terminal still works.** A plain `git push` authenticates through the helper. An agent with no token at all is pull-only: its push URL is deliberately disabled, so a push fails at once with an error that says to fork to own or add a GitHub token.
- **The agent can still read its own token.** The helper keeps the token out of the remote URL and process listings. It does not hide the token from the agent: `GITHUB_PAT` stays in the workspace `.env` and the environment. To limit what one agent can reach, give it its own repo-scoped token on its **Git** tab.

Upgrading from a release that stored the token in the remote URL needs no manual step. Trinity cleans existing agents' remotes when the backend starts and on every agent start, and it removes a token from a URL only after a replacement resolves. Agents still on an older base image are covered too: the backend installs the helper into the running container, so no rebuild is required. Afterwards, rotate the platform token: backups and log history from before the upgrade can still contain it. Operator runbook: [Git remote token scrub](../../migrations/GIT_REMOTE_TOKEN_SCRUB_2026-09.md).

## Who Owns the Platform PAT

Trinity stores a single **platform-wide PAT** as the shared fallback. Agent creation resolves a token in **three tiers**: **per-agent override → your personal token → platform global** (see [Your Personal GitHub Token](#your-personal-github-token-per-user)). In the standard setup, the **Trinity admin** creates the platform token in their own GitHub account — which means, for any agent that falls back to it:

- **The token's reach is the admin's reach.** Anything the admin's GitHub user can do, every agent using the platform PAT can do.
- **Agents are hosted under the admin's GitHub account / org** for the repos they push to. If an agent needs to push to a repo the admin doesn't have access to, use a personal token or a per-agent PAT override instead.
- **The admin's decision up front**: how much of their own GitHub access should bleed through to the agents? This is the question that picks classic vs. fine-grained.

Non-admins are no longer confined to the admin PAT's repo scope — anyone can add their **own** token, resolved ahead of the global fallback.

## Your Personal GitHub Token (per-user)

You do not have to rely on the shared platform PAT. **Any authenticated user — not just admins — can store their own GitHub token** under **Settings → MCP Keys → Personal GitHub Token** (the tab every user can open). At agent creation Trinity resolves a token in three tiers:

**per-agent override → your personal token → platform global**

So a non-admin is no longer confined to the admin PAT's repo scope: an agent you create picks up *your* token first, reaching the repos *your* GitHub user can reach.

- **Never echoed back.** A read returns status only (`configured`, `has_global`) — never the token string.
- **Validated and encrypted.** The token is checked against GitHub before it is saved, then encrypted at rest — as is the platform-wide PAT (see [Credential Management → Platform-level credentials](../credentials/credential-management.md#platform-level-credentials)).

**How the resolved token is persisted:**

- When the resolved token came from the **personal (or fork) tier**, it is saved as that agent's per-agent token, so the agent keeps working even if you later change your personal token.
- When the agent fell back to the **platform global** PAT, it keeps **no** copy — it stays on the shared token and follows global rotations.

**Your own token decides whether a new agent gets a working branch.** An agent created from a repository your GitHub account owns gets its own working branch and auto-sync, but only when the token is your personal token (or the agent's own). The platform-wide token never qualifies, because being able to push to a repository does not make it yours. With only the platform token available, the agent is created pull-only and the create response's `git_mode.reason` tells you to add your own token. See [GitHub Sync → Creating an agent with sync](github-sync.md#creating-an-agent-with-sync).

**Clearing your personal token** reverts **future** agent creations to the platform global. **Already-created agents are unaffected** — they keep the copy they were given. Conversely, *adding* a personal token never force-recreates a running agent; it only changes what new agents resolve.

### Endpoints (per-user)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/users/me/github-pat` | GET | Personal token status only — `{configured, has_global}`; never the token |
| `/api/users/me/github-pat` | PUT | Store your personal token (body `{pat}`); validated → 400 rejected / 503 GitHub unreachable; encrypted at rest |
| `/api/users/me/github-pat` | DELETE | Remove your personal token (future creations fall back to global) |

Full request/response schemas are in the [Swagger docs](http://localhost:8000/docs).

## Choosing a Token Type

| If you want... | Pick | Tradeoff |
|----------------|------|----------|
| Simplest setup; fine with agents inheriting access to **every repo your account can reach** | **Classic PAT** | Wider blast radius if the token leaks. New agents work instantly — no GitHub-side steps. |
| Agents scoped to a **specific list of repos**, nothing else | **Fine-grained PAT** | Smaller blast radius. Every time you add an agent on a new repo, you edit the token to include that repo. |

Classic is faster to operate. Fine-grained is safer. Pick the tradeoff that matches your organization's risk posture.

## How It Works

### Option A: Classic Token (simplest, widest access)

A classic PAT with `repo` scope grants access to **every repository your GitHub user can see** — personal repos, plus any org repos your account has access to. Best when you're comfortable with that reach and want zero-maintenance setup.

![GitHub new classic personal access token page with the `repo` scope checked](../../screenshots/external-github-pat-scopes.png)


**Step 1: Create the token**

1. Go to [github.com/settings/tokens](https://github.com/settings/tokens)
2. Click **Generate new token** → **Generate new token (classic)**
3. Set a descriptive name: `Trinity Platform`
4. Set expiration (90 days recommended, or "No expiration" for persistent setups)
5. Select these scopes:

| Scope | Required | Purpose |
|-------|----------|---------|
| `repo` | **Yes** | Full control of repositories — read/write code, issues, PRs |
| `workflow` | Optional | Trigger GitHub Actions (if agents manage CI/CD) |
| `read:org` | Optional | Read organization membership (for org repos) |

6. Click **Generate token**
7. **Copy the token immediately** — you cannot view it again

**Step 2: Configure in Trinity**

1. Go to **Settings → Integrations** in Trinity
2. Find the **GitHub Personal Access Token (PAT)** field under **API Keys**
3. Paste your token
4. Click **Test** to verify it works
5. Click **Save**

A token with a space, line break or control character inside it is refused by both **Test** and **Save**. Copy the token again in one piece. Whitespace before or after the token is trimmed.

The test shows your GitHub username and confirms repo access. The first-run setup asks for the same token on its optional keys step — see [Platform Keys](../credentials/platform-keys.md#github-access-token).

**Saving auto-propagates to running agents.** When the platform PAT changes, Trinity pushes the new token into every running agent's `.env` file within seconds — no restart required. The save response lists which agents were updated, skipped, or failed. Agents with a per-agent PAT override, or agents that never configured GitHub, are skipped. So is an agent whose `.env` cannot be read as plain text: Trinity does not rewrite that file (doing so would replace every other credential in it), and Settings lists the agent as skipped with *.env not readable as text — not rewritten*. If Trinity cannot read an agent's container or its git configuration, it writes no token to that agent and lists it as failed; the agent keeps its previous token, so save the token again once the agent is readable. Per-agent failures are reported but never block the save.

### Option B: Fine-Grained Token (scoped, safer, more maintenance)

A fine-grained PAT is limited to a **specific list of repositories** and a **specific set of permissions**. Agents can only touch what you listed — not the admin's other repos. Best for production and for admins whose personal GitHub account also holds unrelated work you don't want agents near.


**Step 1: Create the token**

1. Go to [github.com/settings/tokens?type=beta](https://github.com/settings/tokens?type=beta)
2. Click **Generate new token**
3. Set a descriptive name: `Trinity Platform`
4. Set expiration
5. Under **Repository access**, choose:
   - **All repositories** — Token works with any repo you own/administer
   - **Only select repositories** — Pick specific repos for Trinity agents

6. Under **Permissions**, expand **Repository permissions** and set:

| Permission | Access Level | Purpose |
|------------|--------------|---------|
| **Contents** | Read and write | Push/pull code, read files |
| **Issues** | Read and write | Create and manage issues |
| **Metadata** | Read-only | Required (auto-selected) |
| **Pull requests** | Read and write | Optional: create PRs |
| **Workflows** | Read and write | Optional: manage GitHub Actions |

7. Click **Generate token**
8. **Copy the token immediately**

**Step 2: Configure in Trinity**

Same as Option A — paste in Settings, test, save.

### For Organization Repositories

If you're creating repos in a GitHub Organization:

1. The PAT must belong to a user with **admin access** to the organization
2. The organization may require **SSO authorization** for the token:
   - After creating the token, click **Configure SSO** next to it
   - Authorize for your organization
3. For fine-grained tokens, the organization must enable them in Settings → Personal access tokens

## Choosing Between Token Types

| Consideration | Classic Token | Fine-Grained Token |
|---------------|---------------|-------------------|
| Setup complexity | Simple (check boxes) | More steps |
| Repository scope | All repos by default | Can limit to specific repos |
| Permission granularity | Broad scopes | Individual permissions |
| Organization support | Full | Requires org admin approval |
| Token format | `ghp_...` | `github_pat_...` |
| Recommended for | Development, personal use | Production, shared teams |

## Hosting Agents from External Contributors

A useful consequence of how classic PATs work: **a classic PAT reaches every repo its owner can access, including repos that were shared with the owner as a collaborator.** This unlocks a simple workflow for letting external agent developers deploy their agents on your Trinity instance without handing over tokens or transferring repos.

**The pattern:**
1. External developer has their agent code in their own GitHub repo.
2. They invite the **Trinity admin's GitHub user** as a collaborator, with role:
   - **Write** — if the agent needs to push back (Working Branch mode, scheduled commits, etc.). This is the usual case.
   - **Read** — if the agent only pulls (Source mode / deploy-only).
3. Admin accepts the invitation.
4. Trinity's classic PAT now reaches the repo immediately — no token change, no restart. Deploy the agent from that repo like any other.
5. When the engagement ends, the external developer removes the admin as a collaborator. Access disappears the same moment. The PAT is untouched.

**Important caveats:**

- **Only works with classic PATs.** A fine-grained PAT is scoped to a single resource owner (one user or one org) and cannot reach a friend's or another org's repositories, regardless of collaborator status. If you're running fine-grained, use a [per-agent PAT override](#for-agents) instead — the external developer creates their own fine-grained PAT scoped to their repo and you paste it as the agent's override.
- **SSO-protected orgs.** If the shared repo lives inside an org that enforces SAML SSO, the admin's classic token must be SSO-authorized for that org (token settings → **Configure SSO** → Authorize). Otherwise Git operations fail even though the admin user can see the repo in the browser.
- **Admin's role caps what the PAT can do.** If the admin was invited with Read, pushes fail with 403 regardless of what the classic PAT's scopes allow.
- **Blast radius still applies.** The classic PAT can reach *all* repos the admin has collaborator access to — not just the one you intended to deploy. If that's a concern, use a per-agent PAT override instead so each external agent brings its own scoped token.

## Updating the Token Later

Most edits to an existing PAT happen **in-place in GitHub** — the token string stays the same, so you do **not** need to paste a new token into Trinity. The main exceptions are regenerating, rotating, or (for fine-grained tokens) changing permissions in ways that may require org re-approval.

**Fine-grained PAT — editable in-place:**
- **Repository list** — adding or removing repos. Common when you deploy a new agent that needs access to a repo not in the original list.
- **Expiration date** — extend or shorten.
- **Name / description.**

**Fine-grained PAT — when to regenerate:**
- **Permission changes** (e.g. adding `Issues: Read and write`) — the UI may let you save permission changes in-place, but org PAT policies can require re-approval and some deployments see inconsistent behavior. **Safest path: regenerate the token and paste the new one into Trinity Settings.** If the token is on a personal account with no org policy, in-place editing usually works; you can try it first.
- **Token lost / suspected compromise** — always regenerate.

**Classic PAT:**
- Scopes are editable in-place (check/uncheck boxes and save).
- The token string itself only changes if you click **Regenerate**.

After any change that produces a **new token string**, update it in Trinity via **Settings → GitHub Personal Access Token → Test → Save**. Trinity propagates the new token to every running agent that uses the platform PAT within seconds. It writes the token to the agent's workspace `.env`, which the agent's git credential helper reads first, and keeps the agent's remote URL free of any token. A rotation therefore takes effect on the agent's next fetch or push without a manual restart.

Agents that carry their **own** per-agent token are deliberately untouched by a global rotation — update those on the agent's Git tab.

## For Agents

### Checking PAT Status

```
GET /api/settings/api-keys
```

Returns:
```json
{
  "github": {
    "configured": true,
    "masked": "ghp_****xxxx",
    "source": "settings"
  }
}
```

### Testing a PAT

```
POST /api/settings/api-keys/github/test
Content-Type: application/json

{
  "api_key": "ghp_your_token_here"
}
```

Returns:
```json
{
  "valid": true,
  "username": "your-github-username",
  "has_repo_access": true
}
```

### Saving a PAT

```
PUT /api/settings/api-keys/github
Content-Type: application/json

{
  "api_key": "ghp_your_token_here"
}
```

### Per-agent PAT override

An agent's own token sits in its **Settings → Storage → Repository → GitHub authentication** (**Set token** / **Replace**, and **Clear**). The agent must already have Git sync configured.

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/github-pat` | GET | Status only — `configured`, `source` (`agent` or `global`), `has_global`; never the token |
| `/api/agents/{name}/github-pat` | PUT | Set the agent's token (body `{pat}`; the owner, signed in or with their own user-scoped key: agent and system keys are refused). Validated against GitHub (`400` when rejected), encrypted at rest, and pushed into the running agent at once; the response's `note` says whether it applied live |
| `/api/agents/{name}/github-pat` | DELETE | Clear it; the agent falls back to the global PAT. Restart the agent to apply the change |

A stopped agent picks up a newly set token on its next start.

### MCP Tools

```
initialize_github_sync(agent_name, repo_owner, repo_name, create_repo?, private?, description?)
get_agent_github_pat_status(agent_name)
set_agent_github_pat(agent_name, pat)      # sets the override, with your own user-scoped key
set_agent_github_pat(agent_name, "")       # clears the override
```

`initialize_github_sync` uses the configured PAT to create (by default, private) or connect a GitHub repository for the agent; it takes a person, so call it with your own user-scoped key. `get_agent_github_pat_status` reads the per-agent override above and never includes the token. `set_agent_github_pat` sets the override with your own user-scoped key, and with an empty string clears it; an agent's own key and the system key are refused on both.

## Troubleshooting

### "Resource not accessible by personal access token"

**Cause:** Token lacks required permissions.

**Fix (Classic):** Regenerate with `repo` scope checked.

**Fix (Fine-Grained):** Add "Contents: Read and write" permission.

### Creating an agent fails: "The GitHub token can read … but is not allowed to push to it"

**Cause:** The agent will save its work to the repository automatically, and the token has read access only. Trinity checks push access against GitHub itself, so a fine-grained token with **Contents: Read-only** is caught here instead of failing every sync later. The same cause raises a **Git token can't push** alert on an agent that already exists.

**Fix (Classic):** Use a token with the `repo` scope.

**Fix (Fine-Grained):** Set **Contents: Read and write** on that repository. Or create the agent in source mode (pull-only).

### "Must have admin rights to Repository"

**Cause:** For organization repos, your user needs admin access to the org.

**Fix:** Ask an org admin to grant you admin access, or create the repo in your personal account.

### "SSO authorization required"

**Cause:** Organization uses SAML SSO and the token isn't authorized.

**Fix:**
1. Go to [github.com/settings/tokens](https://github.com/settings/tokens)
2. Find your token
3. Click **Configure SSO**
4. Click **Authorize** for the organization

### Token works in test but fails for specific repo

**Cause (Fine-Grained):** The repo isn't in the token's allowed repository list.

**Fix:** Edit the token and add the repository under "Repository access."

### "Bad credentials" error

**Cause:** Token is expired, revoked, or mistyped.

**Fix:** Generate a new token and reconfigure in Trinity Settings.

## Security Best Practices

1. **Use fine-grained tokens in production** — Limit blast radius if token is compromised
2. **Set expiration dates** — 90 days is a reasonable balance
3. **Use separate tokens per environment** — Dev and prod should have different tokens
4. **Never commit tokens to git** — Trinity stores the PAT in the database, not in code
5. **Rotate tokens periodically** — Update in Settings when you regenerate
6. **Revoke unused tokens** — Clean up old tokens at github.com/settings/tokens

## Limitations

- Trinity stores one platform-wide GitHub PAT as the shared fallback. At creation an agent resolves per-agent override → the owner's personal token → platform global, so agents share the global PAT only when neither higher tier is set.
- Fine-grained tokens require GitHub to be configured to allow them (enabled by default for personal accounts).
- Organization-owned fine-grained tokens require org admin approval.
- PAT propagation targets only currently-running agents. Stopped agents receive the updated PAT on next start.
- The credential helper keeps the token out of remote URLs and process listings, not out of the agent's reach. An agent can read its own `GITHUB_PAT`.
- See "Updating the Token Later" above for what can be edited in-place vs. what requires regenerating the token.

## See Also

**Trinity docs:**
- [GitHub Sync](github-sync.md) — Using git sync after PAT is configured
- [Creating Agents](../agents/creating-agents.md) — Creating agents from GitHub templates
- [Platform Keys](../credentials/platform-keys.md) — The platform token alongside the Claude, email and Gemini keys
- [Git remote token scrub](../../migrations/GIT_REMOTE_TOKEN_SCRUB_2026-09.md) — Operator runbook: what upgrading does to existing agents' remotes

**External references:**
- [gitcredentials](https://git-scm.com/docs/gitcredentials) — Official Git docs: how git asks a credential helper for a username and password
- [Managing your personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) — Official GitHub docs: how PATs work, creation, deletion, security
- [About authentication to GitHub](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/about-authentication-to-github) — Official: full picture of GitHub authentication methods and when to use each
- [Introducing fine-grained personal access tokens](https://github.blog/security/application-security/introducing-fine-grained-personal-access-tokens-for-github/) — GitHub Blog: why fine-grained PATs exist and what problems they solve
