# Google Chat Webhooks

Let an agent post alerts, digests and questions into a Google Chat space through an incoming webhook.

Webhooks are **one-way**: the agent can post, but replies in Chat never reach it. When a post needs someone to answer, it carries an **Answer in Trinity** button that opens that exact item in Trinity.

## Set up in about a minute

1. In Google Chat, open the space. Click the space name, then **Apps & integrations** → **Webhooks**.
2. Click **Add webhook**, give it a name (for example, *Trinity*), save, and copy the URL.
3. In Trinity, open the agent → **Sharing** → **Channels** → **Google Chat** → **Configure**.
4. Keep the suggested name (`alerts`) or type your own, paste the URL, and click **Add webhook**.
5. Click **Send test**. The space receives a message that says it is a test and asks people to ignore it.

Your Google Workspace admin can turn incoming webhooks off for your organization. If **Webhooks** is missing from the space menu, ask them.

## Settings per webhook

| Setting | What it does |
|---|---|
| **Posting** | Pause or resume posts through this webhook. |
| **Message prefix** | Optional label added before every post, for example `[Please ignore - Trinity testing]`. Empty by default; one line, up to 100 characters. |
| **Operator-queue alerts** | Off by default. When set (for example, *High and critical*), each new item that needs a person is posted as a card with an **Answer in Trinity** button. When the item is answered, cancelled or expires, a follow-up appears in the same thread. |
| **Replace URL** | Swap in a new webhook URL (for example, after the old one was deleted in Chat). |
| **Remove** | Stop this agent from posting to the space. The webhook stays in Google Chat until a space manager deletes it. |

The URL works like a password: anyone who has it can post into the space. Trinity stores it encrypted and only ever shows a masked form.

## How agents post

Agents use the `send_group_message` MCP tool with `channel_type: "google_chat_webhook"` and the webhook name as `chat_id`. `list_channel_groups` with the same channel type lists the names.

- **Threads**: pass a thread key as `thread_ts`. Posts with the same key go into the same thread.
- **Questions**: raise the operator-queue item first, then pass its id as `answer_item_id`. The post becomes a card with an **Answer in Trinity** button, plus a text line with the link for clients that do not show cards.
- **Runs**: pass `run_execution_id` to add an **Open in Trinity** button for that run.

Links point at the address set in `FRONTEND_URL`. If it is not set, posts have no button and say where to answer instead.

## Limits

- Google Chat accepts about one message per second per space. Trinity paces posts and retries with backoff when Chat asks it to slow down.
- Agent posts: 100 per hour per agent, 20 per minute per webhook, 4,000 characters each.
- Operator-queue alerts: 30 per hour per webhook.
- Up to 10 webhooks per agent.
