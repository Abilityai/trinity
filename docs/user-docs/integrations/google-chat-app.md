# Google Chat App (two-way)

Connect an agent to Google Chat so people can talk to it in a space or a direct message:

- **Reply in a thread** the agent started (for example an alert it posted) and get the answer in that thread.
- **@mention the Chat app** in an allowed space.
- **Message the app directly** (DM), if the binding allows it.

Trinity never needs an inbound connection. The Chat app publishes its events to a Cloud Pub/Sub topic; Trinity pulls the subscription over HTTPS and answers through the Chat REST API. This works from a network with no public ingress (a VPN-only VM, for example).

One Chat app (one Pub/Sub subscription) is bound to one agent. To reach two agents from Chat, create two Chat apps.

If the agent only needs to post into a space and nobody needs to answer it in Chat, [Google Chat Webhooks](google-chat-webhooks.md) take a minute to set up and need no Google Cloud project.

> **Workspace admin approval may be needed.** Many Google Workspace organisations restrict which Chat apps users can install, or which Google Cloud projects may host them. If a step below is refused, ask your Workspace admin to allow the app (Admin console → Apps → Google Workspace → Google Chat → Chat apps) and, if required, the project.

---

## 1. Google Cloud project

1. Create (or pick) a Google Cloud project, e.g. `my-chat-project`. Note its **project id**.
2. Enable two APIs: **Google Chat API** and **Cloud Pub/Sub API**
   (Console → APIs & Services → Library, or `gcloud services enable chat.googleapis.com pubsub.googleapis.com`).

## 2. Pub/Sub topic and pull subscription

```bash
PROJECT=my-chat-project
gcloud pubsub topics create chat-events --project "$PROJECT"
gcloud pubsub subscriptions create chat-events-trinity \
  --topic chat-events --project "$PROJECT" \
  --ack-deadline 60 --message-retention-duration 1d
```

The subscription must be a **pull** subscription (the default). Do not configure a push endpoint.

Let Google Chat publish to the topic. Grant the Chat service account the **Pub/Sub Publisher** role on the topic:

```bash
gcloud pubsub topics add-iam-policy-binding chat-events --project "$PROJECT" \
  --member serviceAccount:chat-api-push@system.gserviceaccount.com \
  --role roles/pubsub.publisher
```

## 3. Service account and key

Trinity signs in as a service account. It uses the account to read the subscription and to post messages as the Chat app.

```bash
gcloud iam service-accounts create trinity-chat --project "$PROJECT" \
  --display-name "Trinity Google Chat"
gcloud pubsub subscriptions add-iam-policy-binding chat-events-trinity --project "$PROJECT" \
  --member serviceAccount:trinity-chat@$PROJECT.iam.gserviceaccount.com \
  --role roles/pubsub.subscriber
gcloud iam service-accounts keys create trinity-chat-key.json \
  --iam-account trinity-chat@$PROJECT.iam.gserviceaccount.com
```

- **Pub/Sub Subscriber** on the subscription is the only IAM role it needs. Posting as the Chat app uses the `chat.bot` scope, which needs no IAM role. The app can post only in spaces it is a member of.
- Your organisation may block key creation (`iam.disableServiceAccountKeyCreation`). Ask the project or org admin for an exception for this account.
- Treat `trinity-chat-key.json` as a secret. Paste it into Trinity (step 6), then delete the local copy. Trinity encrypts it at rest and never shows it again.

## 4. Configure the Chat app

Console → APIs & Services → Google Chat API → **Configuration**:

| Field | Value |
|---|---|
| App name | The name people see, e.g. `Ops Agent` |
| Avatar URL | An HTTPS image URL (square PNG) |
| Description | One line, e.g. `Answers questions about alerts` |
| Interactive features | **On** |
| Functionality | **Join spaces and group conversations** (and **Receive 1:1 messages** if you want DMs) |
| Connection settings | **Cloud Pub/Sub**, topic `projects/my-chat-project/topics/chat-events` |
| Visibility | Limit to the people or groups who should be able to add the app (your Workspace domain, or a named group) |

