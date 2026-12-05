# Amazon Bedrock

Run every Claude Code agent through Amazon Bedrock instead of the Anthropic API. The model traffic, and its bill, then go through your AWS account. This is set by whoever runs the Trinity deployment, in the backend's `.env`, and applies to the whole instance.

Only Claude Code agents are affected. Gemini, Codex and OpenCode agents keep their own credentials.

## How it works

With `TRINITY_MODEL_PROVIDER=bedrock`, every Claude Code agent container is created with:

| Container env | Value |
|---|---|
| `CLAUDE_CODE_USE_BEDROCK` | `1` |
| `AWS_REGION` | `TRINITY_BEDROCK_REGION` |
| `ANTHROPIC_BEDROCK_BASE_URL` | `TRINITY_BEDROCK_BASE_URL`, when set |
| `CLAUDE_CODE_SKIP_BEDROCK_AUTH` | `1`, when `TRINITY_BEDROCK_SKIP_AUTH=true` |
| `AWS_BEARER_TOKEN_BEDROCK` | `TRINITY_BEDROCK_BEARER_TOKEN`, when set |

The container gets no `ANTHROPIC_API_KEY` and no subscription token, and new agents are not given a subscription. The agent header and **Settings → General → Funding** show **Bedrock**.

An agent cannot change this from inside: its `.env` cannot set `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_SKIP_BEDROCK_AUTH`, `AWS_BEARER_TOKEN_BEDROCK` or `ANTHROPIC_BEDROCK_BASE_URL` (the line is ignored and logged by name), and the endpoint is pinned in Claude Code's managed settings.

## Choose how agents authenticate to AWS

| Mode | Set | Where the AWS credential lives |
|---|---|---|
| **Gateway (recommended)** | `TRINITY_BEDROCK_BASE_URL` + `TRINITY_BEDROCK_SKIP_AUTH=true` | In your LLM gateway. Agents send unsigned requests to it; it signs them and forwards to Bedrock |
| Bedrock API key | `TRINITY_BEDROCK_BEARER_TOKEN` | In **every Claude Code agent container**, as `AWS_BEARER_TOKEN_BEDROCK` |
| Default credential chain | neither | Wherever the AWS SDK finds it from inside the container, for example an instance profile the container can reach |

Use the gateway mode when you can. A Bedrock API key in the container env can be read by the agent, by any tool it runs and by anyone with a shell in the container. If you use one, prefer a short-term key, limit its policy to the inference profiles you use, and rotate it.

The gateway must forward Bedrock's streaming responses unmodified, including the `Content-Type: application/vnd.amazon.eventstream` header. See [Claude Code on Amazon Bedrock](https://code.claude.com/docs/en/amazon-bedrock) for gateway requirements.

## Before you start (AWS)

1. In the Amazon Bedrock console, open the model catalog, pick an Anthropic model and submit the use-case form (once per account).
2. Choose the region and the inference profiles you will use (for example the `us.` cross-region profiles in a `us-*` region).
3. Give the identity that calls Bedrock (the gateway's role, or the API key's identity) a policy like this. Narrow `Resource` to the inference profiles you chose and the foundation models behind them:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "InvokeClaudeOnBedrock",
      "Effect": "Allow",
      "Action": [
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream"
      ],
      "Resource": [
        "arn:aws:bedrock:*:*:inference-profile/*",
        "arn:aws:bedrock:*:*:application-inference-profile/*",
        "arn:aws:bedrock:*:*:foundation-model/*"
      ]
    },
    {
      "Sid": "ResolveInferenceProfiles",
      "Effect": "Allow",
      "Action": [
        "bedrock:ListInferenceProfiles",
        "bedrock:GetInferenceProfile"
      ],
      "Resource": "*"
    }
  ]
}
```

`InvokeModel` and `InvokeModelWithResponseStream` are the two actions every turn needs. A cross-region inference profile also needs them on the foundation model in each region the profile routes to. The second statement is optional: Claude Code uses it to discover inference profiles and to resolve an application inference profile ARN to its model (without it, each new model costs one extra request).

## Configure

In the `.env` the backend reads:

```bash
TRINITY_MODEL_PROVIDER=bedrock
TRINITY_BEDROCK_REGION=us-east-1

# Gateway mode (recommended)
TRINITY_BEDROCK_BASE_URL=https://bedrock-gateway.example.com
TRINITY_BEDROCK_SKIP_AUTH=true

