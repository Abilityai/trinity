# Feature: Agent Avatars (AVATAR-001, AVATAR-002, AVATAR-003, AVATAR-004)

## Overview
AI-generated circular avatars for agents using Gemini image generation, with a reference image system for quick variations, two-button hover UI, and fallback to deterministic gradient initials. Display images are optimized to WebP format (~30-50KB) via Pillow; reference images stay as full-quality PNG for Gemini input.

## User Story
As an agent owner, I want to generate a custom avatar for my agent from a text description, and quickly regenerate variations without re-entering my prompt, so that my agents are visually distinguishable across the platform.

## Entry Points
- **UI (Generate/Edit, in place)**: `src/frontend/src/components/AgentHeader.vue` - owner-only hover overlay on the header avatar: two buttons (next emotion + change prompt) when an avatar with an identity prompt exists, else a camera. Moved to Settings by trinity-enterprise#887, restored by trinity-enterprise#955; Settings › General › Identity › Avatar (`agent-settings/GeneralPane.vue`) keeps the same verbs as the full path
- **UI (Display)**: `src/frontend/src/components/AgentAvatar.vue` - Reusable avatar component (5 sizes)
- **UI (Modal)**: `src/frontend/src/components/AvatarGenerateModal.vue` - Generation modal with reference preview, and **Upload image** (AVATAR-004)
- **API (Generate)**: `POST /api/agents/{agent_name}/avatar/generate`
- **API (Regenerate)**: `POST /api/agents/{agent_name}/avatar/regenerate`
- **API (Serve display)**: `GET /api/agents/{agent_name}/avatar`
- **API (Serve reference)**: `GET /api/agents/{agent_name}/avatar/reference`
- **API (Identity)**: `GET /api/agents/{agent_name}/avatar/identity`
- **API (Delete)**: `DELETE /api/agents/{agent_name}/avatar`
- **API (Upload)**: `PUT /api/agents/{agent_name}/avatar` (multipart, field `file`; AVATAR-004)

---

## Frontend Layer

### Components

#### AgentAvatar.vue (reusable display component)
- **File**: `src/frontend/src/components/AgentAvatar.vue`
- Props: `name` (required), `avatarUrl` (nullable), `size` (sm/md/lg/xl/2xl)
- Sizes: sm=24px, md=32px, lg=48px, xl=64px, 2xl=96px
- Shows `<img>` when `avatarUrl` is set; on `@error` falls back to initials
- Fallback: deterministic gradient from agent name hash + 2-letter initials
- Gradient uses `hsl(hash%360, 65%, 45%)` to `hsl((hash+40)%360, 65%, 55%)`

#### AgentHeader.vue (avatar trigger - two-button hover UI with crossfade)
- **File**: `src/frontend/src/components/AgentHeader.vue` (the overlay block under the `group` avatar wrapper; `data-testid="agent-header-avatar-{add,change,cycle}"`, owners only — `can_share && !is_system`; hover **or focus-within** reveals it, so the keyboard reaches the verbs)
- Avatar sits on left edge of card at `absolute left-0 top-3 -translate-x-1/2` (50% in, 50% out)
- Wrapped in indigo ring border (`border-[3px] border-indigo-400`) with `overflow-hidden`
- **Crossfade transition** (AVATAR-002): Avatar wrapped in `<Transition name="avatar-crossfade">` inside a `relative w-24 h-24` container. Both leaving and entering elements are `absolute inset-0`, creating a true crossfade (1s ease) when `emotionAvatarUrl` changes.
- Two hover states:
  1. **Avatar exists with prompt**: Two buttons side by side:
     - Left: refresh icon (circular arrows) - emits `cycle-emotion` (instant emotion swap)
     - Right: pencil icon - emits `open-avatar-modal` (open modal for new reference)
  2. **No avatar or no prompt**: Single camera icon - emits `open-avatar-modal`
- Only visible to owners (`agent.can_share && !agent.is_system`)
- Props: `hasAvatarPrompt` (Boolean), `emotionAvatarUrl` (String, nullable)
- Emits: `open-avatar-modal`, `cycle-emotion`

#### AvatarGenerateModal.vue (generation modal with reference preview)
- **File**: `src/frontend/src/components/AvatarGenerateModal.vue`
- Props (line 86-92): `show`, `agentName`, `initialPrompt`, `currentAvatarUrl`, `hasReference` (Boolean)
- Emits: `close`, `updated`
- **Reference preview** (line 7-25): When `hasReference` is true, shows:
  - Left: small (w-16 h-16) reference image loaded from `/api/agents/{name}/avatar/reference?v={Date.now()}`
  - Arrow chevron icon between images
  - Right: current avatar via AgentAvatar component (xl size)
  - Labels "Reference" and "Current" beneath each
- **Generate button label** (line 73): Shows "New Reference" when `hasReference` is true, otherwise "Generate"
- **Generate action** (line 108-124): calls `POST /api/agents/{agentName}/avatar/generate` with `{identity_prompt}`
- **Remove Avatar** (line 126-139): calls `DELETE /api/agents/{agentName}/avatar`
- Contains textarea for identity prompt (500 char max, line 31-38)

#### Usage Locations

