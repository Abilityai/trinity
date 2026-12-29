"""
Configuration constants for the Trinity backend.
"""
import logging
import os
from typing import Optional
from urllib.parse import urlparse

# Email Authentication Mode (Phase 12.4)
# Set EMAIL_AUTH_ENABLED=true to enable email-based login with verification codes
# This is the default authentication method. Users enter email → receive code → login
# Can also be set via system_settings table (key: "email_auth_enabled", value: "true"/"false")
EMAIL_AUTH_ENABLED = os.getenv("EMAIL_AUTH_ENABLED", "true").lower() == "true"

# Public self-signup gate (trinity-enterprise#10). When OFF (the secure
# default), the unauthenticated POST /api/access/request endpoint returns 403 —
# it does NOT auto-whitelist arbitrary emails. Operators who want frictionless
# CLI onboarding (`trinity:connect`) opt in explicitly via this env var or the
# system_settings key "public_access_requests_enabled". Does not affect login
# code requests for already-whitelisted emails (separate endpoint).
PUBLIC_ACCESS_REQUESTS_ENABLED = os.getenv("PUBLIC_ACCESS_REQUESTS_ENABLED", "false").lower() == "true"

# PDF attachments are opt-in across web chat and external channels. Enabling
# delivers original bytes only; parsing, extraction and OCR remain agent-owned.
ALLOW_PDF_UPLOADS = os.getenv("ALLOW_PDF_UPLOADS", "false").lower() == "true"

# Operator intake (trinity-enterprise#38). At first-run setup the operator may
# opt in to "occasionally receive important security & product updates"; when
# they do, their email + company are submitted once to an Ability.ai-operated
# hosted intake endpoint (a sibling endpoint on the same Cloudflare-fronted
# intake app as the #1116 in-app bug reporter). This is identifiable, explicit
# opt-in contact capture — NOT anonymous telemetry — so it only fires on an
# affirmative consent checkbox. Fire-and-forget and once-per-install: a blocked
# or failed POST never delays or breaks setup.
#
# OPERATOR_INTAKE_ENABLED=false (or the cross-tool DO_NOT_TRACK=1 convention)
# fully disables the outbound submission for air-gapped / privacy-strict
# deployments — the consent box still appears but nothing ever leaves the box.
OPERATOR_INTAKE_ENABLED = (
    os.getenv("OPERATOR_INTAKE_ENABLED", "true").lower() == "true"
    and os.getenv("DO_NOT_TRACK", "0").strip().lower() in ("0", "", "false")
)
# Stable Cloudflare-fronted vanity domain (same app as #1116's /v1/report-bug);
# /v1/ versions the contract so the backing Worker can be replaced forever.
OPERATOR_INTAKE_URL = os.getenv(
    "OPERATOR_INTAKE_URL", "https://intake.abilityai.dev/v1/operator-intake"
)

# --- Tier-2 telemetry sharing (ent#12) -----------------------------------
# The opt-IN fleet-sharing channel (Tier-2) on top of the Tier-1 local capture
# (ent#184). Egress NEVER fires unless the operator explicitly opted in (the
# `telemetry_sharing_enabled` system-setting, default-off) AND this hard
# off-switch is on. `TELEMETRY_SHARING_ENABLED=false` (or the cross-tool
# `DO_NOT_TRACK=1`) is an operator/air-gapped kill switch that disables egress
# regardless of any stored consent — the toggle still appears, nothing leaves.
TELEMETRY_SHARING_ENABLED = (
    os.getenv("TELEMETRY_SHARING_ENABLED", "true").lower() == "true"
    and os.getenv("DO_NOT_TRACK", "0").strip().lower() in ("0", "", "false")
)
# Same Cloudflare-fronted hosted-intake app as operator intake; a sibling
# versioned path. The hosted aggregation/benchmark service is a separate issue.
TELEMETRY_SHARING_URL = os.getenv(
    "TELEMETRY_SHARING_URL", "https://intake.abilityai.dev/v1/telemetry-share"
)
# Periodic share cadence (hours) + default backfill window offered at consent.
TELEMETRY_SHARING_INTERVAL_HOURS = int(os.getenv("TELEMETRY_SHARING_INTERVAL_HOURS", "24"))
TELEMETRY_SHARING_BACKFILL_DEFAULT_DAYS = int(
    os.getenv("TELEMETRY_SHARING_BACKFILL_DEFAULT_DAYS", "30")
)

# --- Vendor-hosted help channels (#4499) ---------------------------------
# The two remaining requests an instance makes to a vendor-operated host: the
# help widget's bug / feature / feedback report (#1116) and the docs Q&A service
# behind the widget's Ask tab and the `ask_trinity` MCP tool (ent#328). Both
# are read here at RUN time, so the published images honour them without a
# rebuild; the SPA reads them from `GET /api/version` (`help`), and the MCP
# server reads the same two variables from its own environment.
# `DO_NOT_TRACK=1` turns both off, with the two channels above: it is the one
# setting after which no request leaves for a vendor-operated host.
_DO_NOT_TRACK = os.getenv("DO_NOT_TRACK", "0").strip().lower() not in ("0", "", "false")
BUG_REPORTING_ENABLED = (
    os.getenv("BUG_REPORTING_ENABLED", "true").strip().lower() != "false" and not _DO_NOT_TRACK
)
ASK_TRINITY_ENABLED = (
    os.getenv("ASK_TRINITY_ENABLED", "true").strip().lower() != "false" and not _DO_NOT_TRACK
)

# JWT Settings
# SECURITY: SECRET_KEY must be set via environment variable in production
# Generate with: openssl rand -hex 32
_secret_key = os.getenv("SECRET_KEY", "")
if not _secret_key:
    import secrets
    _secret_key = secrets.token_hex(32)
    print("WARNING: SECRET_KEY not set - generated random key for this session")
    print("         For production, set SECRET_KEY environment variable")
elif _secret_key == "your-secret-key-change-in-production":
    print("CRITICAL: Default SECRET_KEY detected - change immediately for production!")
    print("         Generate with: openssl rand -hex 32")
SECRET_KEY = _secret_key
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 10080  # 7 days (was 30 minutes)

# --- Workspace / portal session policy (ent#375) ---------------------------
#
# The Workspace session SLIDES: it renews while in use, dies on inactivity, and
# is still bounded by an absolute cap no amount of use can extend. Replaces the
# flat 12-hour absolute lifetime, which made anyone using the surface on two
# consecutive days redo the email OTP.
#
# Defaults are the shipped policy for every install; the entitled Settings panel
# writes overrides into `system_settings`, read (and clamped) by
# `settings_service.get_portal_session_policy`.
#
# NOT env-configurable, deliberately: an env leg would give one policy two
# sources, and the stale one wins silently (#1638).
PORTAL_SESSION_IDLE_DAYS_DEFAULT = 7      # no requests for this long -> sign in again
PORTAL_SESSION_ABSOLUTE_DAYS_DEFAULT = 30  # hard ceiling from first sign-in

# abilityai/trinity-enterprise#1625: a Telegram or WhatsApp chat link rates a
# sender as the account its address names only while the link's `/login <code>`
# is younger than this (strictly). The link itself never expires, so this is
# the one bound on how long a code redeemed once keeps naming an account; it
# matches the Workspace session's absolute ceiling above. Not env-configurable,
# for the same reason.
CHAT_LINK_MATCH_MAX_AGE_DAYS = 30

