# Public Links

Shareable URLs that let unauthenticated users chat with agents. Supports optional email verification, session persistence, per-user memory, and rate limiting.

## Concepts

- **Public Link** -- A unique URL (e.g., `https://your-domain.com/chat/{token}`) that allows anyone to chat with an agent without logging in.
- **Email Verification** -- Set by the agent's access policy, not per link. When the agent requires a verified email (the default), users verify before chatting. See [Access Control](access-control.md).
- **Session Persistence** -- Multi-turn conversations persist across page refreshes. Sessions are email-based (verified) or anonymous.
- **Per-User Memory** -- Email-verified sessions maintain persistent per-user memory scoped to `(agent_name, user_email)`. Updated via background summarization every 5 messages.
- **Dynamic Thinking Status** -- Real-time status labels showing agent activity (same as authenticated chat).

## How It Works

1. Open the agent detail page and go to **Settings › Channels**. Public links live under **Web**.
2. Click **Create Link**. The **Create Public Link** dialog asks for a **Name (optional)** and an **Expiration (optional)** — a date-and-time picker; leave it empty for a link that never expires. An expired link shows **Expired** on its card and answers visitors with the expired notice; edit the link to move or clear the date. The picker shows and takes the expiry in your browser's local time. Saving the Edit dialog without touching the date keeps the expiry exactly as it was; clearing the field removes it. Email verification and the allow-list come from the agent's access policy on the same tab, and apply across web, Telegram and Slack alike.
3. Copy the URL from the link's card (the copy icon) and share it. Editing a link later adds a **Link enabled** checkbox to switch it off without deleting it.
4. Recipients open the URL. If the agent requires a verified email, they enter their email, receive a code and verify; then they chat. A verification lasts 24 hours in that browser. After that, the link shows the email form again with **Session expired. Please verify your email again.** If a message was being sent when the session ran out, its text comes back in the input after the visitor verifies. Visitors are never sent to the Trinity sign-in page, and a logged-in Trinity user who opens their own link stays signed in.
5. Conversations persist -- the user can return later and continue where they left off. This holds for anonymous visitors too: reloading the page in the same browser brings the conversation back.
6. **New** in the chat header starts a fresh session and clears the previous one.
7. If the list of links fails to load, the panel says so with **Try again**; your links are unchanged. A refresh that fails after the list loaded keeps the list and shows a banner with the retry.
8. If the agent fails to answer a message, the visitor sees one plain line — *The agent couldn't respond right now. Your message is back in the box below — send it again to retry.* — and their message returns to the input. The technical error stays on the execution for you to read in [Executions](../operations/executions.md); visitors never see it. A stop reason, or a notice that a skill is waiting for approval, is still shown to the visitor because it is written for them.

**The link shown is always a full URL.** It uses the **Public URL** under **Settings → General** when one is set (the `external_url`), otherwise `FRONTEND_URL`. When neither is set, the **Settings › Channels** completes the path with the address you opened Trinity on, so what you copy is a working `https://…/chat/{token}` URL rather than a bare `/chat/{token}` path. Set a public URL when the address you use internally is not the one outsiders can reach — see [Public Access](../guides/deploying/public-access.md).

### Who a Verified Visitor Is

