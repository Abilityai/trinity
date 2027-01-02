"""
Settings service for retrieving configuration values.

Provides centralized access to:
- Database-stored settings
- Environment variable fallbacks
- Typed conversions

This service breaks the circular dependency where services were importing
from routers.settings. Now all settings retrieval logic lives here, and
routers.settings re-exports these functions for backward compatibility.
"""
import json
import logging
import os
import time
from typing import Dict, List, Optional, Tuple
from database import db

logger = logging.getLogger(__name__)

# Platform default model (#831). Sonnet 5.5 since #4757 (was Sonnet 4.6): an
# install with no `platform_default_model` row resolves this, so it moves on
# upgrade; an admin's saved choice is a row and is kept. Mirrored as
# `DEFAULT_CLAUDE_MODEL` in the agent image (claude_code.py), parity-tested.
PLATFORM_DEFAULT_MODEL_KEY = "platform_default_model"
PLATFORM_DEFAULT_MODEL_VALUE = "claude-sonnet-5-5"
_platform_model_cache: Optional[str] = None
_platform_model_cache_ts: float = 0.0
# Whether the cached value came from a saved row (#4757): refreshed in the same
# block as `_platform_model_cache`, so resetting that cache resets this too.
_platform_model_saved_cache: bool = False
_PLATFORM_MODEL_CACHE_TTL = 60.0
# Abilityai/lilu#652: OpenCode's platform default is its own setting, because
# the fleet default above is a bare Claude id OpenCode refuses ("missing a
# provider prefix"). NO code default on purpose: unset means "send no model and
# let the agent's own `get_default_model()` decide" — a hardcoded local-model
# id here would be wrong on every install that does not run that model.
PLATFORM_DEFAULT_MODEL_OPENCODE_KEY = "platform_default_model_opencode"
OPENCODE_BASE_URL_SETTING = "opencode_default_provider_base_url"

# #894: current-gen models an agent owner may select as a per-agent override for
# public-facing channels. Derived from the single source of truth,
# `services/model_catalog.py` (#2086) — every selectable-model list now flows from
# that one file (add a model there, re-run `scripts/gen_model_catalog.py`). A model
# removed from this set after it was saved is treated as unset (→ platform default)
# by `db.get_public_channel_model`, matching the #1080 graceful-degradation posture.
from services.model_catalog import PUBLIC_CHANNEL_MODELS  # noqa: E402  (re-export)


def is_valid_public_channel_model(model: str) -> bool:
    """True if `model` is a selectable per-agent public-channel override (#894)."""
    return model in PUBLIC_CHANNEL_MODELS


# ============================================================================
# Ops Settings Configuration - moved from routers/settings.py
# ============================================================================

# Re-exported from config.py (a leaf module) — database.py seeds these during
# init_database(), which runs at import, and this module imports `db` from
# database, so defining them HERE is a circular import (#1638). Importers keep
# using `from services.settings_service import ...`.
#
# #2085 is the proof that this is a live trap and not historical trivia: the
# retention windows and their defaults were defined in this file, #2085's
# `_seed_retention_windows` imported them from here, and the resulting
# ImportError was swallowed by that seed's fail-safe contract — so the feature
# no-opped on every boot with a fully green unit suite. Anything
# `init_database()` reads belongs in config.py and is re-exported below.
import config  # noqa: E402
from config import (  # noqa: E402
    COMMUNITY_FRESH_INSTALL_SEED,  # noqa: F401  (re-export)
    COMMUNITY_RETENTION_FLOOR_DAYS,  # noqa: F401  (re-export)
    OPS_SETTINGS_DEFAULTS,  # noqa: F401  (re-export)
    RETENTION_OPS_KEYS,  # noqa: F401  (re-export)
)

# Descriptions for each ops setting
OPS_SETTINGS_DESCRIPTIONS = {
    "ops_context_warning_threshold": "Context usage percentage to trigger a warning (default: 75)",
    "ops_context_critical_threshold": "Context usage percentage to trigger critical alert or action (default: 90)",
    "ops_idle_timeout_minutes": "Minutes of inactivity before an agent is considered stuck (default: 30)",
    "ops_cost_limit_daily_usd": "Maximum daily cost limit in USD per agent (0 = unlimited) (default: 50.0)",
    "ops_max_execution_minutes": "Maximum allowed execution time for a single chat in minutes (default: 10)",
    "ops_alert_suppression_minutes": "Minutes to suppress duplicate alerts for same agent+type (default: 15)",
    "ops_log_retention_days": "Number of days to retain container logs (default: 7)",
    "ops_health_check_interval": "Seconds between automated health checks (default: 60)",
    "ssh_access_enabled": "Enable ephemeral SSH access to agent containers via MCP tool (default: false)",
    "apply_unassign_on_failed_gate": "When a system apply cannot write the gate a manifest declares on a skill the agent already holds, unassign that skill instead of leaving it running with no approval gate (default: true)",
    "opencode_core_tool_list": "Show OpenCode agents a core set of Trinity tools plus a tool finder instead of every tool, which keeps their first request small (default: true)",
    "execution_log_retention_days": "Days to retain the JSONL transcript on schedule_executions (default: 30, 0 = disabled, #772)",
    "execution_row_retention_days": "Days to retain finished schedule_execution rows; rows older than this are deleted (default: 90, 0 = disabled, #772)",
    "health_check_retention_days": "Days to retain agent_health_checks rows (default: 7, 0 = disabled, #772)",
    "agent_soft_delete_retention_days": "Days to retain soft-deleted agents before hard-purge (default: 180, 0 = disabled, #834)",
    "schedule_soft_delete_retention_days": "Days to retain soft-deleted schedules before hard-purge (default: 30, 0 = disabled, #834)",
    "agent_reports_retention_days": "Days to retain agent_reports rows (default: 90, 0 = disabled, #918)",
    "operator_queue_aging_hours": "Hours a pending operator-queue item may wait before it is marked as aging on the card and the filing agent receives a receipt (0 = disabled; default: 24, #2915)",
    "operator_queue_retention_days": "Days to retain terminal operator_queue rows (acknowledged/cancelled/expired; default: 90, 0 = disabled, #1142)",
    "agent_reminders_retention_days": "Days to retain terminal agent_reminders rows (fired/cancelled/failed; default: 90, 0 = disabled, #1296)",
    "guardrail_event_retention_days": "Days to retain guardrail events an agent reported, counted from when they arrived (default: 90, 0 = disabled, trinity-enterprise#165)",
    "subscription_headroom_retention_days": "Days to retain subscription headroom probe history used for utilization trends (default: 30, 0 = disabled, ent#433)",
    "subscription_failure_event_retention_days": "Days to retain subscription rate-limit/auth failure events (default: 30, 0 = disabled; was a hardcoded 24h sweep before ent#433)",
    "backup_retention_days": "Days to retain database-backup artifacts in /data/backups (default: 14, bounds 1-3650 — 0 is invalid; the newest 3 artifacts are always kept; disable backups via DB_BACKUP_ENABLED=false, #2216)",
    "metrics_retention_days": "Days to retain recorded metric points (default: 365, bounds 0-3650; 0 disables the sweep and keeps them forever). Bootstrap via METRICS_RETENTION_DAYS until a value is saved here (trinity-enterprise#478)",
    "metrics_daily_point_cap": "Maximum metric points one agent may record per UTC day (default: 100000, bounds 0-10000000; 0 is unlimited). Bootstrap via METRICS_DAILY_POINT_CAP until a value is saved here (trinity-enterprise#478)",
    "inter_agent_max_chain_depth": "Maximum agent-to-agent hops in one call chain (default: 8, bounds 1-32). A hop past it is refused with 403 inter_agent_depth_exceeded before any model work. Bootstrap via INTER_AGENT_MAX_CHAIN_DEPTH until a value is saved here (#2806)",
    "event_dispatch_max_fires_per_hour": "Maximum event-subscription dispatches from one source agent to one subscriber agent per hour, across all subscriptions between them (default: 120, bounds 1-10000). Dispatches past it are skipped and the subscriber gets one alert per window (#2973)",
    "caller_wake_max_per_hour": "Maximum wakes one agent's ended runs may send the agent that delegated them per hour (default: 120, bounds 0-10000, 0 = unlimited). A wake past it is skipped and audited, the delegator gets one alert per window, and the ending stays readable with get_execution_result. Bootstrap via CALLER_WAKE_MAX_PER_HOUR until a value is saved here (#4357)",
}


# --- Remote template registry keys (TMPL-002, trinity-enterprise#14) -------
# #2691: set the first time a real request arrives for the saved public URL and
# a certificate is obtained for it (written by the on-demand-TLS gate in
# `routers/public.py`, stored as `<iso>|<host>`). Never cleared: a change of host
# makes the stamp stop matching on read (`is_public_url_reached`). It is the only
# evidence this instance can hold that the name an operator typed actually
# works — everything else here is what the instance ADVERTISES, not what was
# observed.
PUBLIC_URL_REACHED_KEY = "public_url_reached_at"

# trinity-enterprise#1101: may an off-box client reach /mcp? Written only
# through PUT /api/settings/mcp-external-access (the generic catch-all refuses
# it). Absent row → `MCP_EXTERNAL_ACCESS` env opt-in → default OFF.
MCP_EXTERNAL_ACCESS_KEY = "mcp_external_access"
MCP_EXTERNAL_ACCESS_ENV = "MCP_EXTERNAL_ACCESS"
# trinity-enterprise#1421: who set the switch, when it was not a person. A JSON
# `{"by": "<feature>"}` written next to the switch by a feature that turns it
# on for its own reason, so that feature can undo exactly what it did and
# nothing else. The admin's PUT clears it: the choice is then the admin's. The
# admin's Clear of a feature's value turns it into `{"declined": "<feature>"}`,
# which the feature reads as "do not turn it on again" until that PUT. Neither
# the switch nor the mark is written or deleted through the generic catch-all.
MCP_EXTERNAL_ACCESS_SET_BY_KEY = "mcp_external_access_set_by"
# The mark's roles. `by`: the feature set the switch. `yielded`: the feature
# follows the switch but the value is the admin's (their PUT, or a row they
# had already written). `pending`: the feature follows the switch and will
# set it once its source settles (a close this instance started that is still
# finishing). `declined`: the admin cleared while the feature followed it, and
# the feature must not turn it on again. A feature may keep
# fields of its own beside the role (a hold while it reopens, a fence time
# `at`); the admin's PUT changes the role only and leaves those as they are.
MCP_EXTERNAL_ACCESS_ROLES = ("by", "yielded", "pending", "declined")
# The roles under which a feature follows the switch: a Clear is then a decline.
MCP_EXTERNAL_ACCESS_FOLLOWING = ("by", "yielded", "pending")

TEMPLATE_REGISTRY_URL_KEY = "template_registry_url"
TEMPLATE_REGISTRY_ENABLED_KEY = "template_registry_enabled"
TEMPLATE_REGISTRY_GENERATION_KEY = "template_registry_generation"
TEMPLATE_REGISTRY_LKG_KEY = "template_registry_lkg"

#: Every registry key the generic `PUT /api/settings/{key}` must refuse, so the
#: dedicated validated route is the only write path. The URL alone would be
#: enough to matter (the SSRF gate lives on that route); `generation` and `lkg`
#: are here because they are the cache itself, and a writable cache is a
#: poisonable one. Same 422-with-a-pointer shape as RETENTION_OPS_KEYS (ent#297)
#: and SKILLS_AUTOMATION_KEYS (ent#236).
TEMPLATE_REGISTRY_KEYS = frozenset({
    TEMPLATE_REGISTRY_URL_KEY,
    TEMPLATE_REGISTRY_ENABLED_KEY,
    TEMPLATE_REGISTRY_GENERATION_KEY,
    TEMPLATE_REGISTRY_LKG_KEY,
})