# #2157: the `schedule_executions.source_channel` stamp identifying a Workspace
# turn. `triggered_by="public"` is shared with public links and x402 chat, so it
# cannot answer "did this turn arrive from the Workspace?" — and that answer
# decides what `send_voice_reply` tells an agent that tries to speak there. It
# lives here so the writer (client_portal) and the reader (routers/agents) share
# one spelling without importing each other.
#
# ent#457 CHANGED WHAT THIS VALUE MEANS, and this comment used to say the
# opposite — that it is "NOT a messaging channel: portal rows carry no
# `source_channel_chat_id`, so every channel consumer already ignores it". Both
# halves are now false. Portal rows DO carry `source_channel_chat_id` (the
# session id, stamped at both turn-creation sites), and
# `channel_completion_report._CHANNEL_RESOLVERS` carries a `"portal"` entry, so
# a delegated terminal is delivered into the Workspace thread as a persisted
# assistant message. `voice_reply_service` still declines it, but for its own
# reason — the Workspace narrates client-side (#2157) — not because the stamp
# is inert.
#
# So the honest statement is: this is a real destination for the
# completion-report leg and NOT one for outbound voice. A consumer that wants
# "is this a messaging channel?" must ask its own resolver map rather than
# assume from the name; there is no longer one answer that covers both.
PORTAL_SOURCE_CHANNEL = "portal"

# #2792 — a Workspace ROOM turn's surface, and the destination stamp
# (`source_channel_chat_id` = the room id) that lets the room tell its own live
# work apart from everything else its participants are doing. Deliberately NOT
# the portal value above: every reader of `"portal"` branches on "this is a 1:1
# Workspace thread" — `_resolve_portal` looks the chat id up as a portal
# SESSION, and the voice-reply route promises a speaker control a room does not
# have. This value is in NEITHER map, so a room turn and its delegated children
# have no report-back leg and no voice destination by construction. The one
# reader that does accept it is the Workspace work projection
# (`client_portal/work/service.py`), where a room id is a chat the client can
# open. A resolver for rooms, if one is ever wanted, is a deliberate entry in
# `channel_completion_report._CHANNEL_RESOLVERS`, not a side effect of a stamp.
ROOM_SOURCE_CHANNEL = "room"

# Bounds enforced on READ, so a bad row cannot widen the window (#506).
PORTAL_SESSION_MIN_IDLE_MINUTES = 15
PORTAL_SESSION_MAX_ABSOLUTE_DAYS = 90

# Re-mint only once a session is this far into its idle window. Rotation revokes
# the previous `jti`, so rotating on EVERY request would make a browser with two
# in-flight requests race: the second arrives bearing a token the first just
# revoked. A staleness threshold keeps rotations rare and the race window small;
# `PORTAL_SESSION_ROTATION_GRACE_SECONDS` then keeps the superseded token alive
# just long enough for requests already in flight.
PORTAL_SESSION_ROTATE_AFTER_FRACTION = 0.5
PORTAL_SESSION_ROTATION_GRACE_SECONDS = 60

# Redis URL — must include credentials (Issue #589).
# docker-compose builds the URL with the `backend` ACL user + REDIS_BACKEND_PASSWORD;
# we only validate it here. Splicing fallback removed: a single source of truth
# avoids silent drift between compose env and Python config.
REDIS_URL = os.getenv("REDIS_URL", "")
_redis_parsed = urlparse(REDIS_URL) if REDIS_URL else None
if not REDIS_URL or not _redis_parsed or not _redis_parsed.username or not _redis_parsed.password:
    raise RuntimeError(
        "REDIS_URL must include credentials (redis://user:password@host:port). "
        "Generate passwords with: openssl rand -hex 24. "
        "See docs/migrations/REDIS_AUTH.md for details."
    )
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
FRONTEND_URL = os.getenv("FRONTEND_URL", "")  # Set in .env or docker-compose for OAuth redirects

# External URL for public chat links (Tailscale Funnel, Cloudflare Tunnel, etc.)
# When set, enables "Copy External Link" button in PublicLinksPanel
PUBLIC_CHAT_URL = os.getenv("PUBLIC_CHAT_URL", "")

# Email Service Configuration (for public link verification)
EMAIL_PROVIDER = os.getenv("EMAIL_PROVIDER", "resend")  # "console", "smtp", "sendgrid", "resend"
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "noreply@trinity.example.com")
SENDGRID_API_KEY = os.getenv("SENDGRID_API_KEY", "")
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")

# Slack Integration Configuration (SLACK-001)
# Required only if Slack integration is enabled on any public link
SLACK_SIGNING_SECRET = os.getenv("SLACK_SIGNING_SECRET", "")
SLACK_CLIENT_ID = os.getenv("SLACK_CLIENT_ID", "")
SLACK_CLIENT_SECRET = os.getenv("SLACK_CLIENT_SECRET", "")
SLACK_AUTO_VERIFY_EMAIL = os.getenv("SLACK_AUTO_VERIFY_EMAIL", "true").lower() == "true"

# GitHub PAT for template cloning (auto-uploaded to Redis on startup)
GITHUB_PAT = os.getenv("GITHUB_PAT", "")
GITHUB_PAT_CREDENTIAL_ID = "github-pat-templates"  # Fixed ID for consistent reference

# OAuth Provider Configs
OAUTH_CONFIGS = {
    "google": {
        "client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
        "client_secret": os.getenv("GOOGLE_CLIENT_SECRET", ""),
    },
    "slack": {
        "client_id": os.getenv("SLACK_CLIENT_ID", ""),
        "client_secret": os.getenv("SLACK_CLIENT_SECRET", ""),
    },
    "github": {
        "client_id": os.getenv("GITHUB_CLIENT_ID", ""),
        "client_secret": os.getenv("GITHUB_CLIENT_SECRET", ""),
    },
    "notion": {
        "client_id": os.getenv("NOTION_CLIENT_ID", ""),
        "client_secret": os.getenv("NOTION_CLIENT_SECRET", ""),
    }
}

# CORS Origins
# Add your production domains to EXTRA_CORS_ORIGINS environment variable (comma-separated)
_extra_origins = os.getenv("EXTRA_CORS_ORIGINS", "").split(",")
_extra_origins = [o.strip() for o in _extra_origins if o.strip()]

# Automatically add PUBLIC_CHAT_URL to CORS if set
if PUBLIC_CHAT_URL:
    _extra_origins.append(PUBLIC_CHAT_URL)

CORS_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:8080",
] + _extra_origins

# Google Gemini API Key (for platform image generation - IMG-001, voice chat - VOICE-001)
# Falls back to GOOGLE_API_KEY (used for Gemini-powered agents) if GEMINI_API_KEY not set
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "") or os.getenv("GOOGLE_API_KEY", "")

# Dispatch Circuit Breaker — global master switch (RELIABILITY-007, #526).
# Producer-side per-agent breaker that fast-fails NEW executions (HTTP 503)
# when an agent is auth-dead, instead of poisoning the persistent backlog.
# Default OFF: this is the global gate; per-agent opt-in lives in
# agent_ownership.circuit_breaker_enabled (also default OFF). Both must be on
# for the breaker to engage — a true opt-in canary (D7/D11).
DISPATCH_BREAKER_ENABLED = os.getenv("DISPATCH_BREAKER_ENABLED", "false").lower() == "true"

# MCP inline email auth (#848). Same env key the mcp-server reads, so a
# single-.env deploy cannot drift between the two halves. Default OFF: with it
# off the whole /api/internal/mcp-auth surface 404s, so the backend does not
# depend on the MCP server's own gate for its default-OFF posture. Gating BOTH
# halves matters because this surface bypasses the email whitelist and creates
# accounts — it must not be live on an install that never opted in.
MCP_INLINE_AUTH_ENABLED = os.getenv("MCP_INLINE_AUTH_ENABLED", "false").lower() == "true"

# Fire-and-Forget Dispatch — global master switch (#1083).
# When ON, eligible autonomous turns are dispatched to the agent with a 202
# accept and finalized via the result-callback endpoint, so a wedged turn
# holds zero backend coroutine/slot beyond its lease. Default OFF; flipping
# early is safe because a non-202 agent response (old image / non-Claude
# runtime) falls back to today's synchronous handling.
DISPATCH_ASYNC = os.getenv("DISPATCH_ASYNC", "false").lower() == "true"

