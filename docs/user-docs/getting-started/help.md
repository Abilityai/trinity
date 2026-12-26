# Getting Help

Get instant answers about Trinity through the AI-powered documentation assistant, or connect with the community.

## Trinity Docs Q&A Bot

Ask questions about Trinity and get grounded answers from the documentation.

### In Your Editor (MCP)

Add the standalone docs assistant to Claude Code, Claude Desktop, Cursor, or any
MCP client — no Trinity instance or API key required:

```bash
# Claude Code
claude mcp add trinity-docs -- npx -y trinity-docs-mcp
```

```json
{
  "mcpServers": {
    "trinity-docs": {
      "command": "npx",
      "args": ["-y", "trinity-docs-mcp"]
    }
  }
}
```

This gives your assistant an `ask_trinity` tool (multi-turn Q&A over these docs)
and `get_agent_requirements` (the Trinity Compatible Agent Guide). Requires
Node.js ≥ 18. Details: [`src/helper-mcp/`](https://github.com/abilityai/trinity/tree/main/src/helper-mcp).

### CLI Usage

```bash
./scripts/ask-trinity.sh "How do I create an agent?"
./scripts/ask-trinity.sh "What credentials do agents need?"
./scripts/ask-trinity.sh "How do I troubleshoot a stuck agent?"
```

### API Usage

```bash
curl -X POST \
  -H "Content-Type: application/json" \
  "https://us-central1-mcp-server-project-455215.cloudfunctions.net/ask-trinity" \
  -d '{"question": "How do I schedule an agent task?"}'
```

**Response:**
```json
{
  "answer": "To schedule an agent task...",
  "state": "SUCCEEDED"
}
```

No authentication required. The bot uses Vertex AI Search with Gemini to generate answers from the onboarding documentation. When a relevant page exists, the answer ends with a **Read more:** line linking up to two pages on the docs site, and, when a relevant video exists, a **Watch:** line with up to two videos. A link that the docs site's own catalogue does not list is removed from the answer rather than shown.

## Report a Bug, Request a Feature, or Send Feedback

Use the floating **Help widget** to file a report without leaving Trinity. The widget has four tabs:

- **Ask** -- Query the docs Q&A bot (above).
- **Bug** -- Report something that isn't working.
- **Feature** -- Request a new capability.
- **Feedback** -- Send general feedback privately to the Trinity team.

### How it works

1. Pick the **Bug**, **Feature**, or **Feedback** tab.
2. Enter a title and description. Optionally leave a contact email if you want a reply.
3. Review the **see-before-send** screen, which shows exactly what will be submitted.
4. Confirm to send. Nothing is submitted until you confirm.

### Where reports go

- Every report is emailed to the Trinity team.
- **Bug** and **Feature** reports are held for a person on the team to read first. One that is a real report is then filed as a labelled GitHub issue in [`abilityai/trinity`](https://github.com/abilityai/trinity/issues), which is public, so write it as if anyone can read it. The success screen says **Sent to the Trinity team** and shows no link while the report is held; if a report was published at once, the success screen links to the issue.
- **Feedback** is private -- it is emailed to the Trinity team only and never made public.
- A contact email you provide rides only the private team email (as the reply-to) and is never written into a public issue.
- The title is sent as one plain line: line breaks, links, images and heading marks are removed, and the review screen shows the title as it will be sent.
- Reports are limited per instance per day. Over the limit a report is refused and the widget says so, naming the limit when the intake gives it; try again later.

### What's captured

Each report includes a small diagnostics bundle to speed up triage: app version and git commit, the current page, browser user agent, viewport, OS, and the last few console errors or warnings. Tokens, credentials, emails, and private IP addresses are automatically scrubbed -- both before you review and again on the server -- so secrets aren't exposed in a public issue. You see the already-scrubbed payload on the review screen.

Your self-hosted instance never stores a GitHub token; reports post to an Ability.ai-operated intake endpoint that delivers them to the team. Operators can disable the report tabs or repoint the intake URL at build time.

## Other Resources

| Resource | Description |
|----------|-------------|
| [GitHub Issues](https://github.com/abilityai/trinity/issues) | Report bugs and request features |
| [GitHub Discussions](https://github.com/abilityai/trinity/discussions) | Ask questions and share ideas |
| [Platform Demo](https://youtu.be/ivljtZqsxeo) | Full UI walkthrough, end to end |
| [Video Library](../videos.md) | Workshops, demos, and deep-dives, newest first |
| [API Docs](http://localhost:8000/docs) | Interactive Swagger documentation |

## See Also

- [Overview](overview.md) — What is Trinity
- [Setup](setup.md) — Installation and configuration
- [Quick Start](quick-start.md) — Create your first agent