class SettingsService:
    """
    Centralized service for retrieving settings.

    Hierarchy:
    1. Database setting (if exists)
    2. Environment variable (fallback)
    3. Default value (if provided)
    """

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Get a setting from database with optional default."""
        value = db.get_setting_value(key, None)
        return value if value is not None else default

    # =========================================================================
    # Credential-bearing settings — encrypted at rest (trinity-enterprise#435)
    # =========================================================================
    #
    # These rows hold LIVE third-party credentials and used to sit in cleartext
    # (CWE-312). They now resolve encrypted-row → legacy-row-with-lazy-migration
    # → env → '', with the policy in ``services/secret_settings.py``.
    #
    # Resolution order matters twice over. Encrypted-first means the steady state
    # never touches the legacy key at all — one read, same cost as before. The
    # legacy leg is not dead code that the migration made unreachable: a
    # pre-fix backup restore, a rollback-then-roll-forward, or a direct DB write
    # can all put cleartext back, and the read path is the only thing that
    # notices. So it re-encrypts and DELETEs on sight, which makes cleartext
    # transient by construction rather than merely absent right now.
    #
    # Fail-open on READ (an unreadable envelope degrades to env, never a 500 —
    # ``get_elevenlabs_api_key``'s rule) and fail-CLOSED on WRITE (no encryption
    # key ⇒ refuse, never silently store cleartext, which is the whole defect).

    def _resolve_secret_setting(self, key: str, env_var: str) -> str:
        """Encrypted row → legacy cleartext row (migrated on sight) → env → ''."""
        return self._stored_secret_setting(key) or os.getenv(env_var, '')

    def _stored_secret_setting(self, key: str) -> str:
        """The settings half of ``_resolve_secret_setting`` — no env leg.

        Split out (ent#582) for the one resolver whose env fallback is not a
        single variable: the Gemini key, which `config` coalesces from two.
        """
        from services.secret_settings import (
            decrypt_secret_setting,
            encrypted_key_for,
            looks_like_envelope,
        )

        envelope = self.get_setting(encrypted_key_for(key))
        if envelope:
            # Unreadable envelope (wrong/rotated key, corrupt row) → '' so the
            # caller falls through to env rather than raising — but NOT to the
            # legacy row: a stale cleartext value silently outranking the
            # current encrypted one is worse than being unconfigured.
            return decrypt_secret_setting(key, envelope) or ''

        legacy = self.get_setting(key)
        if legacy and legacy.strip():
            if looks_like_envelope(legacy):
                # Legacy key already holds an envelope — a half-applied older
                # in-place scheme, or a hand-written row. Decrypt it, and let the
                # migration below normalise it onto the encrypted key name.
                decrypted = decrypt_secret_setting(key, legacy)
                if decrypted:
                    self._migrate_legacy_secret_setting(key, decrypted)
                    return decrypted
                return ''
            self._migrate_legacy_secret_setting(key, legacy)
            return legacy

        return ''

    def _migrate_legacy_secret_setting(self, key: str, value: str) -> None:
        """Encrypt ``value`` onto the encrypted key and drop the cleartext row.

        Best-effort: this runs on a READ path, so a failure must return the
        credential the caller asked for rather than break agent startup. The
        one-shot migration and the next read both retry it.

        ``--workers 2``-safe without a lock: two workers racing produce two
        different envelopes of the SAME plaintext, the upsert is last-write-wins,
        and both DELETEs of the legacy row are idempotent. Order is
        encrypt-then-write-then-delete, so a crash between steps leaves the
        cleartext row intact and the next read retries — never a lost credential.
        """
        from services.secret_settings import encrypt_secret_setting, encrypted_key_for

        try:
            db.set_setting(encrypted_key_for(key), encrypt_secret_setting(key, value))
            db.delete_setting(key)
            logger.warning(
                f"Migrated cleartext credential setting '{key}' to "
                f"'{encrypted_key_for(key)}' on read (ent#435). Rotate this "
                f"credential: historical backups still contain the plaintext."
            )
        except Exception as e:  # noqa: BLE001 — read path must not break
            logger.error(f"Failed to encrypt legacy credential setting '{key}': {e}")

    def set_secret_setting(self, key: str, value: str) -> None:
        """Persist a credential-bearing setting AES-256-GCM encrypted.

        The ONLY supported writer for the keys in ``SECRET_SETTING_KEYS`` — the
        cleartext row is refused at the sink. Also clears any legacy cleartext
        row, so re-setting a credential on a not-yet-migrated install is itself a
        migration.
        """
        from services.secret_settings import (
            SECRET_SETTING_KEYS,
            encrypt_secret_setting,
            encrypted_key_for,
        )

        if key not in SECRET_SETTING_KEYS:
            raise ValueError(
                f"'{key}' is not a registered credential setting; add it to "
                f"services.secret_settings.SECRET_SETTING_KEYS first"
            )
        cleaned = value.strip()
        if not cleaned:
            # A blank write means "unset", not "store an envelope of nothing".
            # Pre-ent#435 this stored `''`, which every reader treated as falsy
            # and fell through to the env var — so clearing preserves the
            # resolution exactly while keeping `has_secret_setting` (and the
            # `source: settings|env` field it backs) honest: an envelope of an
            # empty string would report "configured in settings" for a
            # credential that resolves from the environment.
            self.clear_secret_setting(key)
            return
        db.set_setting(encrypted_key_for(key), encrypt_secret_setting(key, cleaned))
        db.delete_setting(key)

    def clear_secret_setting(self, key: str) -> bool:
        """Remove a credential setting (both forms). True if anything was removed."""
        from services.secret_settings import encrypted_key_for

        removed_encrypted = db.delete_setting(encrypted_key_for(key))
        removed_legacy = db.delete_setting(key)
        return removed_encrypted or removed_legacy

    def has_secret_setting(self, key: str) -> bool:
        """Whether the credential is configured via settings (either form).

        Backs the ``source: "settings" | "env"`` fields on the admin status
        endpoints. Deliberately presence-only — it never decrypts, so a row
        written under a rotated key still reports "settings", which is the
        honest answer to *where is this configured*.
        """
        from services.secret_settings import encrypted_key_for

        return bool(self.get_setting(encrypted_key_for(key)) or self.get_setting(key))

    def get_anthropic_api_key(self) -> str:
        """Get Anthropic API key: encrypted setting → legacy → env → ''."""
        return self._resolve_secret_setting('anthropic_api_key', 'ANTHROPIC_API_KEY')

    def get_github_pat(self) -> str:
        """Get GitHub PAT: encrypted setting → legacy → env → ''."""
        return self._resolve_secret_setting('github_pat', 'GITHUB_PAT')

    def get_google_api_key(self) -> str:
        """Get Google API key: encrypted setting → legacy → env → ''."""
        return self._resolve_secret_setting('google_api_key', 'GOOGLE_API_KEY')

    # =========================================================================
    # OpenCode provider tier (Abilityai/lilu#653)
    # =========================================================================
    #
    # Injected into the container env of `runtime == opencode` agents ONLY, at
    # create/recreate. They are the PLATFORM tier: the agent's `.env` and its
    # `template.yaml runtime.env` both sit above the container baseline in the
    # agent-server spawn env, so a per-agent value always wins.

    def get_openrouter_api_key(self) -> str:
        """Platform OpenRouter key: encrypted setting → legacy → env → ''."""
        return self._resolve_secret_setting('openrouter_api_key', 'OPENROUTER_API_KEY')

    def get_opencode_default_provider_base_url(self) -> str:
        """Platform Ollama base URL for OpenCode agents: setting → env → ''.

        Not a credential (a URL), so a plain setting.
        """
        return (
            self.get_setting(OPENCODE_BASE_URL_SETTING)
            or os.getenv('OPENCODE_DEFAULT_PROVIDER_BASE_URL', '')
        ).strip()

    # =========================================================================
    # Platform keys configurable from the first-run flow (trinity-enterprise#582)
    # =========================================================================
    #
    # Resolved at CALL time, never frozen at import (the `get_elevenlabs_api_key`
    # rule), so a key saved in the browser works without a restart and in every
    # uvicorn worker.

    def get_gemini_api_key(self) -> str:
        """The platform Gemini key (voice, avatars, transcription).

        Encrypted ``google_api_key`` setting → ``GEMINI_API_KEY`` →
        ``GOOGLE_API_KEY`` env. The setting reuses the ent#435 ``google_api_key``
        secret because the platform already treats a Google API key as its Gemini
        key (``config.GEMINI_API_KEY`` coalesces the two env vars); the env leg
        reads that coalesced value at call time.
        """
        import config
        return self._stored_secret_setting('google_api_key') or config.GEMINI_API_KEY

    def get_resend_api_key(self) -> str:
        """Resend key: encrypted setting → legacy → ``RESEND_API_KEY`` env → ''."""
        return self._resolve_secret_setting('resend_api_key', 'RESEND_API_KEY')

    def get_email_provider(self) -> str:
        """The provider email is sent through: a Resend key SAVED IN SETTINGS
        selects Resend; otherwise ``EMAIL_PROVIDER`` env.

        A fresh install copies ``.env.example`` (``EMAIL_PROVIDER=console``), so a
        key the operator configured in the browser would otherwise be silently
        ignored — a dead end with no terminal-free way out.
        """
        import config
        if self.has_secret_setting('resend_api_key'):
            return 'resend'
        return (config.EMAIL_PROVIDER or 'console').lower()

    _EMAIL_FROM_SETTING = 'email_from_address'

    def get_email_from_address(self) -> str:
        """Sender address: ``email_from_address`` setting → ``SMTP_FROM`` env."""
        import config
        return (self.get_setting(self._EMAIL_FROM_SETTING) or '').strip() or config.SMTP_FROM

    def set_email_from_address(self, address: str) -> None:
        db.set_setting(self._EMAIL_FROM_SETTING, address.strip())

    def clear_email_from_address(self) -> bool:
        return db.delete_setting(self._EMAIL_FROM_SETTING)

    # =========================================================================
    # ElevenLabs / outbound-voice (TTS) settings (trinity-enterprise#117)
    # =========================================================================
    #
    # The key is stored AES-256-GCM encrypted (Invariant #12) under
    # ``elevenlabs_api_key_encrypted`` — unlike the plaintext anthropic/github/google
    # keys above — because it is a delivery secret with no env-only precedent to honor.
    # Resolution precedence: stored (encrypted) setting → ``ELEVENLABS_API_KEY`` env →
    # unavailable. Uncached (one SQLite read per call) for --workers 2 consistency, and
    # fail-open (any decrypt/read error falls back to env) so a bad row never 500s the
    # voice path or the feature-flags endpoint.

    _ELEVENLABS_KEY_SETTING = 'elevenlabs_api_key_encrypted'
    _DEFAULT_VOICE_SETTING = 'tts_default_voice_id'

    def get_elevenlabs_api_key(self) -> str:
        """Resolve the ElevenLabs API key: decrypted stored setting → env → ''."""
        envelope = self.get_setting(self._ELEVENLABS_KEY_SETTING)
        if envelope:
            try:
                from services.credential_encryption import CredentialEncryptionService
                decrypted = CredentialEncryptionService().decrypt(envelope)
                key = (decrypted.get('elevenlabs_api_key') or '').strip()
                if key:
                    return key
            except Exception as e:
                logger.error(f"Failed to decrypt ElevenLabs API key setting: {e}")
        return os.getenv('ELEVENLABS_API_KEY', '')

    def elevenlabs_key_source(self) -> str:
        """Report where the key resolves from, for the admin panel: override|env|none."""
        if self.get_setting(self._ELEVENLABS_KEY_SETTING):
            return 'override'
        if os.getenv('ELEVENLABS_API_KEY', '').strip():
            return 'env'
        return 'none'

    def set_elevenlabs_api_key(self, key: str) -> None:
        """Encrypt + persist the ElevenLabs API key (AES-256-GCM envelope)."""
        from services.credential_encryption import CredentialEncryptionService
        envelope = CredentialEncryptionService().encrypt({'elevenlabs_api_key': key.strip()})
        db.set_setting(self._ELEVENLABS_KEY_SETTING, envelope)

    def clear_elevenlabs_api_key(self) -> bool:
        """Remove the stored key (reverts to env/unavailable)."""
        return db.delete_setting(self._ELEVENLABS_KEY_SETTING)

    def get_default_voice_id(self) -> Optional[str]:
        """Platform default ElevenLabs voice id (plaintext setting; NULL when unset)."""
        value = self.get_setting(self._DEFAULT_VOICE_SETTING)
        return (value or '').strip() or None

    def set_default_voice_id(self, voice_id: str) -> None:
        db.set_setting(self._DEFAULT_VOICE_SETTING, voice_id.strip())

    def clear_default_voice_id(self) -> bool:
        return db.delete_setting(self._DEFAULT_VOICE_SETTING)

    # =========================================================================
    # Slack Integration Settings (SLACK-001)
    # =========================================================================

    def get_slack_client_id(self) -> str:
        """Get Slack Client ID from settings, fallback to env var.

        Deliberately NOT encrypted (ent#435): an OAuth client_id is a public
        identifier — ``slack_service.get_oauth_url`` puts it verbatim in the
        browser-visible authorize URL. Recorded as a reviewed exemption in
        ``secret_settings.PUBLIC_CREDENTIAL_SHAPED_KEYS``.
        """
        key = self.get_setting('slack_client_id')
        if key:
            return key
        return os.getenv('SLACK_CLIENT_ID', '')

    def get_slack_client_secret(self) -> str:
        """Get Slack Client Secret: encrypted setting → legacy → env (ent#435)."""
        return self._resolve_secret_setting('slack_client_secret', 'SLACK_CLIENT_SECRET')

    def get_slack_signing_secret(self) -> str:
        """Get Slack Signing Secret: encrypted setting → legacy → env (ent#435)."""
        return self._resolve_secret_setting('slack_signing_secret', 'SLACK_SIGNING_SECRET')

    def get_public_chat_url_setting(self) -> str:
        """The stored `public_chat_url` row only (no env fallback), normalised
        (#3881). For the webhook registrars that have always read the row
        directly; they must not register a dotted host either."""
        return normalize_public_url(self.get_setting('public_chat_url', '') or '')

    def get_public_chat_url(self) -> str:
        """Get Public Chat URL from settings, fallback to env var.

        Normalised on read too (#3881), so a row stored before the save path
        stripped a trailing host dot, or a dotted env value, never reaches a
        webhook or a link."""
        url = self.get_setting('public_chat_url')
        if url:
            return normalize_public_url(url)
        return normalize_public_url(os.getenv('PUBLIC_CHAT_URL', ''))

    def get_slack_transport_mode(self) -> str:
        """Get Slack transport mode: 'socket' (default) or 'webhook'."""
        mode = self.get_setting('slack_transport_mode')
        if mode:
            return mode
        return os.getenv('SLACK_TRANSPORT_MODE', 'socket')

    def get_slack_app_token(self) -> str:
        """Slack App-Level Token (xapp-…) for Socket Mode: encrypted → legacy → env."""
        return self._resolve_secret_setting('slack_app_token', 'SLACK_APP_TOKEN')

    # =========================================================================
    # Session tab feature flag (Phase 1.6 of SESSION_TAB_2026-04)
    # =========================================================================

    def is_session_tab_enabled(self) -> bool:
        """
        Whether the Session tab UI surface is exposed to users.

        Resolves in this order:
        1. system_settings row 'session_tab_enabled' ("true"/"false")
        2. SESSION_TAB_ENABLED env var (only honored as "false"/"0"/"no" to opt out)
        3. Default: True (GA — Phase 5.3, 2026-05-04)

        Admins can opt out by setting ``session_tab_enabled=false`` in
        system_settings or by exporting ``SESSION_TAB_ENABLED=false``.

        The flag gates only the new UI surface and the new
        ``/api/agents/{name}/session*`` endpoints. Chat is unaffected.
        """
        stored = self.get_setting('session_tab_enabled')
        if stored is not None:
            return str(stored).lower() in ("true", "1", "yes")
        env_val = os.getenv('SESSION_TAB_ENABLED', '').strip().lower()
        if env_val in ("false", "0", "no"):
            return False
        return True

    # =========================================================================
    # Brain Orb feature flags (trinity-enterprise#58/#60/#61; admin-configurable #85)
    # =========================================================================

    def _resolve_bool_flag(self, setting_key: str, env_var: str, default: bool = False) -> bool:
        """Shared stored→env→default boolean flag resolution (#85).

        Resolves in this order:
        1. system_settings row `setting_key` ("true"/"false") — wins in BOTH
           directions, so an admin toggle overrides the env var until cleared
        2. `env_var` honored as OPT-IN ("true"/"1"/"yes") — existing deployments
           with the env flag keep working unchanged
        3. `default`

        Fail-open (the #506 `clamp_to_ceiling` discipline): a settings-read
        failure falls back to the env/default leg instead of raising — these
        resolvers feed GET /api/settings/feature-flags, where an exception
        would 500 the endpoint and zero EVERY flag in the frontend store.

        Deliberately NO TTL cache: the backend runs `--workers 2`; a cache
        would let a stale worker keep serving a just-flipped flag (#506
        rationale). One SQLite read per gate check is negligible at brain-orb
        QPS — don't "helpfully" add one.
        """
        try:
            stored = self.get_setting(setting_key)
        except Exception:
            stored = None
        if stored is not None:
            return str(stored).lower() in ("true", "1", "yes")
        env_val = os.getenv(env_var, "").strip().lower()
        if env_val in ("true", "1", "yes"):
            return True
        return default

    def is_brain_orb_enabled(self) -> bool:
        """Brain Orb base platform flag — gates the orb page, tab, and every
        proxied `/brain-orb/*` route (trinity-enterprise#58). Runtime-resolved
        so an admin toggle applies without a backend restart (#85)."""
        return self._resolve_bool_flag("brain_orb_enabled", "BRAIN_ORB_ENABLED")

    def is_brain_orb_voice_enabled(self) -> bool:
        """Brain Orb voice tile flag (trinity-enterprise#60). Voice additionally
        requires the base flag AND GEMINI_API_KEY (env-only secret) — composed
        at the consumers, not here."""
        return self._resolve_bool_flag("brain_orb_voice_enabled", "BRAIN_ORB_VOICE_ENABLED")

    def is_direct_voice_enabled(self) -> bool:
        """Workspace Direct calls (trinity-enterprise#1046). On by default, unlike the
        opt-in flags `_resolve_bool_flag` was written for, so an env "false" has to be
        honoured here: that helper reads env values only as an opt-in."""
        env_off = os.getenv("DIRECT_VOICE_ENABLED", "").strip().lower() in ("false", "0", "no")
        return self._resolve_bool_flag("direct_voice_enabled", "DIRECT_VOICE_ENABLED", default=not env_off)

    def get_direct_voice_provider(self) -> str:
        """`auto` | `gemini` | `elevenlabs`. An unrecognised stored value reads as
        `auto` rather than breaking every call."""
        try:
            stored = (self.get_setting("direct_voice_provider") or "").strip().lower()
        except Exception:  # noqa: BLE001 - a settings read must not break the roster
            stored = ""
        return stored if stored in ("auto", "gemini", "elevenlabs") else "auto"

    def is_brain_orb_write_enabled(self) -> bool:
        """Brain Orb KB-write kill-switch (trinity-enterprise#61). Distinct from
        the base flag so the write/exec surface can be downed without downing
        read/voice. Write routes also require the base flag (composed at the
        router)."""
        return self._resolve_bool_flag("brain_orb_write_enabled", "BRAIN_ORB_WRITE_ENABLED")

    # =========================================================================
    # External MCP access (trinity-enterprise#1101)
    # =========================================================================

    def is_mcp_external_access_enabled(self) -> Tuple[bool, str]:
        """Whether an off-box client may reach `/mcp`, and which tier decided.

        Instance-wide switch. Same precedence as `_resolve_bool_flag` — the
        Settings row wins in BOTH directions, then `MCP_EXTERNAL_ACCESS` as an
        OPT-IN, then default OFF — but it also names the tier in effect
        (`settings` | `environment` | `default`), because the Settings page has
        to say which one an operator is looking at. Agents are never affected:
        the MCP server classifies them on-box before it asks.

        The backend is the sole resolver; the MCP server reads the verdict from
        `GET /api/internal/mcp-external-access` and never reads the env var
        itself. Fail-open on a settings-read error, like `_resolve_bool_flag`,
        which here means falling to env/default (default OFF).
        """
        try:
            stored = self.get_setting(MCP_EXTERNAL_ACCESS_KEY)
        except Exception:
            stored = None
        if stored is not None:
            return str(stored).lower() in ("true", "1", "yes"), "settings"
        env_val = os.getenv(MCP_EXTERNAL_ACCESS_ENV, "").strip().lower()
        if env_val in ("true", "1", "yes"):
            return True, "environment"
        return False, "default"

    # =========================================================================
    # Install provenance + advertised-URL posture (#2380)
    # =========================================================================

    def get_install_source(self) -> str:
        """How this instance was installed — the recorded value, or `unknown`.

        Reads the row `database._record_install_source` wrote at boot. The env
        var is deliberately NOT a fallback here: provenance is a recorded fact,
        and an env-var read leg would make it re-assertable at any time by
        anyone who can edit `.env`, which is exactly the property that lets the
        marketplace gate be self-granted.

        Fail-open to `unknown` (never toward a marketplace value) on a missing
        row, an unrecognised value, or a settings-read failure — this feeds
        `GET /api/settings/feature-flags`, where a raise would 500 the endpoint
        and zero EVERY flag in the frontend store (`_resolve_bool_flag`'s
        rationale). An `unknown` verdict hides the guide; that is the safe
        direction, since showing a hardening prompt on a correctly-configured
        managed instance is the failure this whole feature is shaped to avoid.

        Uncached, matching `_resolve_bool_flag`: the backend runs `--workers 2`
        and one SQLite read per call is negligible.
        """
        from config import INSTALL_SOURCE_SETTING_KEY, INSTALL_SOURCE_UNKNOWN, INSTALL_SOURCE_VALUES

        try:
            recorded = self.get_setting(INSTALL_SOURCE_SETTING_KEY)
        except Exception:
            return INSTALL_SOURCE_UNKNOWN
        if not recorded:
            return INSTALL_SOURCE_UNKNOWN
        value = str(recorded).strip().lower()
        return value if value in INSTALL_SOURCE_VALUES else INSTALL_SOURCE_UNKNOWN

    def is_marketplace_install(self) -> bool:
        """Whether provenance is a marketplace channel — the guide's one gate.

        Resolved here rather than in the browser so the frontend holds no second
        copy of which sources count as a marketplace (the ent#386 rule); the
        flag surface ships this boolean beside the raw value.
        """
        from config import MARKETPLACE_INSTALL_SOURCES

        return self.get_install_source() in MARKETPLACE_INSTALL_SOURCES

    def is_hardening_guide_eligible(self) -> bool:
        """Whether the first-run hardening guide should be offered here (#2380).

        A SEPARATE question from `is_marketplace_install`, not a rename of it.
        The guide's subject is "you are on a public cloud VM reachable at a bare
        IP with no domain" — true of a marketplace image AND of a droplet
        installed by following the DigitalOcean deploy doc, which records
        `do-script`. `marketplace_install` keeps answering only what it says.

        Still resolved server-side, so the browser holds no second copy of which
        provenances qualify (the ent#386 rule), and still gated on PROVENANCE
        rather than TLS state: the managed fleet has no domain and no HTTPS
        flag, so a posture-based gate would fire on every paying client forever.
        """
        from config import HARDENING_GUIDE_INSTALL_SOURCES

        return self.get_install_source() in HARDENING_GUIDE_INSTALL_SOURCES

    def is_public_url_reached(self) -> bool:
        """Has the saved public URL ever actually served a request? (#2691)

        The companion to `get_install_tls_posture`, and deliberately a different
        KIND of statement. The posture describes what this instance advertises —
        a string an admin typed, which nothing verifies. This describes something
        that was observed: the web server in front asked whether it could obtain
        a certificate for that exact name, which only happens when a real request
        for it arrives here.

        So the first-run step can say "saved" the moment it is saved, and claim
        the domain is actually serving only once this is true. A domain typed
        with a typo, or one whose DNS record was never created, never flips it.

        The row records WHICH host was reached (`<iso>|<host>`), and this
        compares it to the host configured right now. That comparison, rather
        than clearing the row on save, is what makes a stale row harmless: a
        restored backup, a direct edit or a writer that never learned to clear
        leaves a row describing a name that no longer matches, and it reads as
        not-reached instead of showing a tick over a domain nobody has visited.

        Guarded like the posture read, and for the same reason: this feeds
        `/api/settings/feature-flags`, where a raise zeroes every flag. Boolean
        rather than the timestamp — that surface reaches every authenticated
        principal, and the answer to "is my setup finished" is a yes or a no.
        """
        try:
            from urllib.parse import urlsplit

            from utils.url_validation import canonical_host

            stamped = (db.get_setting_value(PUBLIC_URL_REACHED_KEY, "") or "").strip()
            if not stamped:
                return False
            reached_host = stamped.rsplit("|", 1)[-1].strip().lower()
            configured = canonical_host(urlsplit(self.get_public_chat_url() or "").hostname or "")
            return bool(configured) and reached_host == configured
        except Exception:
            return False

    def get_install_tls_posture(self) -> str:
        """What this instance ADVERTISES itself as reachable at (#2380).

        Returns one of `unconfigured` / `http` / `https-ip` / `https-domain`.

        Named for what it actually knows. Nothing here probes a socket or reads
        a certificate — the backend serves plain HTTP and TLS is terminated
        outside it (HOST-010), so no in-process check can observe the real
        posture. This derives from the URL the instance is configured to hand
        out (`public_chat_url`, else the baked `FRONTEND_URL`), and the guide's
        copy must say "advertises" rather than assert a verified certificate.
        That constraint is the AC — never claim `secure` on evidence not held.

        `https-ip` vs `https-domain` is the distinction that matters to the
        guide: an IP certificate is a real, browser-trusted cert, but it renews
        on a ~6-day Let's Encrypt short-lived profile and the address is
        unmemorable. It is a working posture to be upgraded, not a broken one.

        Derived rather than returning the URL itself because the URL lives
        behind an admin-only settings read, and this reaches every authenticated
        principal on the flag surface.

        Resolves through `get_public_chat_url()` — the CANONICAL resolver, which
        is row → `PUBLIC_CHAT_URL` env — rather than reading the row directly.
        Reading the row alone invented a third resolution order and diverged from
        every other consumer (public links, Telegram/WhatsApp/VoIP webhooks): a
        droplet provisioned with `PUBLIC_CHAT_URL` in `.env` and no row would
        resolve its domain everywhere else while this function reported `http`,
        nagging forever on an instance that already has a name.

        `FRONTEND_URL` remains a last resort beneath both, since it is the other
        address an image builder plausibly bakes and this must not report
        `unconfigured` when the instance clearly knows its own address.

        Everything is inside the guard, imports included: this feeds
        `/api/settings/feature-flags`, where a raise zeroes every flag.
        """
        # trinity-enterprise#1537: an instance that answers somewhere else now (a
        # private one, only on its owner's tailnet) is described by that address,
        # so the guide never advises about an address that is closed. What the
        # registered resolver last knew, without asking; never raises.
        try:
            from services import instance_address

            answering = instance_address.known_address()
        except Exception:
            answering = None
        if answering:
            return classify_advertised_url(answering)
        configured = ""
        try:
            configured = (self.get_public_chat_url() or "").strip()
        except Exception:
            configured = ""
        if not configured:
            # Separately guarded, deliberately: a DB blip must not also discard
            # what the environment already told us. Folding the two into one try
            # made a failing settings read skip the env leg entirely and report
            # `unconfigured` on an instance whose address was never in doubt.
            try:
                from config import FRONTEND_URL

                configured = (FRONTEND_URL or "").strip()
            except Exception:
                configured = ""
        return classify_advertised_url(configured)

    # =========================================================================
    # Workspace / portal session policy (ent#375)
    # =========================================================================

    def get_portal_session_policy(self) -> tuple:
        """`(idle_seconds, absolute_seconds)` for the sliding Workspace session.

        OSS owns the mechanism and these safe defaults; the entitled Settings
        panel owns the *setter* that writes the overrides — the core-primitive +
        enterprise-knob split `users.suspended_at` uses (#995). A community
        install slides on the defaults, it just cannot retune them.

        NO env leg, deliberately. `_resolve_bool_flag` has one because those
        flags predate their Settings surface; these keys are new, and an env leg
        would let a stale variable override a row an operator actually set — the
        #1638 "two sources for one policy" trap.

        Clamped on READ, not only on write. The entitled setter validates, but a
        direct DB write or a future default regression must not be able to mint a
        session that outlives its own cap. Read-side clamping is what makes
        `idle <= absolute` hold regardless of who wrote the row (#506
        clamp-on-use).

        Fail-safe: any read failure returns the code defaults rather than
        raising. This runs on the auth path — an exception here would 500 every
        Workspace request instead of degrading to the shipped policy.
        """
        from config import (
            PORTAL_SESSION_ABSOLUTE_DAYS_DEFAULT,
            PORTAL_SESSION_IDLE_DAYS_DEFAULT,
            PORTAL_SESSION_MAX_ABSOLUTE_DAYS,
            PORTAL_SESSION_MIN_IDLE_MINUTES,
        )

        def _read(key: str, default_days: float) -> float:
            try:
                raw = self.get_setting(key)
            except Exception:
                return float(default_days)
            if raw is None:
                return float(default_days)
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return float(default_days)
            return val if val > 0 else float(default_days)

        idle_s = int(_read("portal_session_idle_days", PORTAL_SESSION_IDLE_DAYS_DEFAULT) * 86400)
        abs_s = int(_read("portal_session_absolute_days", PORTAL_SESSION_ABSOLUTE_DAYS_DEFAULT) * 86400)

        # Floors/ceilings first, then the ordering invariant. A cap shorter than
        # the idle window would kill every session at the cap while the idle
        # window claimed otherwise.
        idle_s = max(idle_s, PORTAL_SESSION_MIN_IDLE_MINUTES * 60)
        abs_s = min(abs_s, PORTAL_SESSION_MAX_ABSOLUTE_DAYS * 86400)
        abs_s = max(abs_s, idle_s)
        return idle_s, abs_s

    # =========================================================================
    # GitHub Templates (TMPL-001)
    # =========================================================================

    def get_github_templates(self) -> Optional[List[dict]]:
        """
        Get admin-configured GitHub templates from system_settings.

        Returns:
            list[dict] - configured templates (may be empty list)
            None - no configuration (use hardcoded defaults)
        """
        raw = self.get_setting('github_templates')
        if raw is None:
            return None
        try:
            templates = json.loads(raw)
            if not isinstance(templates, list):
                return None
            return templates
        except (json.JSONDecodeError, TypeError):
            return None

    def set_github_templates(self, templates: List[dict]) -> None:
        """Save GitHub templates configuration to system_settings."""
        db.set_setting('github_templates', json.dumps(templates))

    def delete_github_templates(self) -> bool:
        """Delete GitHub templates configuration (revert to defaults)."""
        return db.delete_setting('github_templates')

    # =========================================================================
    # Remote Template Registry (TMPL-002, trinity-enterprise#14)
    # =========================================================================
    #
    # Four keys, all four blocked on the generic `PUT /api/settings/{key}` via
    # TEMPLATE_REGISTRY_KEYS: `url` because the SSRF gate would otherwise be one
    # unvalidated PUT away from bypass, `enabled` because it is a security
    # control, and `generation`/`lkg` because they ARE the cache — writing them
    # directly is cache poisoning with extra steps.

    def get_template_registry_url(self) -> str:
        """Effective registry URL: admin override row, else the config default.

        No cache. `--workers 2` (the #506 rationale) — one SQLite read per
        catalog assembly is negligible next to the HTTP fetch it gates, and a
        cached URL is exactly how one worker keeps fetching a repointed
        registry's old address.
        """
        from config import TEMPLATE_REGISTRY_URL

        stored = self.get_setting(TEMPLATE_REGISTRY_URL_KEY)
        if stored and str(stored).strip():
            return str(stored).strip()
        return TEMPLATE_REGISTRY_URL

    def is_template_registry_enabled(self) -> bool:
        """Composed switch: the config hard kill switch AND the admin toggle.

        Deliberately NOT `_resolve_bool_flag` — see the config.py comment. That
        helper treats its env var as opt-in only, so `default=True` would make
        `TEMPLATE_REGISTRY_ENABLED=false` inert (#1039 class). Here the hard
        switch is evaluated FIRST and no stored row can override it.

        Fail-open on a settings-read failure (the #506 `clamp_to_ceiling`
        discipline): the toggle defaults to on, so a transient DB error must not
        silently disable a working registry — and the fetch itself is fenced.
        """
        from config import TEMPLATE_REGISTRY_ENABLED

        if not TEMPLATE_REGISTRY_ENABLED:
            return False
        try:
            stored = self.get_setting(TEMPLATE_REGISTRY_ENABLED_KEY)
        except Exception:
            stored = None
        if stored is None:
            return True
        return str(stored).strip().lower() in ("1", "true", "yes", "on")

    def is_template_registry_hard_disabled(self) -> bool:
        """True when config alone has switched the registry off, so the panel
        can render the toggle as inert instead of pretending it works
        (the `TelemetrySharingPanel` `hard_disabled` shape)."""
        from config import TEMPLATE_REGISTRY_ENABLED

        return not TEMPLATE_REGISTRY_ENABLED

    def get_template_registry_generation(self) -> int:
        """Monotonic counter bumped on every registry settings write.

        This is the cross-worker cache invalidation primitive. A per-process
        `invalidate_registry_cache()` clears only the calling worker, so under
        `--workers 2` an admin who repoints the registry sees the change apply
        on roughly half their page loads — a nondeterministic setting, which is
        worse than a slow one. A cached entry stamped with a stale generation is
        discarded on read.

        Mandatory, not nice-to-have, once the registry TTL is an hour: the two
        decisions are coupled and must not be split. Fail-open to 0 — an
        unreadable counter must not disable the cache.
        """
        try:
            raw = self.get_setting(TEMPLATE_REGISTRY_GENERATION_KEY)
            return int(raw) if raw is not None else 0
        except Exception:  # noqa: BLE001 — unreadable counter must not disable the cache
            return 0

    def bump_template_registry_generation(self) -> int:
        """Invalidate every worker's registry cache. Called on every write."""
        nxt = self.get_template_registry_generation() + 1
        db.set_setting(TEMPLATE_REGISTRY_GENERATION_KEY, str(nxt))
        return nxt

    def set_template_registry_config(
        self, *, url: Optional[str] = None, enabled: Optional[bool] = None
    ) -> None:
        """Partial update. An omitted field is left untouched (the
        `/api/settings/skills-library` shape). Always bumps the generation."""
        if url is not None:
            db.set_setting(TEMPLATE_REGISTRY_URL_KEY, url)
        if enabled is not None:
            db.set_setting(
                TEMPLATE_REGISTRY_ENABLED_KEY, "true" if enabled else "false"
            )
        self.bump_template_registry_generation()

    def delete_template_registry_config(self) -> bool:
        """Reset to the config defaults.

        Also drops the durable last-known-good: it was captured under the
        overridden URL, and serving it after a reset would attribute one
        registry's catalog to another.
        """
        removed_url = db.delete_setting(TEMPLATE_REGISTRY_URL_KEY)
        removed_enabled = db.delete_setting(TEMPLATE_REGISTRY_ENABLED_KEY)
        db.delete_setting(TEMPLATE_REGISTRY_LKG_KEY)
        self.bump_template_registry_generation()
        return bool(removed_url or removed_enabled)

    def get_template_registry_lkg(self) -> Optional[dict]:
        """Durable last-known-good parse, or None.

        Never raises: a corrupt row is indistinguishable from no row, which is
        the correct degradation — the caller falls back to the bundled floor.
        """
        raw = None
        try:
            raw = self.get_setting(TEMPLATE_REGISTRY_LKG_KEY)
            if raw is None:
                return None
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            logger.warning(
                "[template-registry] stored last-known-good is unreadable; ignoring it"
            )
            return None

    def set_template_registry_lkg(self, payload: dict) -> None:
        """Persist the sanitized PARSED registry (never the raw YAML).

        Storing raw YAML would mean re-parsing an untrusted document out of our
        own database on a path where the network guards no longer apply.
        """
        db.set_setting(TEMPLATE_REGISTRY_LKG_KEY, json.dumps(payload))

    def get_platform_default_model(self, runtime: Optional[str] = None) -> Optional[str]:
        """
        Return the platform-wide default model for ``runtime`` (#831, lilu#652).

        Resolution: system_settings.platform_default_model → PLATFORM_DEFAULT_MODEL_VALUE.
        Result is cached for 60 s to avoid per-turn SQLite reads during burst drain.

        ``runtime="opencode"`` resolves ``platform_default_model_opencode``
        instead, and returns ``None`` when it is unset (never the Claude
        default, which OpenCode cannot run). Uncached, so an operator's write
        applies on the next turn with no invalidation hook.
        """
        if runtime == "opencode":
            value = self.get_setting(PLATFORM_DEFAULT_MODEL_OPENCODE_KEY, None)
            return (value or "").strip() or None
        global _platform_model_cache, _platform_model_cache_ts
        now = time.monotonic()
        if _platform_model_cache is not None and (now - _platform_model_cache_ts) < _PLATFORM_MODEL_CACHE_TTL:
            return _platform_model_cache
        global _platform_model_saved_cache
        row = self.get_setting(PLATFORM_DEFAULT_MODEL_KEY, None)
        _platform_model_saved_cache = bool(row)
        _platform_model_cache = row or PLATFORM_DEFAULT_MODEL_VALUE
        _platform_model_cache_ts = now
        return _platform_model_cache

    def platform_default_model_is_saved(self) -> bool:
        """True when an admin saved a ``platform_default_model`` row (#4757).

        The resolver's old-CLI step-down applies only when this is False: a
        saved default is used as saved, exactly as before #4757.
        """
        self.get_platform_default_model()  # refreshes the flag with the value
        return _platform_model_saved_cache

    def resolve_ops_setting(self, key: str):
        """`(value, source)` for one ops setting — the whole chain, once.

        `system_settings` row -> environment variable (for the keys listed in
        `config.ENV_BACKED_OPS_KEYS` only) -> code default. Every surface that
        reports WHERE a value came from (`GET /api/settings/retention`, the
        boot log, the definitions `policy` block) resolves through this rather
        than re-deriving the chain, because a reader that skips a tier reports
        a precedence the platform does not actually have (trinity-enterprise#478).

        `source` is one of `db-row`, `env`, `default`.
        """
        row = self.get_setting(key, None)
        if row is not None and row != "":
            return (row, "db-row")
        env_value = config.env_ops_value(key)
        if env_value is not None:
            return (env_value, "env")
        return (OPS_SETTINGS_DEFAULTS.get(key, ""), "default")

    def get_ops_setting(self, key: str, as_type: type = str):
        """
        Get an ops setting with type conversion.

        Resolves row -> env (env-backed keys only) -> OPS_SETTINGS_DEFAULTS
        through `resolve_ops_setting`, so the env tier minted for ent#478's
        knobs is honoured by every existing caller without each one growing its
        own chain.
        """
        value, _source = self.resolve_ops_setting(key)
        if value == "":
            value = OPS_SETTINGS_DEFAULTS.get(key, "")

        if as_type == int:
            return int(value)
        elif as_type == float:
            return float(value)
        elif as_type == bool:
            return str(value).lower() in ("true", "1", "yes")
        return value


# Singleton instance
settings_service = SettingsService()


# Convenience functions for backward compatibility
def get_anthropic_api_key() -> str:
    """Get Anthropic API key from settings, fallback to env var."""
    return settings_service.get_anthropic_api_key()


def get_opencode_provider_env() -> dict:
    """Container env for a `runtime == opencode` agent's platform provider tier.

    Only non-empty values: an unset setting must not plant an empty
    `OPENROUTER_API_KEY` that a turn would read as "configured".
    """
    env = {}
    key = settings_service.get_openrouter_api_key()
    if key:
        env['OPENROUTER_API_KEY'] = key
    base_url = settings_service.get_opencode_default_provider_base_url()
    if base_url:
        env['OPENCODE_DEFAULT_PROVIDER_BASE_URL'] = base_url
    return env


#: Every env key `get_opencode_provider_env` may emit — the set a recreate
#: clears before re-deriving, so a removed setting stops applying.
OPENCODE_PROVIDER_ENV_KEYS = ('OPENROUTER_API_KEY', 'OPENCODE_DEFAULT_PROVIDER_BASE_URL')


def apply_opencode_provider_env(env_vars: dict, runtime, agent_name=None) -> None:
    """Re-derive the platform provider tier into ``env_vars`` — OpenCode only.

    The single writer for create (``crud._build_base_env``) and both rebuild
    paths in ``lifecycle``, mirroring how ``ANTHROPIC_API_KEY`` follows the
    platform setting. Any other runtime returns WITHOUT touching
    ``env_vars``: a Claude agent's container env is byte-identical with or
    without this feature, and must not grow a second provider's key.

    trinity-enterprise#1385: also the agent owner's own provider address
    (``agent_opencode_provider_service``), the only place an OpenCode agent's
    provider address comes from, since its ``.env`` cannot set one.
    ``agent_name`` defaults to the env's ``AGENT_NAME``.
    """
    if (runtime or '').strip().lower() != 'opencode':
        return
    # trinity-enterprise#1350: an agent on the managed model source has one
    # payer; the seam owns these names there (blanked / removed), so the
    # instance provider is not written back over them.
    from services import model_source_provider
    if model_source_provider.has_leftover(env_vars):
        return
    for key in OPENCODE_PROVIDER_ENV_KEYS:
        env_vars.pop(key, None)
    env_vars.update(get_opencode_provider_env())
    # Lazy: the service imports `database`, which harnesses that load this
    # module beside a stand-in may not provide.
    from services import agent_opencode_provider_service
    agent_opencode_provider_service.apply_container_env(
        env_vars, agent_name or env_vars.get('AGENT_NAME'))


def apply_gemini_api_key_env(env_vars: dict, runtime) -> None:
    """Give a Gemini agent the platform Gemini key, as ``GEMINI_API_KEY`` (the
    name the Gemini CLI reads). The single writer for create
    (``crud._apply_gemini_and_otel_env``) and the rebuild of an agent with no
    container left (``lifecycle._apply_persisted_auth_env``, #5118): that
    rebuild has no old container to take the key from. Any other runtime
    returns without touching ``env_vars``; with no key configured nothing is
    written, and an agent with the key in its own ``.env`` still runs."""
    if (runtime or '').strip().lower() not in ('gemini-cli', 'gemini'):
        return
    key = get_gemini_api_key()
    if key:
        env_vars['GEMINI_API_KEY'] = key
    else:
        logger.warning("Gemini runtime selected but no Gemini key configured (Settings or GEMINI_API_KEY/GOOGLE_API_KEY)")


def get_github_pat() -> str:
    """Get GitHub PAT from settings, fallback to env var."""
    return settings_service.get_github_pat()


def get_github_pat_for_agent(agent_name: str) -> str:
    """Resolve a GitHub PAT for an agent: per-agent PAT → global.

    This is the **2-tier** ladder used by the recreate/restart env-rebuild path
    (services/agent_service/lifecycle.py, helpers.check_github_pat_env_matches).
    It deliberately does NOT consult the per-user tier (ent#162): re-deriving a
    live per-user PAT here would make ``check_github_pat_env_matches`` reactive,
    so adding/rotating a personal PAT in Settings would force-recreate the
    owner's running agents and kill in-flight work. The per-user tier is a
    create-time input only — see ``resolve_github_pat`` below.

    Relocated from ``routers/git.py`` so services stop importing a router
    (Invariant #1); ``routers/git.py`` re-exports it for backward compatibility.
    """
    agent_pat = db.get_agent_github_pat(agent_name)
    if agent_pat:
        return agent_pat
    return get_github_pat()


def resolve_github_pat(agent_name: Optional[str] = None,
                       owner_id: Optional[int] = None) -> tuple:
    """Resolve a GitHub PAT with tier provenance, for the agent-CREATE path (ent#162).

    Returns ``(pat, tier)`` where ``tier`` is one of:
      - ``"per_agent"`` — the agent already has its own PAT (explicit override)
      - ``"per_user"``  — the owner's personal PAT, read **live** by ``owner_id``
      - ``"global"``    — the admin-set / env global PAT
      - ``"none"``      — nothing configured (``pat`` is ``""``)

    The tier is what the create path keys its persist decision on: persist the
    resolved value as the agent's #347 per-agent PAT for ``per_agent``/``per_user``,
    but **NEVER** for ``global``. A global-fallback agent must keep
    ``github_pat_encrypted`` NULL so ``github_pat_propagation_service`` continues
    to reach it on admin global-PAT rotation (ent#162 Decision 2).

    ``owner_id`` is the agent owner's user id — resolution keys on ownership only,
    never on a calling/sharing user, so a sharee can never inject their PAT as the
    agent's git identity.
    """
    if agent_name:
        agent_pat = db.get_agent_github_pat(agent_name)
        if agent_pat:
            return agent_pat, "per_agent"
    if owner_id is not None:
        user_pat = db.get_user_github_pat(owner_id)
        if user_pat:
            return user_pat, "per_user"
    global_pat = get_github_pat()
    if global_pat:
        return global_pat, "global"
    return "", "none"


def resolve_github_pat_candidates(agent_name: Optional[str] = None,
                                  owner_id: Optional[int] = None) -> list:
    """Every configured GitHub PAT tier, in ``resolve_github_pat``'s order (#3725).

    Returns ``[(pat, tier), ...]`` — only tiers that hold a token, and each
    token VALUE once (a per-user token equal to the global one is the same
    credential and would get the same answer from GitHub, so the later tier is
    dropped). The credential-free path is not an entry: an empty list means
    "no token anywhere", and the caller owns what it does next.

    This is the ladder the create path walks when the preferred tier cannot
    read a template — a stale saved token must not mask a platform token that
    can. ``resolve_github_pat`` stays the single-answer resolver; its first
    answer is always this list's first entry.
    """
    candidates = []
    if agent_name:
        candidates.append((db.get_agent_github_pat(agent_name), "per_agent"))
    if owner_id is not None:
        candidates.append((db.get_user_github_pat(owner_id), "per_user"))
    candidates.append((get_github_pat(), "global"))
    seen = set()
    ladder = []
    for pat, tier in candidates:
        if pat and pat not in seen:
            seen.add(pat)
            ladder.append((pat, tier))
    return ladder


async def resolve_github_token(repo: str,
                               agent_name: Optional[str] = None,
                               owner_id: Optional[int] = None,
                               permissions: Optional[dict] = None) -> tuple:
    """Resolve a GitHub credential for ONE operation on ``repo`` (trinity-enterprise#1277).

    Returns ``(token, tier, expires_at)``. Order: per-agent PAT, per-user PAT,
    the registered repo-token provider (tier ``"app"``), platform PAT. PAT
    tiers carry ``expires_at`` None.

    An ``"app"`` token expires within the hour. Use it for the operation at
    hand; never persist it or put it in a container environment. That is why
    this is separate from ``resolve_github_pat``, whose answer the create path
    bakes into the container.

    Raises ``github_token_provider.GithubTokenUnavailable`` when the provider
    covers ``repo`` and cannot produce a token. The platform PAT is not used
    as a fallback in that case.

    Caller contract: this function does NO per-caller authorization. The call
    site must already have established that the caller may act on ``repo``.
    ``permissions`` is handed to the provider as given, unvalidated.
    """
    from services import github_token_provider

    pat, tier = resolve_github_pat(agent_name=agent_name, owner_id=owner_id)
    if tier in ("per_agent", "per_user"):
        return pat, tier, None
    scoped = await github_token_provider.token_for_repo(repo, permissions)
    if scoped:
        return scoped.token, "app", scoped.expires_at
    return pat, tier, None


def get_google_api_key() -> str:
    """Get Google API key from settings, fallback to env var."""
    return settings_service.get_google_api_key()


def get_gemini_api_key() -> str:
    """Platform Gemini key, resolved per call (ent#582) — see the method."""
    return settings_service.get_gemini_api_key()


# Slack Integration Settings (SLACK-001)
def get_slack_client_id() -> str:
    """Get Slack Client ID from settings, fallback to env var."""
    return settings_service.get_slack_client_id()


def get_slack_client_secret() -> str:
    """Get Slack Client Secret from settings, fallback to env var."""
    return settings_service.get_slack_client_secret()


def get_slack_signing_secret() -> str:
    """Get Slack Signing Secret from settings, fallback to env var."""
    return settings_service.get_slack_signing_secret()


def get_public_chat_url() -> str:
    """Get Public Chat URL from settings, fallback to env var."""
    return settings_service.get_public_chat_url()


def get_slack_transport_mode() -> str:
    """Get Slack transport mode: 'socket' or 'webhook'."""
    return settings_service.get_slack_transport_mode()


def get_slack_app_token() -> str:
    """Get Slack App-Level Token for Socket Mode."""
    return settings_service.get_slack_app_token()


# --- Credential-bearing settings (ent#435) ---------------------------------

def set_secret_setting(key: str, value: str) -> None:
    """Persist a credential-bearing setting AES-256-GCM encrypted."""
    settings_service.set_secret_setting(key, value)


def clear_secret_setting(key: str) -> bool:
    """Remove a credential-bearing setting (encrypted + any legacy row)."""
    return settings_service.clear_secret_setting(key)


def get_stored_secret_setting(key: str) -> str:
    """A credential-bearing setting's decrypted value from the DB, '' if absent. No env leg.

    Only for keys in ``SECRET_SETTING_KEYS``: the read lazily migrates a legacy
    cleartext row to ``<key>_encrypted``, which must never happen to an ordinary
    setting.
    """
    from services.secret_settings import SECRET_SETTING_KEYS

    if key not in SECRET_SETTING_KEYS:
        raise ValueError(f"{key!r} is not a credential-bearing setting")
    return settings_service._stored_secret_setting(key)


def has_secret_setting(key: str) -> bool:
    """Whether a credential-bearing setting is configured in the DB."""
    return settings_service.has_secret_setting(key)


def normalize_public_url(url: str) -> str:
    """Trim whitespace and a trailing `/`, and drop a trailing dot from the host
    (#3881). `host.example.com.` is the same name, but its TLS certificate is
    for `host.example.com`, so Telegram (and any strict client) refuses it."""
    from urllib.parse import urlsplit, urlunsplit

    url = (url or "").strip().rstrip("/")
    try:
        parts = urlsplit(url)
    except ValueError:
        # A malformed authority (`https://[::1`). Hand the input through: on the
        # save path this runs before `classify_advertised_url`, which answers
        # 422 for it, so raising here would turn that refusal into a 500.
        return url
    if not (parts.hostname or "").endswith("."):
        return url
    userinfo, at, hostport = parts.netloc.rpartition("@")
    host, colon, port = hostport.rpartition(":")
    if not (colon and port.isdigit()):
        host, colon, port = hostport, "", ""
    netloc = f"{userinfo}{at}{host.rstrip('.')}{colon}{port}"
    return urlunsplit(parts._replace(netloc=netloc)).rstrip("/")


def classify_advertised_url(url: str) -> str:
    """Pure classifier behind `get_install_tls_posture` (#2380).

    Split out with no DB or settings dependency so the URL grammar can be tested
    directly — the interesting cases are all parsing (bracketed IPv6, a port, a
    trailing dot, `localhost`), and routing each through a settings read to
    exercise them would test the wrong thing.

    Fails toward `unconfigured` on anything unparseable rather than guessing:
    every other verdict is a claim about how the instance is reached, and an
    unparseable URL supports none of them.
    """
    import ipaddress
    from urllib.parse import urlsplit

    if not url:
        return "unconfigured"
    try:
        # No schemeless-input handling on purpose. A bare `example.com` yields no
        # scheme, and without one there is no claim to make about how the
        # instance is reached — every posture but `unconfigured` asserts
        # something about transport. Coercing a missing scheme to `https` would
        # manufacture exactly the confidence this function exists to withhold.
        parts = urlsplit(url)
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").strip().rstrip(".")
    except Exception:
        return "unconfigured"
    if not host:
        return "unconfigured"
    if scheme not in ("http", "https"):
        return "unconfigured"
    if scheme == "http":
        return "http"
    try:
        # `hostname` already strips the brackets from an IPv6 authority.
        ipaddress.ip_address(host)
        return "https-ip"
    except ValueError:
        return "https-domain"


def get_install_source() -> str:
    """Recorded install provenance, or `unknown` (#2380)."""
    return settings_service.get_install_source()


def is_marketplace_install() -> bool:
    """Whether this install came from a marketplace channel (#2380)."""
    return settings_service.is_marketplace_install()


def get_install_tls_posture() -> str:
    """What URL posture this instance advertises (#2380)."""
    return settings_service.get_install_tls_posture()


def is_session_tab_enabled() -> bool:
    """Session tab feature flag (Phase 1.6 of SESSION_TAB_2026-04)."""
    return settings_service.is_session_tab_enabled()


# Brain Orb flags (trinity-enterprise#85) — the (setting_key, env_var) registry
# shared by the resolvers above and the dedicated admin routes in
# routers/settings.py (GET/PUT /api/settings/brain-orb). Field names match the
# BrainOrbSettingsUpdate model.
BRAIN_ORB_FLAGS = {
    "enabled": ("brain_orb_enabled", "BRAIN_ORB_ENABLED"),
    "voice_enabled": ("brain_orb_voice_enabled", "BRAIN_ORB_VOICE_ENABLED"),
    "write_enabled": ("brain_orb_write_enabled", "BRAIN_ORB_WRITE_ENABLED"),
}


def is_brain_orb_enabled() -> bool:
    """Brain Orb base platform flag — runtime-resolved (#85)."""
    return settings_service.is_brain_orb_enabled()


def is_brain_orb_voice_enabled() -> bool:
    """Brain Orb voice tile flag — runtime-resolved (#85)."""
    return settings_service.is_brain_orb_voice_enabled()


def is_brain_orb_write_enabled() -> bool:
    """Brain Orb KB-write kill-switch — runtime-resolved (#85)."""
    return settings_service.is_brain_orb_write_enabled()


def is_mcp_external_access_enabled() -> Tuple[bool, str]:
    """External MCP access — `(enabled, source)` (trinity-enterprise#1101)."""
    return settings_service.is_mcp_external_access_enabled()


def get_mcp_external_access_env_value() -> Optional[str]:
    """The raw `MCP_EXTERNAL_ACCESS` value, or None when unset — so the
    Settings page can say an environment value exists even where the Settings
    row overrides it."""
    return os.getenv(MCP_EXTERNAL_ACCESS_ENV)


def parse_mcp_external_access_mark(raw: Optional[str]) -> Optional[dict]:
    """The mark as a dict, or None: no mark, or one that does not parse (ent#1421)."""
    try:
        mark = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return mark if isinstance(mark, dict) else None


def mcp_external_access_mark_feature(mark: Optional[dict], *roles: str) -> Optional[str]:
    """The feature named under the first of `roles` the mark carries, or None."""
    for role in roles:
        value = (mark or {}).get(role)
        if isinstance(value, str) and value:
            return value
    return None


def update_mcp_external_access(decide):
    """The switch and its mark, read, decided and written as ONE serialized
    step (trinity-enterprise#1421): `decide({key: value or None})` returns the
    writes. Every writer of either key goes through here (the typed PUT and
    Clear below, and a feature that follows the switch), so no reader or write
    can land between a mark and the switch it describes, in any worker."""
    return db.update_settings_together(
        (MCP_EXTERNAL_ACCESS_KEY, MCP_EXTERNAL_ACCESS_SET_BY_KEY), decide)


def _mcp_external_access_mark_after(mark: Optional[dict], role: str, feature: str) -> str:
    # The role changes; what the feature keeps beside it (a hold, a fence time) stays.
    kept = {k: v for k, v in (mark or {}).items() if k not in MCP_EXTERNAL_ACCESS_ROLES}
    return json.dumps({**kept, role: feature})


# trinity-enterprise#1421: a feature that follows the switch may need to read
# its own source first, so an admin's typed write lands on a mark that says
# what the feature would have done (a close this instance started that
# finished while nobody was looking). Each reader is an async callable taking
# the admin whose write it runs before (the actor of any change it makes); it
# decides itself whether to read at all, and takes the same serialized step
# as everyone else. Bounded and best-effort: a reader that fails or is slow
# never blocks the admin's write.
MCP_EXTERNAL_ACCESS_READ_TIMEOUT_SECONDS = 3.0
_mcp_external_access_readers: list = []


def register_mcp_external_access_reader(read) -> None:
    """Register `read(actor)` (async) to run before the admin's typed PUT and Clear."""
    if read not in _mcp_external_access_readers:
        _mcp_external_access_readers.append(read)


async def read_mcp_external_access_followers(actor=None) -> None:
    """Run every registered reader for `actor`'s write, each bounded. Never raises."""
    import asyncio

    for read in list(_mcp_external_access_readers):
        try:
            await asyncio.wait_for(read(actor), MCP_EXTERNAL_ACCESS_READ_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - the admin's write goes ahead
            logger.warning("external MCP access: a follower could not read its source first", exc_info=True)


def admin_set_mcp_external_access(enabled: bool) -> None:
    """The admin's typed PUT: the value is theirs. A feature that follows the
    switch (it set it, follows it, or was declined) keeps following it as
    `yielded`, so the admin's later Clear is still read as their choice."""
    def decide(current):
        writes = {MCP_EXTERNAL_ACCESS_KEY: "true" if enabled else "false"}
        mark = parse_mcp_external_access_mark(current[MCP_EXTERNAL_ACCESS_SET_BY_KEY])
        feature = mcp_external_access_mark_feature(mark, *MCP_EXTERNAL_ACCESS_ROLES)
        if feature:
            writes[MCP_EXTERNAL_ACCESS_SET_BY_KEY] = _mcp_external_access_mark_after(mark, "yielded", feature)
        return writes

    update_mcp_external_access(decide)


def admin_clear_mcp_external_access() -> bool:
    """The admin's typed Clear. True when a row was removed. Where a feature
    set or follows the switch, the Clear is the admin's choice that the
    feature must not undo (trinity-pm rulings b and dev-path): the mark becomes
    `declined`, which only the admin's own PUT ends."""
    removed = []

    def decide(current):
        writes = {}
        if current[MCP_EXTERNAL_ACCESS_KEY] is not None:
            writes[MCP_EXTERNAL_ACCESS_KEY] = None
            removed.append(True)
        mark = parse_mcp_external_access_mark(current[MCP_EXTERNAL_ACCESS_SET_BY_KEY])
        feature = mcp_external_access_mark_feature(mark, *MCP_EXTERNAL_ACCESS_FOLLOWING)
        if feature:
            writes[MCP_EXTERNAL_ACCESS_SET_BY_KEY] = json.dumps({"declined": feature})
        return writes

    update_mcp_external_access(decide)
    return bool(removed)


def get_ops_setting(key: str, as_type: type = str):
    """Get an ops setting with type conversion."""
    return settings_service.get_ops_setting(key, as_type)


# ============================================================================
# Agent Quota Settings (QUOTA-001)
# ============================================================================

# Per-role defaults for agent creation limits (0 = unlimited)
AGENT_QUOTA_DEFAULTS = {
    "max_agents_creator": "10",
    "max_agents_operator": "3",
    "max_agents_user": "1",
}

AGENT_QUOTA_DESCRIPTIONS = {
    "max_agents_creator": "Maximum agents a creator can own (0 = unlimited, default: 10)",
    "max_agents_operator": "Maximum agents an operator can own (0 = unlimited, default: 3)",
    "max_agents_user": "Maximum agents a regular user can own (0 = unlimited, default: 1)",
}

# trinity-enterprise#69 — ephemeral "ghost" agent limits. Separate from the
# durable per-role quota (burst parallelism is the use case; the durable quota
# would starve it). NO admin exemption — the spawner is usually an agent-scoped
# key that resolves to its owner (often an admin), and this quota exists to
# bound runaway spawning, not to police humans.
EPHEMERAL_AGENT_DEFAULTS = {
    "max_ephemeral_agents_per_owner": "5",
    "ephemeral_ttl_ceiling_seconds": "86400",  # 24h
}


def get_ephemeral_agent_quota() -> int:
    """Max live ephemeral agents per owner (0 = unlimited, default 5)."""
    value = settings_service.get_setting("max_ephemeral_agents_per_owner")
    if value is not None:
        try:
            return int(value)
        except (TypeError, ValueError):
            pass
    return int(EPHEMERAL_AGENT_DEFAULTS["max_ephemeral_agents_per_owner"])


def get_ephemeral_ttl_ceiling_seconds() -> int:
    """Hard TTL ceiling for ephemeral agents (default 24h).

    Every ghost gets ``ephemeral_expires_at`` stamped at creation — when the
    caller gives only ``max_executions``, the TTL defaults to this ceiling so
    no ghost is immortal. A requested TTL above the ceiling is a 400.
    """
    value = settings_service.get_setting("ephemeral_ttl_ceiling_seconds")
    if value is not None:
        try:
            ceiling = int(value)
            if ceiling > 0:
                return ceiling
        except (TypeError, ValueError):
            pass
    return int(EPHEMERAL_AGENT_DEFAULTS["ephemeral_ttl_ceiling_seconds"])


def get_agent_quota_for_role(role: str) -> int:
    """
    Get the agent creation quota for a given user role.

    Admin users are always exempt (returns 0 = unlimited).
    Other roles check max_agents_{role}, falling back to the legacy
    max_agents_per_user setting, then to role-specific defaults.

    Returns:
        int: Maximum agents allowed (0 = unlimited)
    """
    if role == "admin":
        return 0

    # Check per-role setting first
    role_key = f"max_agents_{role}"
    value = settings_service.get_setting(role_key)
    if value is not None:
        return int(value)

    # Fall back to legacy global setting
    legacy = settings_service.get_setting("max_agents_per_user")
    if legacy is not None:
        return int(legacy)

    # Fall back to role-specific default
    default = AGENT_QUOTA_DEFAULTS.get(role_key, "3")
    return int(default)


def get_agent_full_capabilities() -> bool:
    """
    Get system-wide agent full capabilities setting.

    When True: Agents run with Docker default capabilities (can apt-get install, etc.)
    When False: Agents run with restricted capabilities (more secure, but limited)

    Default: True (agents have full control of their container environment)
    """
    value = settings_service.get_setting('agent_full_capabilities', 'true')
    return str(value).lower() in ('true', '1', 'yes')


# ============================================================================
# Skills Library Settings
# ============================================================================

def get_skills_library_url() -> Optional[str]:
    """
    Get the skills library GitHub repository URL.

    Returns None if not configured (feature disabled).

    Example: "github.com/Abilityai/skills-library-41"
    """
    return settings_service.get_setting('skills_library_url')


def get_skills_library_branch() -> str:
    """
    Get the skills library branch to use.

    Default: "main"
    """
    return settings_service.get_setting('skills_library_branch', 'main')


# ---------------------------------------------------------------------------
# Library lifecycle automation (trinity-enterprise#236)
# ---------------------------------------------------------------------------
#
# All three default to the pre-#236 behavior (no scheduled sync, no fleet
# sweep), so a zero-config install is byte-identical to before. Resolved fresh
# on every read — the loop re-reads each cycle, which is what lets an admin
# change the interval or flip a flag without a backend restart, and matches the
# #506 "no per-process cache under --workers 2" discipline.

SKILLS_AUTO_SYNC_ENABLED_KEY = "skills_library_auto_sync_enabled"
SKILLS_AUTO_SYNC_INTERVAL_KEY = "skills_library_auto_sync_interval_seconds"
SKILLS_AUTO_REINJECT_ENABLED_KEY = "skills_library_auto_reinject_enabled"

SKILLS_AUTO_SYNC_INTERVAL_DEFAULT = 3600
# Floor is a real guard, not decoration: each cycle forks `git fetch` against
# GitHub for the whole install, so a 10-second interval is a self-inflicted
# rate-limit ban. Ceiling keeps "enabled" meaningful.
SKILLS_AUTO_SYNC_INTERVAL_MIN = 300
SKILLS_AUTO_SYNC_INTERVAL_MAX = 86400


def is_skills_auto_sync_enabled() -> bool:
    """Scheduled skills-library auto-sync flag (ent#236). Default OFF."""
    return settings_service._resolve_bool_flag(
        SKILLS_AUTO_SYNC_ENABLED_KEY, "SKILLS_LIBRARY_AUTO_SYNC_ENABLED", False
    )


def is_skills_auto_reinject_enabled() -> bool:
    """Fleet-wide re-inject-after-sync flag (ent#236). Default OFF."""
    return settings_service._resolve_bool_flag(
        SKILLS_AUTO_REINJECT_ENABLED_KEY, "SKILLS_LIBRARY_AUTO_REINJECT_ENABLED", False
    )


def get_skills_auto_sync_interval() -> int:
    """Auto-sync interval in seconds, clamped into [MIN, MAX] (ent#236).

    Read-side clamping (the #506 `clamp_to_ceiling` shape) so a stray value
    written straight to the DB — or by a future unvalidated path — cannot spin
    the loop into a tight fetch flood or park it past a day. Fail-safe on a bad
    row: fall back to the default rather than raising inside the loop.
    """
    raw = settings_service.get_setting(SKILLS_AUTO_SYNC_INTERVAL_KEY)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError, AttributeError):
        return SKILLS_AUTO_SYNC_INTERVAL_DEFAULT
    return max(
        SKILLS_AUTO_SYNC_INTERVAL_MIN, min(SKILLS_AUTO_SYNC_INTERVAL_MAX, value)
    )


# ============================================================================
# Agent Default Resources (RES-001)
# ============================================================================

AGENT_DEFAULT_CPU_KEY = "agent_default_cpu"
AGENT_DEFAULT_MEMORY_KEY = "agent_default_memory"
AGENT_DEFAULT_CPU = "2"
AGENT_DEFAULT_MEMORY = "4g"


def get_agent_default_resources() -> dict:
    """
    Get system-wide default CPU and memory for new agent containers.

    Returns dict with 'cpu' (number of processors, string) and 'memory' (e.g. '4g').
    These are used as fallback when no per-agent resource limits are configured.
    """
    cpu = db.get_setting_value(AGENT_DEFAULT_CPU_KEY, AGENT_DEFAULT_CPU)
    memory = db.get_setting_value(AGENT_DEFAULT_MEMORY_KEY, AGENT_DEFAULT_MEMORY)
    return {"cpu": cpu or AGENT_DEFAULT_CPU, "memory": memory or AGENT_DEFAULT_MEMORY}


# ============================================================================
# Max Parallel Tasks Ceiling (#506 — fleet-wide cap on per-agent concurrency)
# ============================================================================

MAX_PARALLEL_TASKS_CEILING_KEY = "max_parallel_tasks_ceiling"
MAX_PARALLEL_TASKS_CEILING_DEFAULT = 10
MAX_PARALLEL_TASKS_CEILING_MIN = 1
MAX_PARALLEL_TASKS_CEILING_MAX = 32


def get_max_parallel_tasks_ceiling() -> int:
    """Fleet-wide ceiling on any single agent's ``max_parallel_tasks`` (#506).

    An admin sets it (1–32); owners pick a per-agent value within it. Stored
    in the generic ``system_settings`` key/value store (no migration), so the
    value comes back as a string and is parsed to int. A garbage/absent value
    falls back to the code default, and an out-of-range integer is clamped into
    ``[MIN, MAX]`` — the defensive backstop for the dedicated range-validated
    PUT (so a stray store value can neither fail-close the fleet nor defeat the
    host cap).

    No per-process cache: the backend runs ``--workers 2``; a TTL cache would
    let a stale worker keep admitting above a just-lowered ceiling. Read-through
    every call — one cheap SQLite read, negligible next to the Redis ops already
    on the admit path, and the ceiling applies instantly across workers.
    """
    try:
        raw = settings_service.get_setting(MAX_PARALLEL_TASKS_CEILING_KEY)
    except Exception:
        # Fail-open on the admit hot path: a settings read failure (DB down /
        # unit-test stub) must never crash dispatch. Default ceiling applies.
        return MAX_PARALLEL_TASKS_CEILING_DEFAULT
    if raw is None:
        return MAX_PARALLEL_TASKS_CEILING_DEFAULT
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return MAX_PARALLEL_TASKS_CEILING_DEFAULT
    # #506 defense-in-depth: the dedicated PUT range-validates and the generic
    # PUT is blocked for this key, but this getter is the single read-through
    # feeding BOTH owner validation (agent_config) AND the runtime clamp
    # (capacity_manager / bypasses). If an out-of-range value ever reaches the
    # generic key/value store (a direct DB write, a future writer that skips
    # the validated route), enforce the [MIN, MAX] invariant here. Otherwise a
    # stray "0" makes every agent's effective cap min(stored, 0) == 0 — a
    # fleet-wide fail-CLOSED (no agent can ever acquire a slot) — and a "999"
    # silently defeats the host-protection cap. Clamp (don't default) so a
    # configured-low or configured-high intent is preserved within bounds.
    if parsed < MAX_PARALLEL_TASKS_CEILING_MIN:
        return MAX_PARALLEL_TASKS_CEILING_MIN
    if parsed > MAX_PARALLEL_TASKS_CEILING_MAX:
        return MAX_PARALLEL_TASKS_CEILING_MAX
    return parsed


# ============================================================================
# Max Execution Timeout (fleet-wide ceiling on per-agent run time)
# ============================================================================

MAX_EXECUTION_TIMEOUT_KEY = "max_execution_timeout_seconds"
MAX_EXECUTION_TIMEOUT_DEFAULT = 7200  # 2 h: the previous fixed cap, until an admin changes it
MAX_EXECUTION_TIMEOUT_MIN = 60
MAX_EXECUTION_TIMEOUT_MAX = 604_800   # 7 days


def get_max_execution_timeout() -> int:
    """Fleet-wide ceiling on any agent's ``execution_timeout_seconds``.

    An admin sets it (60 s to 7 days, default 2 h); owners pick a per-agent
    value within it. A garbage or absent value falls back to the default and
    an out-of-range integer is clamped, so a stray store value can neither
    reject every save nor lift the cap past 7 days. Read-through every call
    (the backend runs several workers; a cache would keep a stale ceiling).
    """
    try:
        raw = settings_service.get_setting(MAX_EXECUTION_TIMEOUT_KEY)
    except Exception:
        return MAX_EXECUTION_TIMEOUT_DEFAULT
    if raw is None:
        return MAX_EXECUTION_TIMEOUT_DEFAULT
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return MAX_EXECUTION_TIMEOUT_DEFAULT
    return max(MAX_EXECUTION_TIMEOUT_MIN, min(MAX_EXECUTION_TIMEOUT_MAX, parsed))


# ============================================================================
# Queue stall alert threshold (#4257 — how long a queued head may wait)
# ============================================================================

QUEUE_STALL_ALERT_MINUTES_KEY = "queue_stall_alert_minutes"
QUEUE_STALL_ALERT_MINUTES_DEFAULT = 30
QUEUE_STALL_ALERT_MINUTES_MIN = 5
QUEUE_STALL_ALERT_MINUTES_MAX = 1440


def get_queue_stall_alert_minutes() -> int:
    """How long an agent's oldest queued row may wait before an alert (#4257).

    Default 30 minutes, matching the stall rule dispatching agents already
    apply on their own side. Stored in the generic ``system_settings`` key/value
    store (no migration, the #506 precedent), so the value comes back as a
    string and is parsed to int.

    Clamped to ``[MIN, MAX]`` rather than defaulted, for the #506 reason: this
    getter is the single read-through, and a stray ``0`` would make every tick
    file an alert for a row queued one second ago, while a huge value would
    silence the monitor entirely. A garbage or absent value falls back to the
    code default. Read-through every call — the backend runs two workers, and a
    cache would let one keep an old threshold after an admin changed it.
    """
    try:
        raw = settings_service.get_setting(QUEUE_STALL_ALERT_MINUTES_KEY)
    except Exception:  # noqa: BLE001
        # Fail-open: a settings read failure must never break the 60 s sweep
        # this is read from.
        return QUEUE_STALL_ALERT_MINUTES_DEFAULT
    if raw is None:
        return QUEUE_STALL_ALERT_MINUTES_DEFAULT
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return QUEUE_STALL_ALERT_MINUTES_DEFAULT
    if parsed < QUEUE_STALL_ALERT_MINUTES_MIN:
        return QUEUE_STALL_ALERT_MINUTES_MIN
    if parsed > QUEUE_STALL_ALERT_MINUTES_MAX:
        return QUEUE_STALL_ALERT_MINUTES_MAX
    return parsed


# Settings with a dedicated range-validated route. The generic
# PUT /api/settings/{key} refuses these with a 422 naming the route (#506,
# #4257): it takes an unvalidated string, and a junk value here is not cosmetic.
RANGE_VALIDATED_SETTING_ROUTES = {
    MAX_PARALLEL_TASKS_CEILING_KEY: (
        "PUT /api/settings/max-parallel-tasks-ceiling (range-validated "
        f"{MAX_PARALLEL_TASKS_CEILING_MIN}–{MAX_PARALLEL_TASKS_CEILING_MAX})"
    ),
    QUEUE_STALL_ALERT_MINUTES_KEY: (
        "PUT /api/settings/queue-stall-alert-minutes (range-validated "
        f"{QUEUE_STALL_ALERT_MINUTES_MIN}–{QUEUE_STALL_ALERT_MINUTES_MAX})"
    ),
    MAX_EXECUTION_TIMEOUT_KEY: (
        "PUT /api/settings/max-execution-timeout (range-validated "
        f"{MAX_EXECUTION_TIMEOUT_MIN}–{MAX_EXECUTION_TIMEOUT_MAX})"
    ),
}


# ============================================================================
# Proactive channel-message rate limits (#1609)
# ============================================================================
#
# Admin-tunable anti-spam caps on agent-INITIATED ("proactive") sends —
# introduced hardcoded by #349/#350/#321. Inbound replies (DM/@mention/thread
# via the channel adapters) are NEVER gated by these. All share a fixed 1-hour
# window (as shipped). ``0`` = unlimited (disabled), matching the agent-quota
# convention; the PUT warns when a cap is disabled. Runtime-resolved (no cache,
# ``--workers 2``-consistent, no migration — same rationale as #506).

PROACTIVE_RATE_LIMIT_WINDOW_SECONDS = 3600  # 1 hour, fixed (matches #349/#350/#321)
# key → shipped default (the pre-#1609 hardcoded value). Defaults reproduce
# current behavior exactly.
PROACTIVE_RATE_LIMIT_DEFAULTS = {
    "slack_proactive_per_channel": 10,
    "slack_proactive_per_agent": 100,
    "telegram_proactive_per_group": 10,
    "telegram_proactive_per_agent": 100,
    "proactive_dm_per_recipient": 10,
}
PROACTIVE_RATE_LIMIT_DESCRIPTIONS = {
    "slack_proactive_per_channel": "Max proactive Slack messages per hour to a single channel (0 = unlimited)",
    "slack_proactive_per_agent": "Max proactive Slack messages per hour across all channels for one agent (0 = unlimited)",
    "telegram_proactive_per_group": "Max proactive Telegram messages per hour to a single group (0 = unlimited)",
    "telegram_proactive_per_agent": "Max proactive Telegram messages per hour across all groups for one agent (0 = unlimited)",
    "proactive_dm_per_recipient": "Max proactive direct messages per hour to a single recipient (0 = unlimited)",
}
PROACTIVE_RATE_LIMIT_MAX = 1_000_000  # sanity upper bound


def get_proactive_rate_limit(key: str) -> int:
    """Fail-open read-through for a #1609 proactive cap (per hour).

    Returns the configured integer (``0`` = unlimited → callers skip the limiter),
    the shipped default on an absent/garbage value, clamped into ``[0, MAX]`` so
    a stray store value can neither fail-closed the channel nor overflow. No
    per-process cache (``--workers 2`` consistency), fail-open on a settings-read
    failure so a proactive send is never blocked by a DB hiccup.
    """
    default = PROACTIVE_RATE_LIMIT_DEFAULTS.get(key, 0)
    try:
        raw = settings_service.get_setting(key)
    except Exception:
        return default
    if raw is None:
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return default
    if parsed < 0:
        return default
    return min(parsed, PROACTIVE_RATE_LIMIT_MAX)


def clamp_to_ceiling(n: int) -> int:
    """Clamp a per-agent concurrency cap to the fleet ceiling (#506).

    Single source of truth for the runtime clamp used by the
    ``CapacityManager`` facade. "Clamp on use, never auto-rewrite the stored
    value" — the agent keeps its chosen ``max_parallel_tasks``; only the
    *effective* admit limit is capped.
    """
    return min(n, get_max_parallel_tasks_ceiling())


def get_effective_max_parallel_tasks(agent_name: str) -> int:
    """Effective per-agent concurrency = stored cap clamped to the ceiling (#506).

    Used by the two genuine ``CapacityManager`` facade-bypasses
    (``backlog_service``, ``agent_call_limiter``).
    """
    from database import db
    return clamp_to_ceiling(db.get_max_parallel_tasks(agent_name))


def get_effective_max_parallel_tasks_for(agent_names) -> Dict[str, int]:
    """``get_effective_max_parallel_tasks`` for many agents at once (#4635).

    One roster read and one ceiling read whatever the count — the queue-stall
    monitor asks for every agent with a queue head on each tick. An agent with
    no live roster row gets 3, the value ``get_max_parallel_tasks`` returns for
    one. Raises when the roster cannot be read; the caller decides what an
    unknown cap means.
    """
    names = list(agent_names)
    if not names:
        return {}
    from database import db
    caps = db.get_all_agents_parallel_capacity()
    ceiling = get_max_parallel_tasks_ceiling()
    return {name: min(int(caps.get(name, 3)), ceiling) for name in names}


# ============================================================================
# Agent Default Access Policy (#1129 — secure-by-default require_email)
# ============================================================================

AGENT_DEFAULT_REQUIRE_EMAIL_KEY = "agent_default_require_email"
# Secure-by-default: new agents require a verified email on incoming
# DMs / public chat / shared access unless the owner opts a specific agent
# out. The default is read only at creation time, never applied
# retroactively — existing agents keep their per-agent value.
AGENT_DEFAULT_REQUIRE_EMAIL = True


def get_agent_default_require_email() -> bool:
    """System-wide default for the per-agent ``require_email`` access-policy
    flag (#311), seeded onto new agents at creation (#1129).

    Stored in ``system_settings`` as ``'1'``/``'0'``; when the key is absent
    (fresh installs, or instances that never set it) the code default ON
    applies — so the platform is secure-by-default without a data migration.
    """
    raw = db.get_setting_value(AGENT_DEFAULT_REQUIRE_EMAIL_KEY, None)
    if raw is None:
        return AGENT_DEFAULT_REQUIRE_EMAIL
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


# GitHub Templates (TMPL-001)
def get_github_templates() -> Optional[List[dict]]:
    """Get admin-configured GitHub templates, or None for defaults."""
    return settings_service.get_github_templates()


# Remote Template Registry (TMPL-002, trinity-enterprise#14)
def get_template_registry_url() -> str:
    """Effective registry URL — admin override row, else the config default."""
    return settings_service.get_template_registry_url()


def is_template_registry_enabled() -> bool:
    """Config hard switch AND the admin toggle (default on when unset)."""
    return settings_service.is_template_registry_enabled()


def get_platform_default_model(runtime: Optional[str] = None) -> Optional[str]:
    """Return the platform-wide default model for ``runtime`` (#831, lilu#652)."""
    return settings_service.get_platform_default_model(runtime)


def platform_default_model_is_saved() -> bool:
    """True when an admin saved a platform default model (#4757)."""
    return settings_service.platform_default_model_is_saved()