# Triggers eligible for async dispatch (#1083 v1). ONLY {schedule, webhook}:
# these reach execute_task through the scheduler's async-poll path with no
# synchronous result consumer. `loop`/`fan_out` consume result.response and
# MUST stay sync; `event` POSTs the agent directly (bypassing execute_task).
ASYNC_DISPATCH_ELIGIBLE_TRIGGERS = frozenset({"schedule", "webhook"})

# Pull-pilot routing for agent→agent MCP chat (#946, Phase 2 PoC for Epic
# #1045 / umbrella #1081). When ON, an agent→agent (scope='agent', non-self)
# `chat_with_agent` sequential call is routed by the MCP server through the
# durable async `/task` path instead of the synchronous held `/chat` call;
# the caller receives an immediate `{accepted|queued, execution_id}` receipt
# and polls `get_execution_result`. scope='user', self-tasks, and flag-OFF keep
# today's synchronous `/chat` unchanged. Default OFF — a flag flip / MCP routing
# revert is the whole rollback. The actual routing gate lives MCP-side
# (`MCP_AGENT_CHAT_PULL_ENABLED` read in the MCP server at startup, mirroring
# `MCP_REQUIRE_API_KEY`); this backend declaration is the canonical registry
# entry and is surfaced via GET /api/settings/feature-flags
# (`mcp_agent_chat_pull_enabled`) for operator observability during the soak.
# Both services read the SAME env key, so a normal single-`.env` deployment
# can't drift.
MCP_AGENT_CHAT_PULL_ENABLED = os.getenv("MCP_AGENT_CHAT_PULL_ENABLED", "false").lower() == "true"

# Pull-pilot CONSUMER opt-in for the agent-side worker pool (#946 Phase 2, Epic
# #1045 / umbrella #1081). ORTHOGONAL to MCP_AGENT_CHAT_PULL_ENABLED above: that
# flag is the global PRODUCER switch (how agent→agent chat is enqueued, decided
# in the MCP server); this is a per-agent CONSUMER allowlist (which agents PULL
# their queued work via GET /api/internal/next-task instead of being pushed to).
# Comma-separated agent names; empty ⇒ no agent pulls (default). An allowlisted
# agent gets TRINITY_PULL_MODE / TRINITY_MAX_PARALLEL_TASKS injected at
# create/recreate (services/agent_service/pull_mode.py) — NOT the master internal
# secret: the worker authenticates with the agent's own scoped TRINITY_MCP_API_KEY
# (#307/#1159). Every other
# agent's push path is unchanged. Default OFF — clearing the list is the rollback.
PULL_MODE_PILOT_AGENTS = os.getenv("PULL_MODE_PILOT_AGENTS", "")

# Lease-reaper poison-task cap (#1081 Phase 3 — #429 / #1402). MAX_REDELIVERY is
# how many times a pull-claimed task whose worker died/hung (a `running` row with
# a past `lease_expires_at`) is re-delivered — the reaper re-queues the SAME
# execution_id and bumps `schedule_executions.redelivery_count` — before it is
# poison-parked to the operator queue (FAILED + a human-facing park item). The
# fleet-wide default; a per-agent override is a deferred follow-up (see
# services/lease_reaper_service.py). Inert until a PULL_MODE_PILOT_AGENTS agent is
# opted in (no non-pull row ever carries a lease).
MAX_REDELIVERY = int(os.getenv("MAX_REDELIVERY", "3"))

# Correlated-Failure / Thundering-Herd Controls (#1085) — re-delivery governor.
# These guard the live #1083 fire-and-forget callback path (and, unchanged, the
# future pull-mode re-delivery path) against a fleet-wide retry storm: a backend
# restart re-sends ~N persisted terminal envelopes plus in-flight callback
# retries, all hammering POST /api/agents/{name}/executions/{id}/result.
#
# REDELIVERY_GOVERNOR_ENABLED is the single master switch for the BACKEND
# controls (re-delivery rate caps + shared-cause pause reads). Default OFF — the
# governor is inert until flipped, and a flip back is the whole rollback.
# Agent-side jitter (Part A) is behaviorally safe and ships UNFLAGGED.
# Everything here is fail-open: a Redis blip degrades to allow/no-op, never to
# blocking or dropping a terminal.
REDELIVERY_GOVERNOR_ENABLED = os.getenv("REDELIVERY_GOVERNOR_ENABLED", "false").lower() == "true"

# Fleet-wide re-delivery cap (~10/s default) — bounds total callback admissions
# across all agents over a rolling window.
REDELIVERY_FLEET_LIMIT = int(os.getenv("REDELIVERY_FLEET_LIMIT", "600"))
REDELIVERY_FLEET_WINDOW_SECONDS = int(os.getenv("REDELIVERY_FLEET_WINDOW_SECONDS", "60"))

# Per-agent re-delivery cap — bounds one agent's callback admissions so a single
# crash-looping agent can't exhaust the fleet budget.
REDELIVERY_AGENT_LIMIT = int(os.getenv("REDELIVERY_AGENT_LIMIT", "20"))
REDELIVERY_AGENT_WINDOW_SECONDS = int(os.getenv("REDELIVERY_AGENT_WINDOW_SECONDS", "60"))

# Shared-cause detector: when this many DISTINCT agents post an AUTH/BILLING
# terminal within the rolling window, a fleet-wide cause is inferred (Claude API
# outage, expired platform key, a bad skill pushed fleet-wide) and re-delivery is
# paused for the whole fleet.
CORRELATED_FAILURE_THRESHOLD = int(os.getenv("CORRELATED_FAILURE_THRESHOLD", "20"))
CORRELATED_FAILURE_WINDOW_SECONDS = int(os.getenv("CORRELATED_FAILURE_WINDOW_SECONDS", "120"))

# Pause flag TTL — the pause auto-expires (no explicit unpause, so there is no
# stuck-pause failure mode). Kept well under the lease window (timeout +
# SLOT_TTL_BUFFER, buffer=300) so a held row is never failed during the pause.
CORRELATED_PAUSE_TTL_SECONDS = int(os.getenv("CORRELATED_PAUSE_TTL_SECONDS", "300"))

# Retry-After hint (seconds) returned on a 503 while paused/throttled — jittered
# at the callsite so throttled callbacks don't realign on the same backoff edge.
REDELIVERY_PAUSE_RETRY_AFTER_SECONDS = int(os.getenv("REDELIVERY_PAUSE_RETRY_AFTER_SECONDS", "30"))

# Voice Chat Configuration (VOICE-001)
VOICE_ENABLED = os.getenv("VOICE_ENABLED", "true").lower() == "true"
# Coalesce empty → default (#1076): os.getenv(name, default) returns the
# default only when the var is UNSET, not when it is set-but-empty. A blank
# VOICE_MODEL (a stray `.env` line, a manual export, or an older compose that
# injected `${VOICE_MODEL:-}`) would otherwise shadow the default and send
# model="" to Gemini Live ("model is required" → every voice path DOA). `or`
# defends against an empty value from any source. This line is the authoritative
# source of the default model id — keep compose/.env.example in agreement.
# (mirrors the GEMINI_API_KEY `or` coalesce above.)
VOICE_MODEL = os.getenv("VOICE_MODEL") or "models/gemini-3.8-live"
VOICE_MAX_DURATION = int(os.getenv("VOICE_MAX_DURATION", "300"))  # seconds
# Workspace voice mode (ent#534): the cap for a call started from the Workspace
# conversation — 30 min, ruled 2026-09-07 — kept apart from the Agent Detail
# overlay's VOICE_MAX_DURATION because the two are different surfaces with
# different expectations, not different providers. The Gemini session itself is
# made to survive this long by context-window compression + resumption in
# services/gemini_voice.py; the knob is surface-scoped so a second realtime
# provider (ent#354) inherits it unchanged.
WORKSPACE_VOICE_MAX_DURATION = int(os.getenv("WORKSPACE_VOICE_MAX_DURATION", "1800"))  # seconds

