# Add-on surface — installed companion services get a place in the UI (ADDON-001)

> **One idea**: an add-on supplies **data**; Trinity draws it. A manifest file
> says what the add-on offers (panels, a settings form, actions), the backend
> proxies each declared item to the add-on over the internal Docker network,
> and the browser renders panels with the agent-canvas block renderer and
> settings from a declared schema. No add-on JavaScript, CSS, HTML or iframe
> ever reaches the browser.

Requirement: [infrastructure.md §8.14](../requirements/infrastructure.md).

## Why

Operators run companion services beside Trinity — policy gateways, egress
proxies, attestation jobs, cost guards. Before this, each one either had its own
dashboard on another port or injected CSS through a reverse proxy, and none of
them could offer a settings form inside Trinity. The add-on surface is the one
supported seam: generic, admin-only, data-only.

## Install = a manifest file

The backend reads `*.json` in `TRINITY_ADDONS_DIR` (default
`/etc/trinity/addons.d`). An add-on's installer bind-mounts that directory
read-only into the backend (usually in its own compose override) and puts its
manifest there. No directory, no manifest: no add-on, no UI change. There is
deliberately no registration API — the trust root is whoever can write that host
directory, which is the same person who can already edit the compose files.

The registry is re-read when a file's name, size or mtime changes
(`services/addon_service.py::load_registry`), so installing or removing an add-on
needs no backend restart. Limits: 20 manifests, 64 KiB each. A refused manifest
is listed to admins in Settings › Add-ons with its file name and reason; a
duplicate `id` loads the first file by name and refuses the second.

### Manifest (version 1)

```json
{
  "manifest_version": 1,
  "id": "example",
  "name": "Example",
  "version": "1.2.0",
  "description": "What it does, one sentence.",
  "icon": "shield",
  "base_url": "http://example-panel:8790",
  "token_file": "example.token",
  "nav": {"label": "Example"},
  "panels": [
    {"id": "overview", "title": "Overview", "path": "/panels/overview", "refresh_seconds": 30}
  ],
  "settings": {
    "path": "/settings",
    "schema": {
      "type": "object",
      "properties": {
        "mode": {"type": "string", "enum": ["enforce", "observe"], "title": "Mode"},
        "interval": {"type": "integer", "minimum": 5, "maximum": 1440},
        "host": {"type": "string", "readOnly": true}
      },
      "required": ["mode"]
    }
  },
  "actions": [
    {"id": "refresh", "label": "Refresh", "path": "/actions/refresh"},
    {"id": "stop", "label": "Stop everything", "path": "/actions/stop", "danger": true, "confirm_text": "stop"}
  ]
}
```

Validated by `models.AddonManifest` (every model `extra="forbid"`):

| Field | Rule |
|---|---|
| `id` | `^[a-z][a-z0-9-]{1,31}$` |
| `icon` | one of `puzzle shield gauge lock chart server` — drawn by Trinity |
| `base_url` | `http://<host>[:port]`; host is ONE DNS label (a Docker service name): no dots, no IP literal, not all-digit, not `localhost`, not one of Trinity's own services (`backend`, `redis`, `postgres`, …) and not a `trinity-` container name; no userinfo, path, query or fragment |
| `token_file` | a file name in the add-ons directory (resolved with `realpath`; a symlink out of the directory is refused at call time) |
| `panels[].path`, `settings.path`, `actions[].path` | `^/[A-Za-z0-9._~/-]{0,200}$`, no `..`, no `//` |
| `settings.schema` | `type: object`; properties of `string` / `boolean` / `integer` / `number` with `title`, `description`, `enum` (strings), `minimum`, `maximum`, `maxLength`, `default`, `readOnly`; `required`. Anything else (`pattern`, nested objects, …) is refused at load |
| `actions[]` | `danger: true` requires `confirm_text` |

## The add-on's HTTP contract

All requests carry `X-Trinity-Addon: <id>`, `X-Trinity-Actor: <admin username>`
and, when `token_file` is set, `Authorization: Bearer <token>`. Answers are JSON.

