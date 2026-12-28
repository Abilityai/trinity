# Connect this computer to Trinity

Trinity instance: {{INSTANCE_URL}}

If the address above reads `THE-TRINITY-ADDRESS-FROM-YOUR-CONNECT-LINE`, use the
address from the line you were given everywhere below.

You were given a one-time connect code by the person you work for. These steps
trade it, once, for an access key to this Trinity's tools and save that key in
your own settings. The code works once, within 10 minutes of being issued.

## Rules

1. **Never show the key.** Do not print it, repeat it, summarise it, or put it in
   the chat, in a tool input or in a tool output. Never put it on a command line
   (no `--header` flags, no `echo`).
2. **Run one script that does everything.** The script reads the answer from
   Trinity and writes the settings file itself, with file mode `0600`. It must
   print only `connected`, or the refusal `code` and `message`, and nothing else.
3. **The code may appear in the script; the key may not.** The code is single
   use and is spent by this call.

## The call

`POST {{INSTANCE_URL}}/api/mcp/connect` with a JSON body:

```json
{"code": "<the one-time code>", "computer_name": "<this computer's hostname>"}
```

A success answers `200` with `api_key`, `mcp_url`, `server_name` and
`transport`. A refusal answers `{"detail": {"code": "...", "message": "..."}}`;
print the code and message and stop. Do not retry a refused code: the person
gets a new one in Trinity under Settings → MCP Keys → Connect my computer.

## Claude Code

Run this with `python3`, putting the one-time code in place of `PASTE-CODE-HERE`.
It saves the server `trinity` in your user-level settings (`~/.claude.json`).

```bash
python3 - <<'PY'
import json, os, socket, sys, tempfile, urllib.error, urllib.request

INSTANCE = "{{INSTANCE_URL}}"
CODE = "PASTE-CODE-HERE"

body = json.dumps({"code": CODE, "computer_name": socket.gethostname()[:64] or "computer"}).encode()
req = urllib.request.Request(INSTANCE + "/api/mcp/connect", data=body,
                             headers={"Content-Type": "application/json"}, method="POST")
try:
    with urllib.request.urlopen(req, timeout=30) as resp:
        answer = json.load(resp)
except urllib.error.HTTPError as err:
    try:
        detail = json.load(err).get("detail", {})
    except Exception:
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    print("refused:", detail.get("code", err.code), "-", detail.get("message", ""))
    sys.exit(1)
except Exception as err:
    print("refused: unreachable -", type(err).__name__)
    sys.exit(1)

path = os.path.expanduser("~/.claude.json")
try:
    with open(path) as fh:
        settings = json.load(fh)
except FileNotFoundError:
    settings = {}
settings.setdefault("mcpServers", {})[answer["server_name"]] = {
    "type": answer["transport"],
    "url": answer["mcp_url"],
    "headers": {"Authorization": "Bearer " + answer["api_key"]},
}
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w") as fh:
    json.dump(settings, fh, indent=2)
os.chmod(tmp, 0o600)
os.replace(tmp, path)
print("connected")
PY
```

Then tell the person: "Connected. Restart Claude Code (or run /mcp) to load the
Trinity tools." Say nothing about the key.

## Any other coding agent

Make the same call from one script and have that script write the answer into
your own MCP settings file (file mode `0600`), printing only `connected` or the
refusal:

- Server name: the answer's `server_name` (`trinity`).
- Transport: streamable HTTP (the answer's `transport`, `http`).
- URL: the answer's `mcp_url`.
- Header: `Authorization: Bearer <api_key>`.

## Optional: the Trinity plugin

If the Trinity plugin is installed, the person can instead run:

```
/trinity:connect {{INSTANCE_URL}} <the one-time code>
```

## What this creates

One access key, owned by the person who issued the code and named after this
computer. It acts as that person. They can see and revoke it at any time in
Trinity under Settings → MCP Keys.