# Per-agent voice selection (#28). Canonical set of Gemini Live prebuilt voices
# offered by Trinity; the single source of truth shared by the persisted-voice
# write validation and the read-path fallback (and mirrored by the frontend
# picker). DEFAULT_VOICE_NAME is the historical hardcoded default and the
# fallback for an unset or no-longer-valid persisted value.
DEFAULT_VOICE_NAME = "Kore"
GEMINI_VOICE_NAMES = ("Kore", "Zephyr", "Puck", "Aoede", "Charon", "Fenrir", "Gacrux")

# Outbound voice messages across channels (epic #24). Shared TTS layer used by
# the channel adapters (Telegram #25 first) to speak agent replies. ElevenLabs is
# the provider; the key gates the whole feature (empty ⇒ voice-out unavailable,
# adapters fall back to text). TTS_MAX_CHARS is the shared cost guardrail — a
# reply longer than this is delivered as text instead of paying to synthesize it.
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
ELEVENLABS_MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID") or "eleven_multilingual_v2"
TTS_MAX_CHARS = int(os.getenv("TTS_MAX_CHARS", "1500"))

# Gemini text/audio models (#1130). Hardcoded `gemini-2.0-flash` was retired by
# Google (404 NOT_FOUND) with no config escape hatch — these env overrides make
# the next model retirement a config change instead of a code change. Same `or`
# coalesce as VOICE_MODEL above (#1076): empty string must not shadow the default.
# Two separate vars because the modalities can diverge: TEXT is text-only
# (image-gen prompt refinement), TRANSCRIPTION needs inline-audio support
# (Telegram voice messages). Both default to the same model today.
GEMINI_TEXT_MODEL = os.getenv("GEMINI_TEXT_MODEL") or "gemini-3.5-flash"
GEMINI_TRANSCRIPTION_MODEL = os.getenv("GEMINI_TRANSCRIPTION_MODEL") or "gemini-3.5-flash"
# Image generation model (the previous hard-coded gemini-3.1-flash-image-preview was shut down).
GEMINI_IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL") or "gemini-nano-banana-2.1"
# Workspace Direct calls (trinity-enterprise#1046). The speech model transcribes only:
# on a silent clip it returns nothing, where a general model has been seen to invent
# text. TTS tries the models in order.
GEMINI_STT_MODEL = os.getenv("GEMINI_STT_MODEL") or "gemini-3.5-transcribe"
GEMINI_TTS_MODELS = tuple(
    m.strip() for m in (os.getenv("GEMINI_TTS_MODELS") or "gemini-3.8-flash-lite-tts,gemini-3.8-flash-tts").split(",")
    if m.strip()
)

# VoIP Telephony Configuration (VOIP-001, #1056 — Phase 1, outbound)
# Default OFF. The feature also requires a per-agent voip_bindings row to
# function. `voip_available` in GET /api/settings/feature-flags is
# `VOIP_ENABLED and bool(GEMINI_API_KEY)`.
VOIP_ENABLED = os.getenv("VOIP_ENABLED", "false").lower() == "true"
# Outbound A2A calls (#736) — a Trinity agent tasking an EXTERNAL A2A agent.
# RUNTIME-RESOLVED like the Brain Orb flags, deliberately: no import-time
# constant here, so a stale module value can never shadow an admin toggle, and —
# more importantly — a compose file that forgets to forward the variable cannot
# make the feature unreachable. Resolution lives in
# `services/a2a_outbound_service.is_outbound_enabled()`: system_settings row →
# A2A_OUTBOUND_ENABLED env opt-in → default OFF. Default OFF because this is the
# platform's first backend-executed, credentialed, agent-triggerable outbound
# fetcher, and every comparable surface (DISPATCH_ASYNC, CANARY_ENABLED,
# VOIP_ENABLED, MCP_INLINE_AUTH_ENABLED, BRAIN_ORB_*) ships default-OFF.
# Both routes 404 when off; `a2a_outbound_available` reports it in
# GET /api/settings/feature-flags.
# Brain Orb flags (trinity-enterprise#58/#60/#61) are RUNTIME-RESOLVED as of #85
# — no import-time constants here, so a stale module value can never shadow an
# admin toggle. Resolution lives in services/settings_service.py
# (is_brain_orb_enabled / is_brain_orb_voice_enabled / is_brain_orb_write_enabled):
# system_settings override → BRAIN_ORB_ENABLED / BRAIN_ORB_VOICE_ENABLED /
# BRAIN_ORB_WRITE_ENABLED env opt-in → default OFF. Admin surface:
# GET/PUT /api/settings/brain-orb.
# VoIP-specific max call duration (seconds) — deliberately distinct from the
# inherited 300s VOICE_MAX_DURATION so phone calls aren't silently cut at 5min.
VOIP_MAX_CALL_DURATION = int(os.getenv("VOIP_MAX_CALL_DURATION", "600"))
# Durable per-agent daily call cap (overridable per binding). Bounds PSTN spend.
VOIP_DEFAULT_DAILY_CALL_CAP = int(os.getenv("VOIP_DEFAULT_DAILY_CALL_CAP", "50"))
# WSS ticket TTL for the Twilio Media Streams socket — wide enough to cover
# PSTN dial + ring (the 30s browser default is too short, call setup > 30s).
VOIP_TICKET_TTL_SECONDS = int(os.getenv("VOIP_TICKET_TTL_SECONDS", "180"))
# Redis staged-intent TTL (seconds) — consumed at WS-connect, sized for ringing.
VOIP_INTENT_TTL_SECONDS = int(os.getenv("VOIP_INTENT_TTL_SECONDS", "180"))
# Outbound-call trigger rate limit (per owner+destination sliding window).
VOIP_CALL_RATE_LIMIT = int(os.getenv("VOIP_CALL_RATE_LIMIT", "5"))
VOIP_CALL_RATE_WINDOW = int(os.getenv("VOIP_CALL_RATE_WINDOW", "60"))  # seconds

# Default GitHub Template Repositories
# Just repo identifiers — metadata is fetched from each repo's template.yaml at runtime.
# Admins can override this list via Settings → GitHub Templates (stored in system_settings).
#
# Intentionally EMPTY (#1931). The bundled list had gone stale — a pre-2026 repo
# set no install had ever overridden — so every operator browsed the same dead
# catalog. Curating GitHub templates is an explicit operator act, not a bundled
# default. An empty default costs nothing: any repo is still creatable at any
# time via `template: github:owner/repo` (`template_service.get_github_template`
# resolves an unconfigured id through its dynamic branch), so this removes a
# *browse* surface, never a *create* capability. It also means `GET /api/templates`
# makes zero outbound GitHub calls on a cold metadata cache.
#
# Do NOT refill this list. Keep the constant: TMPL-001's None-vs-[] fallback,
# routers/settings.py, and the Settings "defaults" badge all reference it. It is
# now the FLOOR under the remote template registry rather than the only source —
# trinity-enterprise#14 repointed this seam, so the resolution order is
# `admin DB override -> remote registry -> this list`. Refilling it would give
# every install a second, un-curatable catalog that no registry edit can remove.
DEFAULT_GITHUB_TEMPLATE_REPOS: list[str] = []


