# Feature Flow: Product Analytics on a Hosted Instance (trinity-enterprise#1872)

> **Status**: ✅ Implemented (frontend loader; the gate and transport live in the private module and are documented there).
> **Requirements**: `docs/memory/requirements/lifecycle-observability.md` §45.3. User docs: `docs/user-docs/operations/telemetry.md` → Product analytics on a hosted instance.
> **Open-core**: the OSS tree holds an inert loader only. Whether analytics runs, the project key and where events go are the private module's to say at run time; none of them is written in this repository (guarded by `tests/unit/test_ent1872_no_vendor_host.py`).

## The promise

On a self-installed instance the app makes one config read, is told `offered: false`, and nothing is imported, sent or recorded. An OSS build with no private module gets a 404 on that read and behaves the same. Only when the private module answers `on` is the SDK chunk imported, and even then only for the signed-in operator app.

## Surfaces

| Surface | Where | What it does |
|---|---|---|
| Facade | `src/frontend/src/utils/productAnalytics.js` | `start()` / `stop()` / `track()` / `page()`. Reads `CONFIG_PATH` on page load and sign-in; while on, renews every `RENEW_MS` (10 min) and on return to the tab. A read that answers off or fails stops everything, resets the SDK's identity and is not asked again until the next page load or sign-in (`renews()`). The page view raised before the SDK loaded is kept (the latest) and sent once by `start()`. Sign-out stops it. |
| Event registry | `src/frontend/src/utils/analyticsEvents.js` | The one list of events and their property shapes (enums, counts, route and tab names; never a name or free text). `clean()` / `admit()` drop anything unlisted. Adding an event is one entry here plus its `track()` call. |
| SDK chunk | `src/frontend/src/utils/productAnalyticsSdk.js` | Lazily imported. Every capture option pinned in code (remote config preloaded, never fetched). Four masking layers: all text and inputs masked; attributes masked; `[data-analytics-block]` subtrees, images, canvas, media and frames not serialised; `before_send` runs the registry and rewrites every URL to the route template. |
| Store + router hook | `src/frontend/src/stores/productAnalytics.js`, router `afterEach` | Holds the `{offered, on}` view; sends page views with the route template, never the real path. Unmeasured: `UNMEASURED_ROUTES`, any route without `requiresAuth`, and a Workspace route unless it is the operator's own platform session (`isMeasured`). |
| Settings note | `src/frontend/src/components/settings/ProductAnalyticsNote.vue` (Settings → General, below Usage sharing) | Read-only line, shown only where analytics is offered. No switch. |

## Track points

`track()` calls sit at the point an action succeeded, e.g. `stores/agents.js` (`agent_created`, page create), `stores/assistant.js` (`agent_created` with `source: 'assistant'` and `created_count` when the panel reads back a finished build, counted once per card; `subscription_page_opened` with `from`, the route name), `HelpChatWidget.vue` (`help_opened` with `tab`, one of `HELP_TABS`; any other value is sent as `other`), `stores/workflows.js`, `stores/clientPortal.js` (the operator's own Workspace only).

## Guards

| Test | Proves |
|---|---|
| `tests/unit/test_ent1872_no_vendor_host.py` | No tracked file names a vendor host or holds a project key; the served CSP and compose files name no vendor. |
| `src/frontend/tests/unit/productAnalyticsMasking.spec.js` | The real pinned SDK records a page seeded with sentinel strings; every outgoing body is decoded and no sentinel is found, and a full snapshot was captured. |
| `src/frontend/tests/unit/analyticsBlock.spec.js` | The sensitive containers carry `data-analytics-block`, including the operator Workspace's message list, room transcript, file preview, credential field and inbox reading pane. |
| `src/frontend/tests/unit/analyticsEvents.spec.js` | Unlisted events and properties are dropped. |
| `src/frontend/tests/unit/productAnalytics*.spec.js` | Inert when off, stop on off/sign-out, the track points fire on success with no names. |