| Location | File | Line | Size | Context |
|----------|------|------|------|---------|
| Agent Detail Header | `src/frontend/src/components/AgentHeader.vue` | 6 | 2xl | Overlapping left edge of card, ring border, hover overlay |
| Dashboard Graph Nodes | `src/frontend/src/components/AgentNode.vue` | 24-30 | xl | Absolutely positioned on left edge of tile (50% in, 50% out), `border-2` ring (indigo or purple for system agents), `shadow-md`; top rows use `pl-5` to clear avatar |
| Dashboard List rows (all breakpoints) | `src/frontend/src/components/AgentListPanel.vue` | — | md | Half out of the row card (absolute, -translate-x-1/2), ring border (purple for system agents). The standalone Agents page was retired into this panel (trinity-enterprise#260) |
| Dashboard Timeline | `src/frontend/src/components/ReplayTimeline.vue` | 142 | lg | Vertically centered in tile, `border-2` ring (indigo/purple), `shadow-sm` |

### State Management

No dedicated store. Avatar state is managed locally in AgentDetail.vue:

- `showAvatarModal = ref(false)`
- `avatarIdentityPrompt = ref('')`
- `avatarHasReference = ref(false)`
- `availableEmotions = ref([])` — list of emotion names from API (AVATAR-002)
- `emotionAvatarUrl = ref(null)` — current emotion URL, overrides base avatar (AVATAR-002)
- `emotionCycleTimer = ref(null)` — setInterval handle for 30s cycling (AVATAR-002)
- `loadAvatarIdentity()` called on mount
- `@open-avatar-modal="showAvatarModal = true"` handler on AgentHeader
- `@cycle-emotion="cycleEmotion"` handler on AgentHeader — instant emotion swap (AVATAR-002)
- `:has-avatar-prompt` and `:emotion-avatar-url` props passed to AgentHeader
- `AvatarGenerateModal` component with `has-reference` prop

### API Calls

```javascript
// Load identity prompt + reference status on mount (AgentDetail.vue:638-648)
const response = await axios.get(`/api/agents/${agent.value.name}/avatar/identity`, {
  headers: authStore.authHeader
})
avatarIdentityPrompt.value = response.data.identity_prompt || ''
avatarHasReference.value = response.data.has_reference || false

// Generate avatar (AvatarGenerateModal.vue:114) — creates BOTH display + reference
await axios.post(`/api/agents/${agentName}/avatar/generate`, {
  identity_prompt: identityPrompt
})

// Load available emotions (AgentDetail.vue — AVATAR-002)
const response = await axios.get(`/api/agents/${agent.value.name}/avatar/emotions`)
availableEmotions.value = response.data.emotions || []

// Remove avatar + reference (AvatarGenerateModal.vue:131)
await axios.delete(`/api/agents/${agentName}/avatar`)
```

### Avatar URL Construction

The avatar URL includes a cache-busting `?v=` timestamp query parameter:

```javascript
// Backend constructs URL in two places:
// 1. agents.py:312 (single agent detail)
avatar_url = f"/api/agents/{agent_name}/avatar?v={identity['updated_at']}"

// 2. helpers.py:157 (agent list batch query)
avatar_url = f"/api/agents/{agent_name}/avatar?v={avatar_updated_at}"
```

The `avatar_url` field is included in agent data returned by both `GET /api/agents` (list) and `GET /api/agents/{name}` (detail).

### Data Flow for Dashboard Nodes

```
helpers.py:get_accessible_agents() -> agent_dict["avatar_url"]
  -> stores/network.js:460 -> avatarUrl: agent.avatar_url || null
    -> AgentNode.vue:24-30 -> <AgentAvatar :avatar-url="data.avatarUrl" size="xl" />
       (absolutely positioned on left edge, matching AgentHeader.vue pattern)
```

System agents also get avatarUrl at `stores/network.js:426`.

### On Avatar Updated (refresh cycle)

```
AvatarGenerateModal emits 'updated'
  -> AgentDetail.vue @updated="onAvatarUpdated"
    -> onAvatarUpdated():
      1. await loadAgent()          -- re-fetches agent with new avatar_url (cache-busted)
      2. await loadAvatarIdentity() -- re-fetches identity prompt + reference status
      3. stopEmotionCycling()       -- old emotions are invalid (AVATAR-002)
      4. Poll every 15s for new emotions (up to 12 attempts / 3 min)
      5. startEmotionCycling() once any emotions appear
```

### On Cycle Emotion (instant swap, AVATAR-002)

```
AgentHeader emits 'cycle-emotion'
  -> AgentDetail.vue @cycle-emotion="cycleEmotion"
    -> cycleEmotion():
      1. Pick random emotion from availableEmotions
      2. Extract stable version from agent.avatar_url (?v={updated_at})
      3. Set emotionAvatarUrl to /api/agents/{name}/avatar/emotion/{emotion}?v={updated_at}
         (stable key enables browser caching — same emotion URL until avatar is regenerated)
      4. AgentHeader crossfade transition renders new image (1s ease)
```

---

## Backend Layer

### Router: `src/backend/routers/avatar.py`

Registered in `src/backend/main.py:356`:
```python
app.include_router(avatar_router)  # Agent Avatars (AVATAR-001)
```

Prefix: `/api/agents`, Tags: `["avatars"]`

#### Endpoint: GET `/{agent_name}/avatar`
- **Auth**: None (public asset)
- **Returns**: `FileResponse` — checks `.webp` first, falls back to `.png` for legacy avatars
- **Content-Type**: `image/webp` (new avatars) or `image/png` (legacy fallback)
- **Cache**: `Cache-Control: public, max-age=86400` (24 hours)
- **Error**: 404 if neither `.webp` nor `.png` file exists. A name the avatar store's barrier refuses (`utils/avatar_paths.py`: it would leave the store, carries a NUL byte or a path separator, or has a path component over 255 bytes) gets the same 404, so it reads exactly like a missing file

#### Endpoint: GET `/{agent_name}/avatar/reference` (line 45)
- **Auth**: None (public asset)
- **Returns**: `FileResponse` with PNG from `/data/avatars/{agent_name}_ref.png`
- **Cache**: `Cache-Control: no-cache` (always fresh -- reference may change on re-generate)
- **Error**: 404 if no reference image exists, or the name is one the barrier refuses (same rule as above)

#### Endpoint: GET `/{agent_name}/avatar/identity`
- **Auth**: Required (access control check via `can_user_access_agent`)
- **Returns**: `{agent_name, identity_prompt, updated_at, has_avatar, has_reference}`
- **`has_avatar`**: checks `.webp` OR `.png` existence
- **`has_reference`**: checks `{agent_name}_ref.png` existence
- **Error**: 403 if user cannot access agent

#### Endpoint: POST `/{agent_name}/avatar/generate`
- **Auth**: Required (owner or admin only)
- **Request Body**: `{identity_prompt: string}` (max 500 chars)
- **Flow**:
  1. Validate ownership (owner or admin)
  2. Validate prompt (non-empty, <= 500 chars)
  3. Check image generation service availability (GEMINI_API_KEY)
  4. Call `service.generate_image(prompt, use_case="avatar", aspect_ratio="1:1", refine_prompt=True, agent_name=agent_name)`
  5. Save optimized WebP display avatar: `/data/avatars/{agent_name}.webp` via `optimize_avatar()`
  6. Save full-quality PNG reference: `/data/avatars/{agent_name}_ref.png` (raw Gemini output)
  7. Remove legacy `.png` display avatar if present
  8. Delete existing emotion files (both `.webp` and `.png`)
  9. Kick off background emotion generation
  10. Update DB: `db.set_avatar_identity(agent_name, prompt, timestamp)`
- **Returns**: `{agent_name, identity_prompt, refined_prompt, updated_at}`
- **Key**: Display avatar is optimized WebP (~30-50KB). Reference stays full-quality PNG for Gemini variation input.
- **Errors**: 404 (not found), 403 (not owner), 400 (empty/too long), 501 (no API key), 422 (generation failed)

#### Endpoint: POST `/{agent_name}/avatar/regenerate`
- **Auth**: Required (owner or admin only)
- **Request Body**: None (empty POST)
- **Flow**:
  1. Validate ownership
  2. Check reference image exists at `/data/avatars/{agent_name}_ref.png`
  3. Check stored identity prompt exists in DB
  4. Check image generation service availability
  5. Read reference bytes: `ref_path.read_bytes()`
  6. Call `service.generate_variation(prompt, reference_image=reference_bytes, aspect_ratio="1:1", agent_name=agent_name)`
  7. Save optimized WebP to display only: `/data/avatars/{agent_name}.webp` via `optimize_avatar()` — reference stays unchanged
  8. Update DB timestamp
- **Returns**: `{agent_name, identity_prompt, updated_at}`
- **Errors**: 404 (agent not found / no reference image / no identity prompt), 403, 501, 422

#### Endpoint: DELETE `/{agent_name}/avatar`
- **Auth**: Required (owner or admin only)
- **Flow**:
  1. Validate ownership
  2. Delete display avatar (both `.webp` and `.png`)
  3. Delete reference: `{agent_name}_ref.png`
  4. Delete emotion variants (both `.webp` and `.png` for each emotion)
  5. Clear DB: `db.clear_avatar_identity(agent_name)`
- **Returns**: `{message: "Avatar removed for {agent_name}"}`

### Image Generation Pipeline

The avatar generation uses the shared image generation service (IMG-001).

**File**: `src/backend/services/image_generation_service.py`

**Models** (lines 29-30):
- Text model (prompt refinement): `GEMINI_TEXT_MODEL` (default `gemini-3.5-flash`, env-overridable — #1130)
- Image model (image generation): `gemini-nano-banana-2.1` (latest image model)

**Generate flow** (`generate_image()`, line 71):
1. **Prompt Refinement** (lines 122-128): Gemini 2.0 Flash rewrites the raw identity prompt using avatar-specific best practices
2. **Image Generation** (lines 131-156): the `GEMINI_IMAGE_MODEL` model (default `gemini-nano-banana-2.1`, #4717) generates the actual PNG

**Variation flow** (`generate_variation()`, line 313):
1. Wraps the stored prompt with variation instructions (lines 343-349):
   ```
   "Generate a new variation of this portrait. Keep the same subject identity,
   features, and overall style but create a fresh natural variation -- slightly
   different expression, micro-changes in lighting angle, or subtle pose shift.
   The result should look like a different photo from the same session."
   ```
2. Calls `_call_gemini_image()` with reference image bytes as `inlineData` part (lines 351-357)

**Reference image support in `_call_gemini_image()`** (line 232):
- Accepts optional `reference_image: bytes` and `reference_mime_type: str` parameters
- When reference provided, it is included as an `inlineData` part before the text prompt (lines 256-262)
- The parts list is: `[{inlineData: {mimeType, data: base64}}, {text: prompt}]`

### Image Optimization Pipeline

**File**: `src/backend/utils/image_optimize.py`
**Dependency**: `Pillow==13.0.0` (added to `docker/backend/Dockerfile`)

```python
optimize_avatar(image_bytes: bytes, max_size: int = 512) -> bytes
```

1. Opens raw image bytes (PNG from Gemini, typically ~1024x1024, 1.2-2.0 MB)
2. Resizes to fit within `max_size x max_size` preserving aspect ratio (via `Image.thumbnail` with `LANCZOS`)
3. Converts to WebP format with quality=85
4. Returns WebP bytes (~30-50KB)

**Applied to**: Display avatars (main + emotions). **NOT applied to**: Reference images (Gemini needs full-quality input).

### Avatar Prompt Engineering (Dark Mode Style)

**File**: `src/backend/services/image_generation_prompts.py:166-227`

The avatar prompt (`AVATAR_BEST_PRACTICES`) uses a **consistency-through-extreme-specificity** approach with a **dark mode aesthetic** that matches the Trinity UI:

**Fixed Technical Specification** (appended to every refined prompt):
- **Framing**: extreme close-up, face filling 85-90% of frame, centered, front-facing
- **Background**: dark slate-navy (#1a1f2e) to dark charcoal (#111827) -- matches UI `bg-gray-900`
- **Lighting**: single soft key light upper-left 45deg, cool 5600K color temperature, subtle indigo-blue rim light (#6366f1) on right edge -- matches UI indigo accent color
- **Color grading**: modern digital, cool desaturated palette, deep rich shadows, clean highlight rolloff, no film grain, sharp and clean
- **Lens**: 85mm f/1.4 prime, shallow DOF on background only
- **Style**: modern studio portrait photograph, photographic realism
- **No text, no watermarks, no labels**
- **Circular crop safe**: nothing important in corners

**Subject description rules**: preserve ALL user details literally, add only missing defaults (expression, pose), be literal not creative, front-facing or very slight 3/4 turn.

### Avatar URL in Agent Data

Two code paths construct the `avatar_url` field:

1. **Single agent detail** (`src/backend/routers/agents.py:309-314`):
   ```python
   identity = db.get_avatar_identity(agent_name)
   if identity and identity.get("updated_at"):
       agent_dict["avatar_url"] = f"/api/agents/{agent_name}/avatar?v={identity['updated_at']}"
   ```

2. **Agent list (batch)** (`src/backend/services/agent_service/helpers.py:154-159`):
   ```python
   avatar_updated_at = metadata.get("avatar_updated_at")
   agent_dict["avatar_url"] = (
       f"/api/agents/{agent_name}/avatar?v={avatar_updated_at}"
       if avatar_updated_at else None
   )
   ```

### Avatar Cleanup on Agent Operations

**On Delete** (`src/backend/routers/agents.py`):
- Deletes display avatar (both `.webp` and `.png`)
- Deletes reference: `{agent_name}_ref.png`
- Deletes all emotion variants (both `.webp` and `.png` for each emotion)

**On Rename** (`src/backend/services/agent_service/rename.py::_move_avatars`):
- Renames display avatar (both `.webp` and `.png` if they exist)
- Renames reference: `{agent_name}_ref.png` → `{new_name}_ref.png`
- Renames all emotion variants (both `.webp` and `.png` for each emotion)
- Both paths of every move go through `utils/avatar_paths.avatar_path_or_none`; a pair either side of which the barrier refuses is skipped, so nothing is moved out of the store or onto another agent's files

### Configuration

```python
# src/backend/config.py:104
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "") or os.getenv("GOOGLE_API_KEY", "")
```

Avatar directory: `/data/avatars/` (`utils/avatar_paths.AVATAR_DIR`; created on first write by `ensure_avatar_store()`, at the normalised path the barrier checks against; bind-mounted from host)

Files per agent:
- `/data/avatars/{agent_name}.webp` — optimized display avatar (~30-50KB, served by `GET /avatar`)
- `/data/avatars/{agent_name}_ref.png` — full-quality reference image (served by `GET /avatar/reference`, used as Gemini input)
- `/data/avatars/{agent_name}_emotion_{emotion}.webp` — optimized emotion variants (8 files, ~30-50KB each)

Legacy `.png` display/emotion files are served via fallback until the avatar is regenerated.

---

## Data Layer

### Schema Changes

**Table**: `agent_ownership` (modified)

Two columns added by migration #24:

```sql
avatar_identity_prompt TEXT,  -- User's character description
avatar_updated_at TEXT         -- ISO timestamp for cache-busting
```

**File**: `src/backend/db/schema.py:65-66` (in CREATE TABLE definition)

### Migration #24

**File**: `src/backend/db/migrations.py:647-666`
**Function**: `_migrate_agent_avatar_columns(cursor, conn)`

```python
new_columns = [
    ("avatar_identity_prompt", "TEXT"),
    ("avatar_updated_at", "TEXT"),
]
# Uses ALTER TABLE ADD COLUMN (idempotent check via PRAGMA table_info)
```

### Database Operations

**File**: `src/backend/db/agents.py:802-845` (AgentOperations class)

| Method | Line | Description |
|--------|------|-------------|
| `set_avatar_identity(agent_name, prompt, updated_at)` | 806 | UPDATE agent_ownership SET avatar_identity_prompt, avatar_updated_at |
| `get_avatar_identity(agent_name)` | 818 | SELECT avatar_identity_prompt, avatar_updated_at |
| `clear_avatar_identity(agent_name)` | 834 | UPDATE SET NULL for both columns |

**Delegation**: `src/backend/database.py:418-425` delegates to `self._agent_ops`:
```python
def set_avatar_identity(self, agent_name, prompt, updated_at):
    return self._agent_ops.set_avatar_identity(agent_name, prompt, updated_at)
def get_avatar_identity(self, agent_name):
    return self._agent_ops.get_avatar_identity(agent_name)
def clear_avatar_identity(self, agent_name):
    return self._agent_ops.clear_avatar_identity(agent_name)
```

### Batch Query Integration

The `get_all_agent_metadata()` method (`src/backend/db/agents.py:846`) includes `avatar_updated_at` in its single-query result (line 880) to avoid N+1 queries on the agent list page.

---

## Side Effects

- **File System**: Display avatars stored as optimized WebP at `/data/avatars/{agent_name}.webp` (~30-50KB); reference images as full-quality PNG at `/data/avatars/{agent_name}_ref.png`; emotion variants as WebP at `/data/avatars/{agent_name}_emotion_{emotion}.webp`
- **Image Optimization**: All display images (avatar + emotions) are processed by `utils/image_optimize.py`: resized to 512x512 max, converted to WebP quality=85 via Pillow. Reference images are NOT optimized (Gemini needs high-quality input).
- **No WebSocket**: Avatar changes do not broadcast WebSocket events (user refreshes to see update)
- **No Activity Tracking**: Avatar generation is not tracked as an agent activity
- **Cache-busting**: `?v={updated_at}` query param forces browser cache invalidation on re-generation. Emotion cycling uses this same stable key (not `Date.now()`), enabling browser caching of previously-loaded emotions.
- **Reference image no-cache**: Reference endpoint uses `Cache-Control: no-cache` to always serve fresh content
- **Backward compatibility**: Serving endpoints fall back to `.png` if `.webp` doesn't exist, supporting pre-optimization avatars without migration

---

## Error Handling

| Error Case | HTTP Status | Message |
|------------|-------------|---------|
| Avatar file not found | 404 | "No avatar found" |
| Reference image not found | 404 | "No reference image found" |
| No reference for regenerate | 404 | "No reference image found. Generate an avatar first." |
| No identity prompt for regenerate | 404 | "No identity prompt found. Generate an avatar first." |
| Agent not in DB | 404 | "Agent not found" |
| User not owner/admin (generate) | 403 | "Only the agent owner can generate avatars" |
| User not owner/admin (regenerate) | 403 | "Only the agent owner can regenerate avatars" |
| User not owner/admin (delete) | 403 | "Only the agent owner can remove avatars" |
| User cannot access agent | 403 | "Access denied" |
| Empty prompt | 400 | "identity_prompt cannot be empty" |
| Prompt too long | 400 | "identity_prompt must be 500 characters or less" |
| No GEMINI_API_KEY | 501 | "Image generation not available: GEMINI_API_KEY not configured" |
| Generation failed | 422 | Error message from generation service |

---

## Testing

### Prerequisites
- Backend running at `http://localhost:8000`
- `GEMINI_API_KEY` configured in `.env`
- At least one agent created
- Logged in as agent owner or admin

### Test Steps

1. **Generate Avatar (First Time)**
   **Action**: Navigate to agent detail, hover over avatar area (left edge of header), click camera icon, enter "a wise owl with spectacles", click Generate
   **Expected**: Modal shows spinner, then closes. Avatar appears in header with indigo ring border.
   **Verify**: `GET /api/agents/{name}/avatar` returns WebP (~30-50KB). `GET /api/agents/{name}/avatar/reference` returns PNG (full quality). Avatar displays in agent list, dashboard nodes.

2. **Regenerate Variation (Two-Button UI)**
   **Action**: Hover over avatar. Two buttons appear (refresh + pencil). Click the refresh icon (left button).
   **Expected**: Spinner overlay on avatar while generating. New avatar appears (variation of reference). Reference image unchanged.
   **Verify**: `GET /api/agents/{name}/avatar` returns new image. `GET /api/agents/{name}/avatar/reference` returns original reference. DB `avatar_updated_at` changed.

3. **Change Prompt (New Reference)**
   **Action**: Hover over avatar, click pencil icon (right button). Modal opens showing reference (small, left) + arrow + current (large, right). Change prompt to "a friendly robot". Click "New Reference".
   **Expected**: New avatar generated from new prompt. Both display and reference updated.
   **Verify**: Both `/avatar` and `/avatar/reference` return new images.

4. **Modal Reference Preview**
   **Action**: Open avatar modal when reference exists.
   **Expected**: Small reference image (left), arrow icon, current avatar (right) displayed above the prompt input. Generate button says "New Reference".

5. **Remove Avatar**
   **Action**: Open avatar modal, click "Remove Avatar"
   **Expected**: Avatar removed, fallback to gradient initials. Both display and reference files deleted.
   **Verify**: Files deleted. DB columns cleared. `avatar_url` is null in agent data.

6. **Fallback Display**
   **Action**: View agent without avatar
   **Expected**: Circular gradient with 2-letter initials (deterministic color from name)
   **Verify**: Same gradient color every time for same agent name.

7. **Avatar Survives Rename**
   **Action**: Rename agent from "my-agent" to "new-agent"
   **Expected**: Display avatar (`.webp`), reference (`.png`), and all emotion variants renamed. Avatar still displays after rename.

8. **Avatar Cleaned Up on Delete**
   **Action**: Delete agent with avatar
   **Expected**: All avatar files (`.webp` display, `.png` reference, emotion variants in both formats) removed from `/data/avatars/`.

9. **No API Key**
   **Action**: Remove GEMINI_API_KEY, try to generate avatar
   **Expected**: 501 error "Image generation not available"

10. **Non-Owner Cannot Generate**
    **Action**: View a shared agent as non-owner
    **Expected**: Hover overlay does not appear. Avatar modal cannot be triggered.
    **Verify**: `agent.can_share` is false, overlay `v-if` hides it.

11. **Regenerate Without Reference**
    **Action**: Call `POST /api/agents/{name}/avatar/regenerate` when no reference exists
    **Expected**: 404 "No reference image found. Generate an avatar first."

---

## Known Gaps

~~1. **Agent delete does not clean up `_ref.png`**: Fixed in AVATAR-002 — agents.py now deletes both `_ref.png` and all `_emotion_*.png` files.~~
~~2. **Agent rename does not rename `_ref.png`**: Fixed in AVATAR-002 — agents.py now renames `_ref.png` and all `_emotion_*.png` files.~~

No known gaps remaining after AVATAR-002.

---

## Emotion Variants (AVATAR-002)

### Overview

After generating a new avatar, the backend automatically generates 8 emotion variants in the background using `asyncio.create_task()`. The AgentDetail page cycles through available emotions every 30 seconds.

### Emotions

| Emotion | Expression Description |
|---------|----------------------|
| happy | warm, genuine smile with bright, joyful eyes |
| thoughtful | reflective, contemplative expression with pensive gaze |
| surprised | wide, alert eyes with raised eyebrows |
| determined | firm, resolute expression with focused eyes |
| calm | serene, relaxed expression with soft eyes |
| amused | playful half-smile with sparkling eyes |
| curious | inquisitive expression with raised eyebrow |
| confident | self-assured expression with steady gaze |

### Storage

Files per agent (in addition to base + ref):
- `/data/avatars/{agent_name}_emotion_{emotion}.webp` (8 files, optimized ~30-50KB each)
- Legacy `.png` emotion files are served via fallback until regenerated

### Backend

#### Constants (`src/backend/services/image_generation_prompts.py`)
- `AVATAR_EMOTIONS` — list of 8 emotion names
- `AVATAR_EMOTION_PROMPTS` — dict mapping each emotion to a facial expression description

#### Service Method (`src/backend/services/image_generation_service.py`)
- `generate_emotion_variation(emotion_prompt, reference_image, ...)` — calls `_call_gemini_image()` directly with caller-supplied prompt + reference image

#### Router (`src/backend/routers/avatar.py`)

**Background function**: `_generate_emotions_background(agent_name, reference_bytes, identity_prompt)`
- Fire-and-forget via `asyncio.create_task()`
- Iterates 8 emotions sequentially (avoids API rate limits)
- Guards at each iteration: checks reference file still exists and content matches
- Individual failures logged but don't stop the loop

**New endpoints**:
- `GET /{agent_name}/avatar/emotions` — No auth. Returns `{"agent_name", "emotions": ["happy", ...]}`. Checks both `.webp` and `.png`.
- `GET /{agent_name}/avatar/emotion/{emotion}` — No auth. Serves WebP (or PNG fallback) with 24h cache. Validates emotion name.

**Modified endpoints**:
- `POST /{agent_name}/avatar/generate` — Saves optimized WebP + full-quality ref PNG, deletes old emotion files (both formats), kicks off background emotion generation
- `DELETE /{agent_name}/avatar` — Deletes all emotion files (both `.webp` and `.png`)

#### Agent Operations (`src/backend/routers/agents.py`)
- **Delete** — Deletes display (`.webp` + `.png`), reference, and all emotion files (both formats)
- **Rename** — Renames display (`.webp` + `.png`), reference, and all emotion files (both formats)

### Frontend

#### AgentHeader.vue
- New prop: `emotionAvatarUrl` (String, default null)
- When set, overrides `agent.avatar_url` on the `AgentAvatar` component

#### AgentDetail.vue

**State**:
- `availableEmotions` — list of available emotion names from API
- `emotionAvatarUrl` — current emotion URL (null = use base avatar)
- `emotionCycleTimer` — setInterval handle

**Functions**:
- `loadAvailableEmotions()` — GET `/api/agents/{name}/avatar/emotions`
- `cycleEmotion()` — picks random emotion, sets URL with stable `?v={updated_at}` cache key (enables browser caching)
- `startEmotionCycling()` — clears old timer, calls `cycleEmotion()`, sets 30s interval
- `stopEmotionCycling()` — clears interval, resets URL to null

**Lifecycle**:
- `onMounted` — loads emotions + starts cycling
- `onActivated` — reloads emotions + restarts cycling
- `onDeactivated` / `onUnmounted` — stops cycling

**`onAvatarUpdated()`** — stops cycling, clears emotions, polls every 15s for new emotions (up to 12 attempts / 3 min), starts cycling once any appear.

### Scope Limitations
- **No cycling on Agents page or Dashboard** — only AgentDetail
- **No DB schema changes** — emotion state is purely file-based
- **No changes to AvatarGenerateModal** — emotion generation is automatic

---

## Default Avatars (AVATAR-003)

### Overview

Admin button in Settings to generate Gemini-powered avatars for all agents without a custom one. Same pipeline as custom avatars — same prompt refinement, same technical spec block — but with auto-generated prompts based on agent name and type.

### Entry Points
- **UI**: `src/frontend/src/views/Settings.vue` — "Default Avatars" card with Generate button
- **API**: `POST /api/agents/avatars/generate-defaults` — Admin-only endpoint

### Default Identity Prompt Construction

Smart prompt priority chain (highest priority first):

1. **DB-seeded prompt** — If the agent was created from a template with `avatar_prompt`, it was seeded into the DB at creation time. Used as-is.
2. **Running agent's template.yaml** — Fetched via `GET http://agent-{name}:8000/api/template/info`:
   - `avatar_prompt` field → used as-is (explicit, highest quality)
   - `description` + `display_name` → built as `"{display_name}: {description}"`
3. **Name-hash fallback** — `_get_style_for_agent(agent_name)` deterministically picks one of the `_DEFAULT_AVATAR_STYLES` robot/android descriptions from a hash of the agent NAME (`routers/avatar.py`), so each agent gets a distinct look with no other metadata. (#2104: the retired agent `type` plays no part; an earlier type-keyed style table documented here never matched the shipped name-hash implementation.)

Type-based prompt format: `"{type_description} named {agent_name}"`

### Template Avatar Prompt Seeding

Templates can include an `avatar_prompt` field in `template.yaml`:

```yaml
name: scout
display_name: Scout - Market Research Analyst
avatar_prompt: A sharp-eyed explorer with binoculars and a weathered field journal...
```

On agent creation from a local template with `avatar_prompt` and no bundled image, the prompt is stored in the DB via `db.set_default_avatar()`. This means even if the agent is stopped when generate-defaults runs, the meaningful prompt is already available.

**Bundled image (#2693).** A `local:` template may also ship `avatar.webp` (or `avatar.png`, ≤2 MB) beside `template.yaml`. When it declares an `avatar_prompt`, `crud._install_bundled_avatar` re-encodes that file through `optimize_avatar` into `/data/avatars/{name}.webp` before the row is written — so the agent has a face with no `GEMINI_API_KEY` and no outbound call. It returns whether it wrote a file; when it did, the row is stamped with `db.set_avatar_identity` (`is_default_avatar = 0`), because a shipped image is the author's choice, not a placeholder (#4750). Generate Default Avatars then leaves it alone, and the Workspace card shows it (#4609). A missing, oversized or undecodable image installs nothing and degrades to the prompt-only seed (`set_default_avatar`, `= 1`). Both installers re-encode before opening the destination, so a failed re-encode leaves no 0-byte file. The first-run fleet (`scout`, `sage`, `scribe`) ships one each; `test_2693_first_run_fleet_ships_bundled_avatars` fails if a manifest agent loses either half.

**GitHub templates (ent#1173, #4570).** A `github:` template may ship the same `avatar.webp`/`avatar.png` at its repo root. It is fetched at the create's ref (a pinned `@tag` gets the tag's file) during template resolution and installed by `crud._install_bundled_avatar_bytes` after the agent is registered. Unlike the `local:` path, the file does not need an `avatar_prompt`. After a successful install, `crud._stamp_bundled_avatar` records it as a *kept* avatar (`set_avatar_identity`, `is_default_avatar = 0`, #4750), seeded with the template's own `avatar_prompt` (read from the same `template.yaml` the create already parses) or a generic prompt. Without that stamp `avatar_url` stays null and every surface shows initials, because `get_avatar_identity` ignores a row with no prompt. A failed install is never stamped, so the UI falls back to initials instead of a broken image. Pinned by `test_4570_*` and `test_4750_*` in `test_1484_create_agent_characterization.py`; the effect on both flag readers (Generate Default Avatars' selection and the Workspace card) is pinned against a real database by `test_4750_shipped_avatar_is_kept_and_shown_in_the_workspace` in `test_ent79_portal_exposure.py`.

**Replacing a shipped image.** The owner uses Upload (`PUT /api/agents/{name}/avatar`, AVATAR-004, which stores the re-encoded file as a kept avatar; see Owner Upload below), Generate for that agent (`POST /api/agents/{name}/avatar/generate`, which writes a new image and `_ref.png`) or Delete (`DELETE /api/agents/{name}/avatar`, after which the next Generate Default Avatars includes the agent). Regenerate answers 404 for a shipped image, because bundled installs write no `_ref.png`; this predates #4750.

**Agents created before #4750 are not migrated.** Their shipped image is still stored as `is_default_avatar = 1`, so Generate Default Avatars still replaces it and the Workspace still shows initials. The database cannot tell those rows apart from a generated default whose prompt came from the template, and once defaults have been generated the shipped file is already gone. So no flag is flipped after the fact. Release note: *Template-shipped avatars are now kept: Generate Default Avatars no longer replaces them, and the Workspace shows them. This applies to agents created on this version or later. On existing installs, Generate Default Avatars still replaces the first-run fleet's (`scout`, `sage`, `scribe`) and other template images.*

### DB Tracking

**New column**: `is_default_avatar INTEGER DEFAULT 0` in `agent_ownership`
- `1` = auto-generated default avatar, or a template's prompt-only seed
- `0` = custom avatar, hub avatar, template-shipped image (#4750), or no avatar

**Migration #26**: `_migrate_agent_ownership_default_avatar`

**New DB operations** (`src/backend/db/agents.py`):
- `get_agents_without_custom_avatar()` — returns agents where `avatar_updated_at IS NULL OR is_default_avatar = 1`
- `set_default_avatar(agent_name, prompt, updated_at)` — sets avatar fields + `is_default_avatar = 1`

**Modified operations**:
- `set_avatar_identity()` — now also sets `is_default_avatar = 0` (custom overrides default)
- `clear_avatar_identity()` — now also sets `is_default_avatar = 0`

### Data Flow

```
Settings.vue button click
  -> POST /api/agents/avatars/generate-defaults
    -> require admin role
    -> db.get_agents_without_custom_avatar()
       (WHERE avatar_updated_at IS NULL OR is_default_avatar = 1)
    -> list_all_agents_fast() for agent types from Docker labels
    -> For each agent (sorted, sequential):
       1. Smart prompt priority chain:
          a. Check DB for seeded prompt (from template creation)
          b. Fetch from running agent's template.yaml (avatar_prompt or description)
          c. Fallback: "{type_description} named {agent_name}"
       2. image_generation_service.generate_image(prompt, use_case="avatar")
          -> Gemini Flash refines prompt (same AVATAR_BEST_PRACTICES)
          -> Gemini Image model generates portrait
       3. Save optimized WebP to /data/avatars/{name}.webp via optimize_avatar() (no _ref.png, no emotions)
       4. db.set_default_avatar(name, prompt, now)
    -> Return summary {generated, failed, skipped, agents, errors, message}
```

### Scope Limitations
- **No emotion variants** — defaults get base avatar only
- **No reference images** — no `_ref.png` saved for defaults
- **No regeneration support** — defaults can only be overwritten by custom avatars or re-running defaults
- **Sequential generation** — one at a time to respect Gemini rate limits
- **Admin-only** — only admins can trigger default generation

### When Custom Avatar Overrides Default

```
POST /api/agents/{name}/avatar/generate
  -> db.set_avatar_identity() sets is_default_avatar = 0
  -> Agent now has a custom avatar
  -> Re-running generate-defaults skips this agent
```

---

## Owner Upload (AVATAR-004)

### Overview
An owner sets the agent's face from an image file — a product logo, a photo — instead of a Gemini prompt. It is the only way to show a real logo, and the only way to give an agent a face at all on an install with no image-generation key.

### Entry Points
- **UI**: **Upload image** in `AvatarGenerateModal.vue`, which both the header overlay and Settings › General › Identity › Avatar (`agent-settings/GeneralPane.vue`, **Change…**) open. A hidden `<input type="file" accept="image/png,image/jpeg,image/webp">`; type and 2 MB are pre-checked client-side so a wrong file is named before it is sent. On success the modal emits `updated` + `close` — the same refresh Generate triggers (`AgentDetail.onAvatarUpdated`).
- **API**: `PUT /api/agents/{agent_name}/avatar`, multipart form, one part named `file`:

```bash
curl -X PUT http://localhost:8000/api/agents/my-agent/avatar \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@logo.png"
```

### Backend (`routers/avatar.py::upload_avatar`)
```
PUT /api/agents/{name}/avatar   (OwnedAgentByName + require_person)
  -> every store path built first through _avatar_path (barrier → uniform 404)
  -> file.read(AVATAR_UPLOAD_MAX_BYTES + 1)            never more than the cap + 1
  -> utils.image_optimize.validate_uploaded_avatar(data)
       > 2 MB                       → 413
       header unreadable / not PNG, JPEG, WebP → 400
       width × height > 4096×4096  → 413  (header only — no pixel decode)
  -> optimize_avatar(data)                              decode failure → 400
  -> write {name}.webp; remove {name}.png, {name}_ref.png, every emotion variant
  -> db.set_avatar_identity(name, kept_or_seeded_prompt, now)   is_default_avatar = 0
  -> {agent_name, identity_prompt, updated_at}
```

- **Never served verbatim.** The avatar route is unauthenticated, so the upload is decoded and re-encoded to a ≤512px WebP, the rule the bundled-template path follows (#2693). Same caps as that path (2 MB, 4096×4096).
- **A refusal changes nothing.** Every check and the re-encode run before the store is touched, so a refused upload leaves the previous avatar, its reference and its emotions in place.
- **Kept, not default.** `set_avatar_identity` clears `is_default_avatar`, so Generate Default Avatars skips the agent.
- **Prompt.** The existing identity prompt is kept (it pre-fills the modal for a later Generate); with none, `an AI agent named {name}` is seeded, because `get_avatar_identity` drops a row with an empty prompt and `avatar_url` would stay null (#4570).
- **Reference and emotions go.** They described the replaced face; leaving `_ref.png` would let **Regenerate** bring the old face back. A later Generate starts a new reference and emotion set as usual.
- **Who.** Owner or admin (`OwnedAgentByName`, uniform 404), and a person only (`require_person`): an agent-, system- or connector-scoped key cannot publish an image on the agent's public route. A person's own API key works, so scripted uploads are possible.
- **MCP.** None — `# mcp: none` on the router; the surface is UI and owner REST only.

### Tests
- `tests/unit/test_avatar_upload.py` — re-encode for PNG/JPEG/WebP, kept stamp, prompt kept/seeded, stale files removed, 413 oversized, 413 gigapixel header before any decode, 400 non-image / GIF / failed decode with the previous avatar intact, barrier 404 with nothing written, route census class `person` and the owner dependency; over HTTP (real router, real `require_person`): a person's multipart upload is stored, agent/system/connector keys get 403 with nothing written, a request without the `file` part is 422.
- `src/frontend/tests/unit/avatarUpload.mount.spec.js` — mounted modal: the picker, one multipart PUT per accepted type then `updated` + `close`, oversized and wrong-type files named and never sent, a server refusal shown with the modal open.

---

## Related Flows
- [image-generation.md](image-generation.md) - Shared Gemini image generation pipeline (IMG-001)
- [agent-lifecycle.md](agent-lifecycle.md) - Avatar cleanup on delete
- [agent-rename.md](agent-rename.md) - Avatar file rename on agent rename
- [agent-network.md](agent-network.md) - Avatar display in dashboard graph nodes
- [agents-page-ui-improvements.md](agents-page-ui-improvements.md) - Avatar in agent list rows