# --- Remote template registry (TMPL-002, trinity-enterprise#14) -------------
# The GitHub half of the catalog is sourced at RUNTIME from a `registry.yaml`
# fetched over HTTPS, so curating which starter agents an install offers is a
# vendor file edit rather than a Trinity release. Purely additive: it fills the
# branch the empty list above leaves, is never consulted when an admin has
# curated their own list, and every failure mode degrades back to that floor.
#
# `TEMPLATE_REGISTRY_ENABLED=false` is the HARD kill switch — the air-gap /
# policy answer. No `system_settings` row can turn it back on; the admin toggle
# (`template_registry_enabled`, default true when absent) is composed with this
# at the consumer, exactly as OPERATOR_INTAKE / TELEMETRY_SHARING compose theirs.
#
# Deliberately NOT resolved through `settings_service._resolve_bool_flag`: that
# helper's env leg is OPT-IN ONLY ("true"/"1"/"yes" -> True, anything else falls
# through to `default`), so with `default=True` it would silently swallow
# `TEMPLATE_REGISTRY_ENABLED=false` and ship an inert kill switch (#1039 class).
#
# Deliberately NOT coupled to DO_NOT_TRACK, unlike the two flags above. Those
# honour it because they SEND data about the operator. A registry fetch sends
# nothing — it is a package-index read, and npm and Homebrew do not disable
# their default registries under DNT. It is still outbound egress on a default
# install, which is a real behavioural change and carries a release note.
TEMPLATE_REGISTRY_ENABLED = (
    os.getenv("TEMPLATE_REGISTRY_ENABLED", "true").strip().lower() == "true"
)
# Vendor-operated default. `raw.githubusercontent.com` deliberately: no new
# infra, a public audit trail, and curation is literally a git commit. The
# document served here must exist before the release ships — an empty
# `version: 1` / `templates: []` is a valid registry and gives day-one
# behaviour of "fetch succeeds, zero entries, catalog unchanged, no warnings"
# (the ent#137 ship prerequisite).
TEMPLATE_REGISTRY_URL = os.getenv(
    "TEMPLATE_REGISTRY_URL",
    "https://raw.githubusercontent.com/Abilityai/trinity-templates/main/registry.yaml",
)


# ============================================================================
# Retention (#1039 community floor / #1638 upgrade safety)
# ============================================================================
# These live in config.py — a leaf module — rather than services/settings_service.py
# because database.py seeds them during init_database(), which runs at import
# time. settings_service imports `from database import db`, so reaching into it
# from the seed path is a circular import (#1638). settings_service re-exports
# both names, so `from services.settings_service import ...` keeps working.

# Community retention floor (days). The audit log is EXEMPT — it keeps a
# 365-day integrity floor (see audit_retention_service). This is also the value
# the enterprise `retention` module clamps unentitled writes to.
COMMUNITY_RETENTION_FLOOR_DAYS = 5

# #1638: the windows a FRESH install is seeded with, applying the community
# floor to new installs only. Seeded once, against an empty database, by
# database._seed_fresh_install_retention() — never written to an install that
# already has data.
#
# This is the ONLY mechanism that may apply the floor. Do NOT apply it by
# lowering OPS_SETTINGS_DEFAULTS: those are read at prune time as the fallback
# for an install with no row, so lowering one retroactively hard-DELETEs the
# existing data of every install that never opted in — silently, on its next
# boot. That is #1638, and it cost a production instance ~3 months of history.
#
# `agent_soft_delete_retention_days` is deliberately ABSENT: it is a *recovery*
# window, not a log window. Its expiry chains purge_agent_ownership ->
# clear_agent_runtime_state -> remove_agent_volumes (#1581), destroying the
# agent's workspace/public/shared volumes and any declared `data_paths` runtime
# data (#1169). The floor does not apply to it in ANY edition.
# ent#237: the bundled community skills source, written into a FRESH install so
# the library is never empty out of the box (AC#3). Seeded as a row rather than
# resolved as a code default at read time, for the same reason as the retention
# floor above: an existing install must not silently acquire a source it never
# configured, and an admin who deletes or disables this one must have that stick
# across restarts. A code-default fallback would resurrect it on every boot.
#
# `ref_type: tag` is AC#5 — the community catalog takes PRs from strangers and
# skills carry executables the ent#139 runner runs, so instances follow a tag we
# bump deliberately, never the branch head. The repo itself is ent#296; until it
# cuts its first tag this seed points at a 404 and `sync_library` reports a
# failed source (fail-soft by design — it never raises).
#
# The tag name must match what ent#296 actually publishes (its first cut was
# v0.1.0, 2026-08): a default naming a tag that does not exist leaves every
# fresh install seeded with a source that can never sync — and the failure is
# quiet (a failed row in Settings), not loud. Bump this in lockstep with the
# catalog's releases. A bump reaches new installs through the seed, and existing
# installs whose default source still points where the seed put it through the
# boot follow (trinity-enterprise#529, forward only); a source an admin
# retargeted stays where they put it (#2545 moved it to v0.2.0, the release that added
# the project-management category; #3123 to v0.3.0, the release that added
# `update-dashboard`, which the metrics tiles point users at; #3430 to v0.5.0,
# the release whose `project-status` and `add-pipeline` match the platform's
# ask and escalation contracts; abilityai/trinity-enterprise#1492 to v0.5.5,
# the release with no OpenCode shell line (an exclamation mark against a
# backtick, which OpenCode runs before any guardrail hook) and no file named
# with a bare at sign (which OpenCode reads in unchecked) in any skill, and
# whose project skills match the Projects task contract;
# `.env.example` and
# `docs/user-docs/automation/skills-and-playbooks.md` state the same value and
# `tests/unit/test_2545_skill_source_pin.py` keeps the three in step). The env
# var is the escape hatch for an instance that wants an older or newer catalog.
#
# TRINITY_DEFAULT_SKILL_SOURCE="" disables the seed entirely for an operator who
# wants no community catalog (mirrors TRINITY_DEFAULT_SYSTEM_MANIFEST).
# The built-in catalog. Only a default seeded from THIS url follows the bundled
# pin on upgrade (trinity-enterprise#529): a fork may not carry the next tag.
BUNDLED_SKILL_SOURCE_URL = "github.com/abilityai/trinity-skills"
DEFAULT_SKILL_SOURCE_URL = os.getenv(
    "TRINITY_DEFAULT_SKILL_SOURCE", BUNDLED_SKILL_SOURCE_URL
)
DEFAULT_SKILL_SOURCE_REF = os.getenv("TRINITY_DEFAULT_SKILL_SOURCE_REF", "v0.5.5")
DEFAULT_SKILL_SOURCE_NAME = "Trinity Community Skills"

# ============================================================================
# Install provenance (#2380)
# ============================================================================
# HOW this instance was installed, so a surface can be shown to a marketplace
# operator and to NOBODY else. The value is recorded once at first boot from
# `TRINITY_INSTALL_SOURCE` (see `database._record_install_source`) and read back
# from `system_settings` thereafter.
#
# An env var rather than a marker file (`/etc/trinity/install-source`), which
# the issue also offered: `config.py` reads zero files today, and a file would
# need a read-only bind mount added to every compose file — the packaging class
# this codebase has shipped repeatedly (#1039, #1056, #1707), where the value
# never reaches the container and the feature is silently inert forever. The
# provisioning script already writes `.env`; this is one more line in it.
#
# Provenance is the gate rather than observed TLS/network state because the two
# are not distinguishable from inside the container. Measured across the managed
# fleet, every instance serves plain HTTP with no domain over a Tailscale CGNAT
# address — identical in shape to an unhardened public droplet, and already
# correct (HTTP over a WireGuard tunnel is encrypted transport). Keying on TLS
# state fires permanently on every paying client; keying on provenance cannot.
INSTALL_SOURCE_SETTING_KEY = "install_source"
INSTALL_SOURCE_ENV_VAR = "TRINITY_INSTALL_SOURCE"
INSTALL_SOURCE_UNKNOWN = "unknown"

# The closed set. The env value is normalised (`.strip().lower()`) before it is
# matched, so `  DO-Marketplace  ` is accepted — `.env` is a trusted provisioning
# channel written by a script, and normalisation can only ever map onto a value
# already in this set, so it widens what is *spelled* acceptably without widening
# what is *accepted*. An unrecognised value is NOT recorded and reads as
# `unknown` — never coerced toward a marketplace value, and never recorded as
# `unknown` either, so a corrected marker on a later boot can still land
# (recording it would let one typo permanently freeze provenance via
# first-write-wins).
INSTALL_SOURCE_VALUES = frozenset({
    "do-marketplace",
    "vultr-marketplace",
    # A doc-driven install onto a DigitalOcean droplet (#2380). Distinct from
    # the generic `script` because the installer that writes it has PROVEN it is
    # on DigitalOcean — `start.sh --provision --cloud digitalocean` refuses to
    # run at all unless DO's metadata service answers — so the value is a fact
    # the machine established, not a claim an operator typed.
    "do-script",
    # AWS (#3004): the Marketplace AMI's first boot, and a doc-driven install
    # onto EC2. `aws-script` is established the same way `do-script` is —
    # `start.sh --provision --cloud aws` refuses to run unless EC2's metadata
    # service issues it an IMDSv2 token.
    "aws-marketplace",
    "aws-script",
    "script",
    INSTALL_SOURCE_UNKNOWN,
})