When the agent requires a verified email and the address a visitor confirmed with the code belongs to a Trinity account with access to the agent, the conversation is treated as that account's: the agent's owner and an admin get everything they get in their own chats, and a person the agent is shared with is treated as a shared person — no commands, no schedules or reminders, and on a Gemini, Codex or OpenCode agent their message is refused. When seats are in use, a seated person with reach gets the agent in full, as in their own chats, while the owner leaves **Seated people get the agent in full** on, and is otherwise a shared person (see [People Seated on the Agent](../agents/agent-guardrails.md#people-seated-on-the-agent)). Anyone else, and every visitor on a link without email verification, is a visitor, governed by the **Channel and public visitors may run commands** switch in [Guardrails](../agents/agent-guardrails.md#visitors-and-the-shell). A suspended account gets nothing through the link, whether or not the agent allows open access: its code is refused as a wrong code would be, and a session it already holds stops working on the next message, as an expired one does.

### Model and Instructions for Public Chats

Two per-agent settings in **Settings › Channels** shape public-link conversations (and channel chats) without touching the agent's core configuration: the **Public chat model** override and the **Additional instructions — public & channel chats only** field. Both apply to public links, Slack/Telegram/WhatsApp, and paid chat — never to the owner's own chats or schedules. See [Agent Sharing & Access](agent-sharing.md#public-chat-model).

### Connect Slack from a Public Link

Each public link card has a **Slack** row with a **Connect Slack** button (owner or admin only). It is a shortcut into the Slack channel binding described in [Slack Integration](../integrations/slack-integration.md):

- If the platform's Slack workspace is already connected, Trinity creates a Slack channel named after the agent, binds the agent to it, and makes the agent the DM default when it is the first agent bound in that workspace.
- If no workspace is connected yet, the button opens Slack's authorization page; the platform Slack app must be configured under **Settings → Integrations → Slack** first, or the button reports that Slack is not configured.

Once connected, the row shows the workspace name and who connected it, with an enable/disable toggle and **Disconnect Slack**. The Slack conversation follows the same access rules as the link itself.

### Chat History for Logged-In Users

When a Trinity user who is logged in opens a public chat link, a **history dropdown** appears at the top of the chat interface showing their previous conversations with that agent.

- Sessions are identified by the user's verified email, so history is consistent across devices.
- Clicking a session in the dropdown loads its full message history, read-only (*Viewing past session — read only*). **Return to current chat** goes back to the live conversation.
- Anonymous visitors (not logged into Trinity) see no history dropdown.

## For Agents

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/public-links` | GET | List public links |
| `/api/agents/{name}/public-links` | POST | Create a public link — `expires_at` is an ISO 8601 timestamp (`2026-12-31T23:59:00Z`), omitted or empty for no expiry; any other value is refused with `422` and nothing is written |
| `/api/agents/{name}/public-links/{id}` | PUT | Update a public link — `expires_at` is validated the same way. Sent as `null` or empty, it removes the expiry; left out of the body, the expiry is kept, so a rename or the enable toggle never clears it |
| `/api/agents/{name}/public-links/{id}` | DELETE | Delete a public link |
| `/api/public/chat/{token}` | POST | Send a message via public chat |
| `/api/public/history/{token}` | GET | Retrieve chat history. An anonymous visitor's `session_id` (a query parameter here and on the clear route) must be 1 to 128 characters of `A-Z a-z 0-9 _ -`, the shape the server issues. Any other value names no session: history comes back empty, clearing removes nothing, and a chat starts a new session under an id the server issues. A client that made up its own ids in another shape must use the id the chat answer returns |
| `/api/public/executions/{token}/{id}/status` | GET | Poll a turn's status. It answers only for a turn this link started (`404` otherwise); on a link with email verification, pass the visitor's `session_token` as a query parameter (`401` without a valid one, `404` for another visitor's turn). A failed turn's `error` is always the fixed line `Failed to process your request. Please try again.`, never the execution's own error. The one exception is a turn the agent will not take from public links (below), which reads *This agent isn't taking conversations from public links right now. Please contact its owner.* |
| `/api/agents/{name}/public-links/{id}/slack` | GET / PUT / DELETE | Slack connection status, settings, disconnect |
| `/api/agents/{name}/public-links/{id}/slack/connect` | POST | Connect Slack: binds a channel, or returns an OAuth URL when no workspace is connected |

## Limitations

- Rate limits are fixed, not set per link: 30 messages a minute per IP address and 60 a minute per link, plus a cap on link lookups per IP. Verification codes are limited to 3 requests per email every 10 minutes. After 5 wrong codes for an address in 15 minutes, confirming is refused for that address, even with the right code, until the 15 minutes pass. These wrong codes count together with the same address's platform sign-in, so they lock that sign-in for the same time.
- Anonymous sessions have no cross-session continuity.
- A link whose stored expiry cannot be read (a value written before validation existed) is treated as already expired: visitors get the expired notice and the owner's list shows it as expired, so it can be fixed or deleted.
- Per-user memory requires email verification to be enabled.
- A visitor's conversation runs with the limits the owner set for channel and public visitors. On a Gemini CLI or Codex agent whose owner turned off **Channel and public visitors may run commands**, and on every OpenCode agent whatever that switch says, visitors are told *This agent isn't taking conversations from public links right now. Please contact its owner.* (a `403` on the direct chat call). An OpenCode agent cannot hold a visitor's conversation to what a visitor may use, so it takes none; switch the agent to Claude Code to take them. See [Agent Guardrails → Visitors and the Shell](../agents/agent-guardrails.md#visitors-and-the-shell).

## See Also

- [Agent Sharing](agent-sharing.md)
- [Access Control](access-control.md) — the access policy that decides whether a link asks for an email
- [Workspace](workspace.md) — the signed-in, multi-conversation counterpart to a public link