# Or: Bedrock API key mode (no gateway)
# TRINITY_BEDROCK_BEARER_TOKEN=your-bedrock-api-key
```

The compose files pass these five names to the backend. Restart the backend (`./scripts/deploy/start.sh`, or `docker compose up -d backend`).

New agents are created on Bedrock. An existing Claude Code agent moves on its next start: **Start**, a restart, or anything that starts it. The start notices that its env no longer matches and recreates the container (its workspace is kept). The same happens when you change any of the five settings, or remove them to go back to Anthropic.

### Settings the backend refuses

The backend will not start, and logs the reason, when:

- `TRINITY_MODEL_PROVIDER` is anything other than empty, `anthropic` or `bedrock`;
- `bedrock` is set without `TRINITY_BEDROCK_REGION`, or the region is not shaped like an AWS region;
- `TRINITY_BEDROCK_BASE_URL` is not an `http(s)://` URL;
- `TRINITY_BEDROCK_SKIP_AUTH=true` is set without a base URL (AWS rejects unsigned requests);
- `TRINITY_BEDROCK_SKIP_AUTH=true` and `TRINITY_BEDROCK_BEARER_TOKEN` are both set.

It never falls back to the Anthropic API key. Creating an agent with such a config is refused with `503 Model provider misconfigured: ...`.

## Models

Trinity passes the agent's model to Claude Code as `--model` in Anthropic's form (`sonnet`, `opus`, or a full id such as `claude-sonnet-4-6`). In Bedrock mode Claude Code maps those to Bedrock ids itself:

- the aliases `sonnet`, `opus` and `haiku` resolve to Claude Code's built-in Bedrock defaults, or to `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL` and `ANTHROPIC_DEFAULT_HAIKU_MODEL` when set;
- a full Anthropic id resolves through the same mapping as Claude Code's model picker: a `modelOverrides` entry, the built-in Bedrock id, or a matching inference profile found at startup.

To pin models, set the `ANTHROPIC_DEFAULT_*_MODEL` names to inference profile ids (for example `us.anthropic.claude-sonnet-4-6`) in an agent's `.env`, or map ids in your gateway. Trinity does not set them for you. A model your account cannot invoke fails the turn with the error Bedrock returns.

## Verify

1. The backend log at startup has one line: `Model provider for Claude Code agents: Amazon Bedrock, region us-east-1, via https://bedrock-gateway.example.com, gateway signs requests`.
2. The agent header shows **Bedrock**, and `GET /api/subscriptions/agents/{name}/auth` returns `"auth_mode": "bedrock"`.
3. The container carries the names, and no Anthropic key. This lists names only, never values:

   ```bash
   docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' agent-<name> \
     | cut -d= -f1 | grep -E 'BEDROCK|AWS_REGION|ANTHROPIC_API_KEY|CLAUDE_CODE_OAUTH_TOKEN'
   ```

   Expect `CLAUDE_CODE_USE_BEDROCK` and `AWS_REGION` (plus the names for your mode), and neither `ANTHROPIC_API_KEY` nor `CLAUDE_CODE_OAUTH_TOKEN`.
4. Send the agent a chat message. The request appears in your gateway's log, or in the Bedrock invocation metrics in CloudWatch for the region.
5. `GET /api/ops/auth-report` (admin) lists the agent under `bedrock`.

## Limits

- **Web search**: Claude Code's WebSearch tool is not available on Amazon Bedrock.
- **The platform's own model calls** (for example Workspace thread titles) still use the Anthropic API key or a subscription when one is configured. Without either they are skipped.
- **Subscriptions** are not used while Bedrock is on. A subscription already assigned to an agent stays recorded but is not injected.
- **Cost figures** on Overview are Claude Code's own estimates, not your AWS bill.
- **`AWS_REGION`** stays settable in an agent's `.env`, because its own AWS tools read it too. A different value there sends that agent's Bedrock requests to that region.
- **Per-agent Bedrock**: an agent can no longer turn Bedrock on for itself from its `.env` (`CLAUDE_CODE_USE_BEDROCK` is the platform's). Use this instance-wide setting.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Backend exits at start with `ModelProviderConfigError` | One of the refused settings above; the message names the variable |
| Turns fail with `403` / AWS authentication failed | The calling identity lacks `bedrock:InvokeModel` / `InvokeModelWithResponseStream` on that profile or model, or the API key expired |
| `on-demand throughput isn't supported` | The model needs an inference profile id; pin one with `ANTHROPIC_DEFAULT_*_MODEL` |
| `Bedrock streaming response has content-type ...` | The gateway rewrites the stream; forward it unmodified |
| Agent still shows **API Key** or a subscription | It has not started since the change. Start it |

## Related

- [Platform Keys](platform-keys.md): the Anthropic key and subscriptions this replaces
- [Agent Runtimes](../agents/agent-runtimes.md)
- [Claude Code on Amazon Bedrock](https://code.claude.com/docs/en/amazon-bedrock)