# The subset that renders the first-run hardening guide. Kept here rather than
# in the frontend so the browser holds no second copy of the predicate (the
# ent#386 rule); the flag surface ships the resolved boolean, not this set.
MARKETPLACE_INSTALL_SOURCES = frozenset({"do-marketplace", "vultr-marketplace", "aws-marketplace"})

# Which installs the first-run hardening guide is offered to. Deliberately a
# SEPARATE set from `MARKETPLACE_INSTALL_SOURCES` rather than a widening of it:
# `marketplace_install` answers "did this come from a vendor listing", which is
# a different question with other consumers, and conflating them would make a
# doc-driven install start claiming a marketplace provenance it does not have.
#
# What the two sets share is the property the guide actually needs — the install
# is known to have landed on a public cloud VM at a bare IP with no domain, so
# the advice applies. What it must NOT include is `script` or `unknown`: the
# managed fleet runs plain HTTP behind a WireGuard/Tailscale tunnel, with no
# domain, no HTTPS flag and a 100.x address, so a gate on TLS state (or on "any
# install") would fire permanently on every paying client's instance. Provenance
# is why this gate exists.
HARDENING_GUIDE_INSTALL_SOURCES = MARKETPLACE_INSTALL_SOURCES | {"do-script", "aws-script"}

TRINITY_INSTALL_SOURCE = os.getenv(INSTALL_SOURCE_ENV_VAR, "").strip().lower()


COMMUNITY_FRESH_INSTALL_SEED = {
    "execution_log_retention_days": str(COMMUNITY_RETENTION_FLOOR_DAYS),
    "execution_row_retention_days": str(COMMUNITY_RETENTION_FLOOR_DAYS),
    "health_check_retention_days": str(COMMUNITY_RETENTION_FLOOR_DAYS),
    "schedule_soft_delete_retention_days": str(COMMUNITY_RETENTION_FLOOR_DAYS),
}


# ============================================================================
# Ops-settings value validation (ent#297)
# ============================================================================
# `PUT /api/settings/ops/config` took `Dict[str, str]` and wrote it straight to
# `db.set_setting` with NO type or range check, so every ops setting — including
# the eight retention windows that drive irreversible deletion — accepted any
# string at all.
#
# Read the failure modes precisely, because they are asymmetric and the
# intuitive one is the harmless one:
#
#   * GARBAGE FAILS SAFE. Every reader coerces via `max(int(raw), 0)` inside a
#     try/except returning 0, and 0 means "sweep disabled". So "abc" widens
#     retention to forever. Wrong, but not destructive.
#   * A SMALL VALID INTEGER IS THE CATASTROPHIC INPUT. `{"execution_row_
#     retention_days": "1"}` is well-typed, in range for any naive check, and
#     deletes the fleet's execution history on the next 5-minute cleanup cycle.
#
# So validation is NOT what stops the ent#297 attack, and it must not be sold as
# such: a legitimate admin may genuinely want a 1-day window, and no range check
# can tell that apart from an attack. The controls that stop it are the admin
# gate rejecting agent principals (the root fix) and the #1644 blast-radius
# guard refusing an over-threshold sweep. What validation buys is narrower and
# still worth having — a malformed write fails LOUDLY at the boundary instead of
# silently coercing to a value nobody chose, which is the #1525
# validate-at-the-boundary rule and the same reasoning as the #506 ceiling's
# dedicated range-checked route.
# 10 years. Chosen to MATCH the enterprise `retention` module's own
# `_MAX_DAYS` (`RetentionConfigUpdate` validates every window `ge=0, le=3650`),
# not picked independently — these are two write paths to the same values, and
# a wider OSS bound would let an admin store a window the managed panel then
# refuses to edit, i.e. a value its own GET surfaces and its own PUT rejects.
# The enterprise constant can't be imported here (private submodule, and OSS
# must build without it), so the alignment is by value + this note.
_DAYS_MAX = 3650
_PERCENT = (0, 100)
_MINUTES = (0, 525600)              # 1 year

# key -> (kind, min, max); `None` bound = unbounded on that side.
# The operator-tunable retention OPS-settings keys reported by
# `GET /api/settings/retention` (audit log excluded — separate env-driven
# 365-day floor). Membership here means "is a retention window"; it does NOT
# mean "gets the community floor" — that set is COMMUNITY_FRESH_INSTALL_SEED.
RETENTION_OPS_KEYS = (
    "execution_log_retention_days",
    "execution_row_retention_days",
    "health_check_retention_days",
    "agent_soft_delete_retention_days",
    "schedule_soft_delete_retention_days",
    # #1644: these two ARE retention windows and were missing here, so three
    # readers were silently blind to them:
    #   - `POST /api/settings/ops/reset` skips only RETENTION_OPS_KEYS, so it
    #     DELETED these two rows while reporting "retention windows unchanged";
    #   - `GET /api/settings/retention` never reported them;
    #   - `log_effective_retention_windows()` never logged them at boot — the
    #     exact observability gap that made #1638 invisible.
    # Membership means "is a retention window"; it does NOT mean "gets the
    # community floor" (that set is COMMUNITY_FRESH_INSTALL_SEED, unchanged).
    "agent_reports_retention_days",
    "operator_queue_retention_days",
    # #1296: terminal agent_reminders rows (fired/cancelled/failed). A retention
    # window (surfaced/logged/reset-protected), NOT a community-floor key.
    "agent_reminders_retention_days",
    # ent#433: the two subscription-telemetry windows.
    #   - subscription_headroom_retention_days is the new probe-history table.
    #   - subscription_failure_event_retention_days CONVERTS what used to be a
    #     hardcoded 24h sweep of subscription_rate_limit_events — the platform's
    #     only durable record of real agent work hitting a provider rate limit,
    #     previously destroyed daily with no window, no #1644 guard, and no
    #     GET /api/settings/retention entry while every sibling had all three.
    # Neither is a community-floor key (that set is COMMUNITY_FRESH_INSTALL_SEED):
    # the 5-day floor would silently truncate the 7-day default read window.
    "subscription_headroom_retention_days",
    "subscription_failure_event_retention_days",
    # #2216: database-backup artifacts under /data/backups. Membership here
    # buys the write-path protections (validated /ops/config only, generic
    # PUT 422-blocked, /ops/reset skips) — but its READ is special-cased:
    # every surface renders it through
    # services.db_backup_service.effective_backup_retention_days(), whose
    # coercion is INVERTED (garbage → 14, never → 0/keep-forever), and
    # GET /api/settings/retention excludes it from the generic windows map.
    # NOT a community-floor key (fewer days = the destructive direction here).
    "backup_retention_days",
    # trinity-enterprise#478: recorded metric points. A real row sweep, so it
    # carries its own `_guard_allows` site in cleanup_service (the #1771a
    # set-equality assertion is what makes that pairing mandatory rather than
    # remembered). Deliberately NOT a community-floor key: the 5-day floor
    # would gut a feature whose whole point is a year of history.
    "metrics_retention_days",
    # trinity-enterprise#165 (ruling D10): guardrail events. A row sweep with
    # its own `_guard_allows` site. Not a community-floor key: trinity#4281
    # joins an event to its execution row, and both default to 90 days.
    "guardrail_event_retention_days",
)