Save. If the Connection settings do not offer Cloud Pub/Sub, the Chat API may still be enabling. Wait a minute and reload.

## 5. Add the app to the space

In Google Chat, open the space (for example your alerts space) → space name → **Apps & integrations** → **Add apps** → search the app name → **Add**.

Copy the space id from its URL: `https://chat.google.com/room/AAAAxxxxxxx` → `spaces/AAAAxxxxxxx`. Trinity also accepts the URL or the bare id.

## 6. Bind it in Trinity

Agent → **Sharing** → **Channels** → **Google Chat app** → **Configure**:

| Field | Value |
|---|---|
| Service-account key (JSON) | Contents of `trinity-chat-key.json` |
| Project id | `my-chat-project` |
| Pub/Sub subscription | `chat-events-trinity` (or `projects/my-chat-project/subscriptions/chat-events-trinity`) |
| Allowed spaces | One per line. Events from any other space are refused and audited |
| Allowed senders (optional) | One email per line, e.g. `user@example.com`. Empty = anyone in an allowed space |
| Answer direct messages | On to answer DMs to the app |
| Let the agent post on its own | On to let the agent post into allowed spaces with the `send_group_message` MCP tool (off by default) |

**Connect** mints a token with the key and checks that the account can consume the subscription. A missing role is reported by name. Use **Send test** to post a message into an allowed space.

The same binding is available over the API:

```bash
curl -X PUT http://localhost:8000/api/agents/my-agent/google-chat \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d @- <<'EOF'
{"service_account_key": "<contents of the key file>", "project_id": "my-chat-project",
 "subscription": "chat-events-trinity", "allowed_spaces": ["spaces/AAAAxxxxxxx"],
 "allowed_emails": [], "allow_direct_messages": true, "allow_proactive": false}
EOF
```

## 7. Who may talk to the agent

Google Chat is one more channel behind the agent's normal access policy (Sharing tab). The sender's Workspace email is the verified identity. Either share the agent with those emails, or set the agent's external access to open. Otherwise the first message from a new sender creates a pending access request and the sender is told so in the thread.

## 8. Thread replies without an @mention

By default, Google Chat sends a space message to the app only when the app is @mentioned (DMs always reach it). Trinity keeps the conversation going for every message the app does receive in a thread it started or answered.

To answer replies in an agent thread **without** an @mention, the app must also receive every message in the space. This needs a Google Workspace Events API subscription on the space (event type `google.workspace.chat.message.v1.created`) that publishes to the same Pub/Sub topic. It is created with **user** authentication and the `chat.messages.readonly` scope, and some organisations require admin approval for it. Trinity already accepts these events, but only for threads that already have a Trinity conversation. Every other message in the space is ignored. A message that arrives both ways (an @mention plus the Workspace Events copy) is answered once.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Connect says the account lacks Pub/Sub Subscriber | Grant `roles/pubsub.subscriber` on the subscription (step 3) |
| Connect says the subscription was not found | Check the project id and subscription id; the subscription must be in that project |
| Messages never arrive (status shows no events) | The topic lacks the Publisher grant for `chat-api-push@system.gserviceaccount.com` (step 2), or the Chat app's connection is not set to Cloud Pub/Sub (step 4) |
| "Needs attention" with a 403 from Chat when replying | The app is not a member of the space (step 5) |
| Messages in a space are refused | Add the space to **Allowed spaces**; refusals are in the audit log as `google_chat_inbound_refused` with the sender's email |
| Users cannot find the app | Visibility (step 4) or Workspace admin allow-list |

Audit actions: `google_chat_inbound_accepted`, `google_chat_inbound_refused`, `google_chat_added_to_space`, `google_chat_removed_from_space`. Each carries the sender's email and the space.