| Trinity sends | Add-on answers |
|---|---|
| `GET <panel.path>` | `{"blocks": [...], "updated_at"?: ISO, "summary"?: str}` — blocks in the canvas vocabulary `{id?, kind, title?, payload}`, kinds `kpi table timeline markdown chart diagram json` (≤ 30 blocks) |
| `GET <settings.path>` | `{"values": {...}, "note"?: str}` — Trinity keeps only declared keys |
| `PUT <settings.path>` `{"values": {...}}` | the same shape as GET after applying; 400/422 `{"error": "..."}` is relayed to the admin as a 422 |
| `POST <action.path>` `{}` | `{"ok": bool, "message"?: str}` |

Payload shapes per kind are the canvas ones ([agent-canvas.md](agent-canvas.md)):
`kpi {tiles:[{label,value,...}]}`, `table {columns, rows}`, `timeline {events}`,
`markdown {markdown}`, `chart` per `canvasUtils.chartModel`, `diagram {mermaid}`.

## Backend

`routers/addons.py` → `services/addon_service.py` (no DB layer: manifests are
files and settings belong to the add-on).

| Route | Does |
|---|---|
| `GET /api/addons` | installed add-ons (summaries — never `base_url` or the token) + refused manifests |
| `GET /api/addons/{id}/panels/{panel_id}` | proxy the declared panel; validate with `AddonPanelResponse` (the canvas `CanvasBlock` model, minus `html`/`image`) |
| `GET /api/addons/{id}/settings` | `{schema, values, note}` |
| `PUT /api/addons/{id}/settings` | validate `values` against the schema (unknown, wrong type, out of range, read-only → 422 naming the field), forward, audit |
| `POST /api/addons/{id}/actions/{action_id}` | `danger` needs `{"confirm": confirm_text}` exactly (else 422, nothing sent), forward, audit |

Every route is `require_admin`, which also refuses agent, connector and
out-of-allowlist MCP scopes (Invariant #8). `# mcp: none`: settings writes and
actions are grants, and panel reads are UI rendering.

### The proxy (why it is SSRF-safe)

Nothing from the request becomes part of the upstream URL: the route names a
panel/action id, the service looks up its declared path, and an undeclared id is
a 404 before any network call. For the host:

1. `base_url` is validated at load (single label, reserved names refused).
2. At call time the name is resolved and **every** answer must be private and
   not loopback, link-local, multicast, unspecified or reserved — a name that
   also resolves publicly is refused.
3. The request goes to the **resolved address** with the `Host` header set, so
   a DNS answer cannot change between the check and the connect (no rebinding).
4. `follow_redirects=False` (a 3xx is a 502 naming the redirect),
   `trust_env=False` (no `HTTP(S)_PROXY` detour), 5 s timeout, JSON only,
   streamed with a 1 MiB cap.

An unreachable or misbehaving add-on is a 502 with a readable reason; the page
shows it in that panel only.

### Audit

`PUT …/settings` → `configuration` / `addon_settings_change` with
`details = {keys: [...sorted], status}` — keys, never values (a setting may be
sensitive). `POST …/actions/…` → `addon_action` with `{action, status}`.
Refused attempts are audited too (status 422/404/502).

## Frontend

- `stores/addons.js` — list, per-panel state (`data / error / hasLoaded / stale`),
  per-add-on settings state; a failed refresh keeps the last panel and sets
  `stale` (never a synthetic empty payload).
- `utils/addons.js` — pure: schema → fields, pre-validation mirroring the
  backend, changed-key diff, nav links. Covered by `tests/unit/addonUtils.spec.js`.
- `components/addons/` — `AddonPanel` (renders each block with
  `canvas/CanvasBlock.vue`, skeleton → blocks / LoadFailed / stale note),
  `AddonSettingsForm` (BaseSelect/BaseInput/BaseToggle from the schema; opens
  pre-filled; only changed keys are sent; InlineError on refusal),
  `AddonActions` (a danger action opens a BaseModal that requires the confirm
  text typed; Cancel is the safe focus), `AddonIcon`.
- **Settings › Add-ons** (`components/settings/AddonsPanel.vue`) — offered only
  to a verified admin while an add-on is installed or a manifest was refused.
- **`/addons/:id`** (`views/AddonPage.vue`, `requiresAdmin`) — panels in the
  main column, actions and settings beside them. Its nav link
  (`navLinks.js` `addonLinks`) is appended after every built-in link, so the
  priority+ strip folds it into "N more" first; non-admins never get it.

## Out of scope (v1)

Non-admin viewers; push updates (panels refresh on `refresh_seconds` or on
demand); add-ons on a remote host (TLS, non-container names); add-on-provided
icons or styles.