# The RETENTION_OPS_KEYS members whose prune is NOT a #1644 row sweep (#2216).
# `backup_retention_days` prunes FILE artifacts from the backup job's own tail;
# its bounded-destruction guarantee is structural (the fixed BACKUP_MIN_KEEP
# floor in db/backup_primitives.py — never zero recovery points), NOT the
# count-threshold/ack-gated `_guard_allows` refusal in cleanup_service: an
# ack-gated refusal fails in the INVERTED direction for backups (refused prune
# → backups fill the disk, #1871 class), so that prune must run unconditionally
# within its floor. `tests/unit/test_1771a_retention_edges.py` asserts every
# key in RETENTION_OPS_KEYS minus THIS set has exactly one `_guard_allows`
# call site — add a second file-artifact window HERE, or the guard fires.
NON_ROW_RETENTION_OPS_KEYS = frozenset({"backup_retention_days"})


# Default values for ops settings (as specified in requirements)
OPS_SETTINGS_DEFAULTS = {
    "ops_context_warning_threshold": "75",  # Context % to trigger warning
    "ops_context_critical_threshold": "90",  # Context % to trigger reset/action
    "ops_idle_timeout_minutes": "30",  # Minutes before stuck detection
    "ops_cost_limit_daily_usd": "50.0",  # Daily cost limit (0 = unlimited)
    "ops_max_execution_minutes": "10",  # Max chat execution time
    "ops_alert_suppression_minutes": "15",  # Suppress duplicate alerts
    "ops_log_retention_days": "7",  # Days to keep container logs
    "ops_health_check_interval": "60",  # Seconds between health checks
    "ssh_access_enabled": "false",  # Enable SSH access via MCP tool
    # trinity-enterprise#1068: a system apply unassigns a skill the member
    # already holds when the gate the manifest declares on it fails to write.
    "apply_unassign_on_failed_gate": "true",
    # trinity-enterprise#1859: an OpenCode agent's key is shown a core set of
    # Trinity tools plus a finder instead of every tool.
    "opencode_core_tool_list": "true",
    # RETENTION DEFAULTS — READ THIS BEFORE CHANGING A NUMBER BELOW (#1638).
    #
    # These are the fallback used at PRUNE time for an install with no
    # `system_settings` row, which is the default state for every install that
    # never touched retention. Lowering one of them silently hard-DELETEs the
    # existing data of every such install, ~seconds after its next boot, with no
    # error and a green /health. That is #1638; it cost ~3 months of execution
    # history on a real instance.
    #
    # So: these stay at the widest (safest) historical value. The #1039
    # community floor is applied to NEW installs by seeding rows
    # (COMMUNITY_FRESH_INSTALL_SEED), which only ever touches an empty DB.
    # If you want to shrink a window for existing installs, that is a migration
    # + a docs/migrations/ entry + an operator decision — not an edit here.
    #
    # Issue #772: retention policy for execution_log + agent_health_checks.
    # "0" disables that prune step.
    "execution_log_retention_days": "30",  # Null `execution_log` TEXT after N days (#772)
    "execution_row_retention_days": "90",  # DELETE schedule_executions rows after N days (#772)
    "health_check_retention_days": "7",    # DELETE agent_health_checks rows after N days (#772)
    # Issue #834 Phase 1a: soft-delete retention for agents. After
    # DELETE /api/agents/{name}, the agent_ownership row is marked
    # `deleted_at = NOW` and child rows are preserved. The cleanup
    # sweep hard-deletes rows older than this many days (cascading
    # child tables via #816's purge primitive) AND removes the agent's
    # data volumes (#1581). "0" disables the sweep entirely.
    # #1638: EXEMPT from the community floor in every edition — this is a
    # recovery window whose expiry destroys agent workspaces, not a log window.
    "agent_soft_delete_retention_days": "180",
    # Issue #834 Phase 1b: per-schedule soft-delete. "0" disables the sweep.
    "schedule_soft_delete_retention_days": "30",
    # Issue #918: retention for agent_reports. Rows older than this many days
    # are deleted by the cleanup sweep. "0" disables the sweep.
    "agent_reports_retention_days": "90",
    # Issue #1142: retention for terminal operator_queue rows
    # (acknowledged/cancelled/expired). "0" disables the sweep. `responded` rows
    # get a more generous fixed floor (never deleted younger than #772's guard).
    "operator_queue_retention_days": "90",
    # #2915: hours a queue item may sit pending before the card carries an aging
    # marker and the filing agent gets a receipt. Read at request time (no sweep);
    # "0" disables — the retention-key idiom. Not a retention window: nothing is
    # deleted by it, so it is deliberately NOT in RETENTION_OPS_KEYS.
    "operator_queue_aging_hours": "24",
    # Issue #1296: retention for TERMINAL agent_reminders (fired/cancelled/
    # failed). Rows older than this many days are deleted; pending/firing never
    # deleted. "0" disables the sweep. Wide/safe default per the #1638 floor rule.
    "agent_reminders_retention_days": "90",
    # ent#433: subscription headroom probe history. Volume is bounded by #471's
    # own floors (<=1 probe/15min/subscription; the click path is floored at
    # 60s), so 30 days is a few thousand rows per subscription. It is no longer
    # purely demand-driven: ent#434's sampler adds a background floor of one
    # probe per subscription per SAMPLE_INTERVAL_SECONDS, which raises the row
    # count on an unwatched instance while staying well inside the same floors. "0" disables the sweep. Wide/safe per the #1638 floor rule.
    "subscription_headroom_retention_days": "30",
    # ent#433: subscription_rate_limit_events. This table was swept at a
    # HARDCODED 24 hours before ent#433 — widening to 30 is the #1638-SAFE
    # direction (no install loses data) and changes no existing answer, because
    # every consumer already filters by time itself (hours=24 at the pressure
    # call site, a 2h predicate for rate_limited_now). Do not lower it.
    "subscription_failure_event_retention_days": "30",
    # Issue #2216: retention for database-backup artifacts. The #1638 "widest
    # value" rule applies in spirit but the direction INVERTS: raising this
    # default costs disk on every un-configured install (#1871 class), while
    # lowering it deletes recovery points — NEVER lower it for existing
    # installs without a migration note, and never raise it casually either.
    # "0" is INVALID for this key (validated 1–3650): keep-forever is the
    # disk-fill trap; disabling backups is DB_BACKUP_ENABLED=false.
    "backup_retention_days": "14",
    # trinity-enterprise#478: how long a recorded metric point is kept. A year
    # so a metric can be compared against the same month last year, which is
    # the question a business metric exists to answer. "0" disables the sweep
    # (keep forever), as on every row window above. Wide/safe per #1638.
    "metrics_retention_days": "365",
    # trinity-enterprise#165 (ruling D10): how long a guardrail event is kept,
    # counted from when the backend received it. 90 matches agent_reports and
    # execution_row_retention_days, so trinity#4281's join to the execution row
    # lasts as long as the event. "0" disables the sweep. Wide/safe per #1638:
    # never lower it, it is read at prune time for every install with no row.
    "guardrail_event_retention_days": "90",
    # trinity-enterprise#478: per-agent per-UTC-day WRITE budget for recorded
    # points. "0" is unlimited, following `ops_cost_limit_daily_usd` and the
    # `max_agents_*` convention — an operator must be able to lift a cap
    # without typing a huge number. At the ent#482 norm (tens of points a day)
    # this is a ceiling against a runaway writer, not a working limit.
    "metrics_daily_point_cap": "100000",
    # #2806: how many agent-to-agent hops one chain may take. A non-agent
    # principal's call is a root (depth 0); each agent-principal hop is
    # `1 + max(depth of the caller's running rows)`, and a hop above this
    # value is refused before any model work. 8 matches ROOM_MAX_CHAIN_DEPTH;
    # the derivation errs toward over-refusal, so the default is generous.
    "inter_agent_max_chain_depth": "8",
    # #2973: event-subscription dispatches one source agent may send one
    # subscriber agent per one-hour Redis window, across all subscriptions
    # between the two (an agent key can create subscriptions on itself, so a
    # per-subscription cap multiplies; a per-subscriber cap lets one noisy
    # source starve the rest). Chain depth bounds how deep a chain runs; this
    # bounds how often.
    "event_dispatch_max_fires_per_hour": "120",
    # #4357: caller wakes one callee may send one delegator per one-hour Redis
    # window (ent#1102 wakes). A wake stands at the delegator's own depth, so
    # depth no longer bounds how many wakes follow one another; this does.
    # "0" (or less) is unlimited — the `metrics_daily_point_cap` convention.
    "caller_wake_max_per_hour": "120",
    # #4962: hours an open platform alert must keep recurring before its
    # subscribers hear about it again (`agent.alert.persisting`), and again
    # after each further multiple. "0" turns the re-announce off.
    "platform_alert_renotify_hours": "6",
}


OPS_SETTINGS_VALIDATION = {
    "ops_context_warning_threshold": ("int", *_PERCENT),
    "ops_context_critical_threshold": ("int", *_PERCENT),
    "ops_idle_timeout_minutes": ("int", *_MINUTES),
    "ops_cost_limit_daily_usd": ("float", 0, 1_000_000),
    "ops_max_execution_minutes": ("int", *_MINUTES),
    "ops_alert_suppression_minutes": ("int", *_MINUTES),
    "ops_log_retention_days": ("int", 0, _DAYS_MAX),
    "ops_health_check_interval": ("int", 1, 86400),
    "ssh_access_enabled": ("bool", None, None),
    "apply_unassign_on_failed_gate": ("bool", None, None),
    "opencode_core_tool_list": ("bool", None, None),
    # The row-retention windows (RETENTION_OPS_KEYS, minus #2216's backup key
    # below). `0` is a documented, meaningful value on every one of THESE —
    # "disable this sweep" — so the lower bound is 0 and NOT the community floor. Clamping to the floor here would be
    # wrong twice over: it would silently rewrite an operator's explicit choice,
    # and the floor is a fresh-install SEED plus an enterprise entitlement
    # clamp, deliberately NOT an OSS hard limit (#1039/#1638).
    "execution_log_retention_days": ("int", 0, _DAYS_MAX),
    "execution_row_retention_days": ("int", 0, _DAYS_MAX),
    "health_check_retention_days": ("int", 0, _DAYS_MAX),
    "agent_soft_delete_retention_days": ("int", 0, _DAYS_MAX),
    "schedule_soft_delete_retention_days": ("int", 0, _DAYS_MAX),
    "agent_reports_retention_days": ("int", 0, _DAYS_MAX),
    "operator_queue_retention_days": ("int", 0, _DAYS_MAX),
    "operator_queue_aging_hours": ("int", 0, 8760),  # #2915 — a year of hours
    "agent_reminders_retention_days": ("int", 0, _DAYS_MAX),
    # ent#433 — the two subscription-telemetry windows. `0` means "disable this
    # sweep" on both, same as the row windows above.
    "subscription_headroom_retention_days": ("int", 0, _DAYS_MAX),
    "subscription_failure_event_retention_days": ("int", 0, _DAYS_MAX),
    # #2216: the backup window's fail-safe direction is INVERTED vs the rows
    # above — for backups "never prune" fills the disk (#1871 class), so `0`
    # ("disable the sweep" everywhere else = keep-forever here) is REJECTED.
    # Disabling backups is the separate, explicit DB_BACKUP_ENABLED=false.
    # The lower bound 1 plus the fixed BACKUP_MIN_KEEP=3 floor in
    # db/backup_primitives.py carry the "small valid integer" (#1644) safety.
    "backup_retention_days": ("int", 1, _DAYS_MAX),
    # trinity-enterprise#478. The window follows the row convention (`0`
    # disables). The cap's `0` means UNLIMITED, so its bounds are its own.
    "metrics_retention_days": ("int", 0, _DAYS_MAX),
    "guardrail_event_retention_days": ("int", 0, _DAYS_MAX),  # trinity-enterprise#165
    "metrics_daily_point_cap": ("int", 0, 10_000_000),
    # #2806: the floor is 1, not 0 — no value may refuse every agent call.
    "inter_agent_max_chain_depth": ("int", 1, 32),
    "event_dispatch_max_fires_per_hour": ("int", 1, 10_000),
    # #4357: `0` means UNLIMITED here, so the floor is 0.
    "caller_wake_max_per_hour": ("int", 0, 10_000),
    # #4962: `0` turns the re-announce off, so the floor is 0.
    "platform_alert_renotify_hours": ("int", 0, 8760),
}


# ---------------------------------------------------------------------------
# Env tier for ops settings (trinity-enterprise#478)
# ---------------------------------------------------------------------------

# The ops keys that read an environment variable when no `system_settings` row
# exists. OPT-IN PER KEY, deliberately: making every ops key env-backed would
# change precedence for ~20 keys that `GET /api/settings/retention` currently
# documents as having NO env layer — inert today (no such variables exist) but
# a policy change nobody asked for.
#
# The semantic is ONE semantic: env is a LIVE fallback, read on every
# resolution, never frozen into a row. A later `PUT /ops/config` row still
# wins; a later env change is honoured until such a row exists. The #2085 boot
# seeder therefore SKIPS a key whose env var is set and valid, rather than
# copying it into a row and quietly ending the env's authority.
ENV_BACKED_OPS_KEYS = {
    "metrics_retention_days": "METRICS_RETENTION_DAYS",
    "metrics_daily_point_cap": "METRICS_DAILY_POINT_CAP",
    "inter_agent_max_chain_depth": "INTER_AGENT_MAX_CHAIN_DEPTH",
    "caller_wake_max_per_hour": "CALLER_WAKE_MAX_PER_HOUR",
}

_env_ops_warned: set = set()


def env_ops_value(key: str) -> Optional[str]:
    """The env value for an env-backed ops key, if set AND valid.

    A malformed value is IGNORED with a one-time warning rather than crashing
    the boot or being silently accepted: an operator who typed
    `METRICS_RETENTION_DAYS=abc` gets the code default and a log line naming
    the variable, not a 500 on the first write of the day.
    """
    var = ENV_BACKED_OPS_KEYS.get(key)
    if not var:
        return None
    raw = os.getenv(var)
    if raw is None or raw == "":
        return None
    try:
        return validate_ops_setting(key, raw)
    except ValueError as exc:
        if key not in _env_ops_warned:
            _env_ops_warned.add(key)
            logging.getLogger(__name__).warning(
                "Ignoring invalid %s=%r (%s); using the built-in default for %s",
                var, raw, exc, key,
            )
        return None


def resolve_ops_default(key: str) -> Optional[str]:
    """The value an ops key takes when `system_settings` holds no row.

    Env first (for the listed keys only), then the code default. Lives in
    `config` rather than `settings_service` because the boot seeder runs at
    IMPORT time and can only import config — which is also why the settings
    layer resolves through this function instead of duplicating the chain.
    """
    return env_ops_value(key) or OPS_SETTINGS_DEFAULTS.get(key)


def validate_ops_setting(key: str, value: str) -> str:
    """Validate one ops setting; return it normalized, or raise ValueError.

    Unknown keys pass through untouched — `PUT /ops/config` already filters to
    `OPS_SETTINGS_DEFAULTS` and reports the rest as `ignored`, and turning that
    into a hard reject is a separate contract change.
    """
    spec = OPS_SETTINGS_VALIDATION.get(key)
    if spec is None:
        return value

    kind, low, high = spec
    raw = (value or "").strip()

    if kind == "bool":
        if raw.lower() not in ("true", "false"):
            raise ValueError(f"{key} must be 'true' or 'false' (got {value!r})")
        return raw.lower()

    try:
        parsed = int(raw) if kind == "int" else float(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"{key} must be {'an integer' if kind == 'int' else 'a number'} "
            f"(got {value!r}). An unparseable value used to coerce to 0, which "
            f"for a retention window silently means 'sweep disabled'."
        )

    if low is not None and parsed < low:
        raise ValueError(f"{key} must be >= {low} (got {parsed})")
    if high is not None and parsed > high:
        raise ValueError(f"{key} must be <= {high} (got {parsed})")

    return str(parsed)
