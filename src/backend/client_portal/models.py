"""Pydantic models for the enterprise client-portal exposure config (#79)."""
from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from models import PersonTagState  # trinity-enterprise#631 — one definition, shared with rooms


class PortalExposureConfig(BaseModel):
    """Effective portal exposure config + the resolved base URL in use."""
    exposure_mode: str                       # "public" | "private"
    portal_base_url: Optional[str] = None    # explicit override (None = unset → fallback)
    resolved_base_url: str                   # what portal URL-generation actually uses
    public_chat_url_fallback: Optional[str] = None  # the fallback source, for operator clarity


class PortalExposureUpdate(BaseModel):
    """Partial update — only provided fields change.

    ``portal_base_url = ""`` explicitly clears the override (revert to the
    ``public_chat_url`` fallback); ``None`` leaves it unchanged.
    """
    exposure_mode: Optional[str] = None
    portal_base_url: Optional[str] = None


class PortalPlaybook(BaseModel):
    """A capability hint card for the new-chat briefing (#138, ent#380).

    Usually a client-visible playbook — the subset an operator exposed via the
    connector allow-list (∩ user_invocable). When an agent exposes none, the
    same shape carries its template-declared ``use_cases`` ("What You Can Ask")
    instead, so the chat surface renders one hint set either way.
    ``starter_prompt`` pre-fills the composer — it never auto-runs; the client
    completes/edits and sends it.

    ``kind`` says which of the two it is (trinity-enterprise#584): a
    ``playbook`` is a capability, described by its SKILL.md ``description:``
    (``None`` reads "No description yet"); a ``use_case`` is a prompt the
    template suggests, rendered as "What you can ask" and never as a capability
    with a missing description. The default keeps an older payload reading as
    the playbook it was.
    """
    title: str
    description: Optional[str] = None
    starter_prompt: str
    kind: Literal["playbook", "use_case"] = "playbook"


class PortalModelOption(BaseModel):
    """One model the Workspace composer may offer (ent#403).

    `tier` is the option's PRIMARY text — plain language, not a model id, and not
    `label — note` (two catalog entries both lead with "Most capable", and the
    join nests an em-dash inside an em-dash). The model name rides `label`, which
    the control puts on the `title`; the closed state therefore shows a short
    string on any viewport.
    """
    id: str
    tier: str
    label: str


class PortalModelDefault(BaseModel):
    """What a turn runs on when the user picks "Agent's default" (ent#403).

    `label` is a display name that NEVER crashes and never renders blank:
    `platform_default_model` is written through the generic
    `PUT /api/settings/{key}` with no catalog check, and free-text ids like
    `claude-sonnet-4-6[1m]` are in legitimate circulation, so the resolver falls
    back to the raw id rather than a bare catalog lookup that would 500 the
    roster — this surface's front door.

    `source` is for docs and tests ("did the agent's own override win, or the
    platform default?"), never for the label.
    """
    model: str
    label: str
    source: Literal["agent", "own", "platform"]  # own = the agent's default_model (ent#1202)


class PortalAgentCard(BaseModel):
    """One agent on the client's "My Agents" roster."""
    name: str
    # #2159: the human-facing name the dashboard tiles render (ent#181/#1640).
    # Optional so an older payload degrades to slug-only rendering rather than
    # failing validation — the frontend falls back to `name`.
    display_label: Optional[str] = None
    owner: Optional[str] = None
    avatar_url: Optional[str] = None
    shared_at: Optional[str] = None
    voice_available: bool = False    # #78: portal voice (ElevenLabs key + agent voice set)
    # #2212 — whether the platform can TRANSCRIBE, i.e. exactly the `/stt` gate.
    # #2695: that gate is no longer key PRESENCE alone — it is the key resolving
    # AND the capability verdict not being `refused`, because ElevenLabs
    # permissions are per endpoint and a key with Text-to-Speech but no
    # Speech-to-Text rendered a mic that failed on every press. Deliberately a
    # SEPARATE bit from
    # `voice_available`: output additionally needs an effective voice to speak
    # WITH, input does not, so collapsing the two would either hide a working mic
    # or render a dead one. Fails CLOSED for the same reason `voice_available`
    # does — the bug it guards against is promising an affordance that cannot
    # work. The client uses it to prefer the server path (recorded audio → /stt,
    # which answers with real statuses and real messages) over the browser Web
    # Speech API, and to drop the mic entirely when neither path can work.
    stt_available: bool = False
    # ent#553 — may THIS caller delete or pin this agent's canvases (owner or
    # admin, platform sessions only). Per-agent, unlike the instance-level
    # capability bits above, because ownership is.
    #
    # Fails CLOSED like its siblings, and for the same reason stated at
    # `voice_available`: the bug being guarded is showing a control that then
    # refuses. AC #2 asks that a user who may not delete never sees the
    # affordance, so this is the field that decides it. UX, not containment —
    # the routes re-check with the same predicate.
    can_manage_canvases: bool = False
    # #3114 — this agent's Workspace turns wait on the durable queue for a
    # worker (pull pilot). The pending-turn card reads "Waiting for a slot"
    # only when this is true.
    pulls_turns: bool = False
    # #138 briefing — ships with the roster at sign-in so the new-chat screen
    # renders with zero extra fetches. Best-effort live data (a stopped/slow
    # agent yields None/[]). `playbooks` is the hint-card set (ent#380): the
    # exposed-playbook tier, else the template `use_cases` fallback.
    description: Optional[str] = None
    playbooks: list[PortalPlaybook] = Field(default_factory=list)
    # #2213 — the composer's `/` typeahead searches only what shipped, and
    # `playbooks` is bounded for the hint-card GRID (24, #2101). On an agent with
    # 33 client-visible skills that made the tail unreachable: typing the 27th
    # skill's name matched nothing, silently. These two fields separate the two
    # jobs.
    #
    # `searchable_playbooks` is the same client-visible set at a search-sized
    # bound, carrying title + starter_prompt only (no descriptions — that is what
    # keeps a 200-entry list small). `playbooks_total` is the count BEFORE either
    # bound, so the UI can say "N not shown" instead of rendering a short list
    # that looks complete. Both default empty/0, so an older payload degrades to
    # today's behaviour rather than failing validation.
    searchable_playbooks: list[PortalPlaybook] = Field(default_factory=list)
    playbooks_total: int = 0
    # #2163 — has this card's briefing been RESOLVED yet, and did it work?
    #
    #   pending      the roster shipped without it; call GET /briefings
    #   ready        a briefing completed (its fields may still be empty —
    #                that is a genuinely hint-less agent, not a failure)
    #   unavailable  the briefing tripped its bound, raised, or was never
    #                attempted (the agent is not `ready`/`unknown`)
    #
    # All three are SERVER-owned. Letting the server say `ready` for a bound
    # trip would make a wedged agent indistinguishable from one that genuinely
    # has nothing to offer — the "looks complete" class `playbooks_total`
    # already exists to prevent one tier over — and would force every headless
    # ent#83 client to reinvent the third value from empty fields.
    #
    # Default `"ready"`, so a payload from a build that predates this field
    # (or any caller that builds a card inline) reads as "resolved inline,
    # nothing to hydrate" — today's behaviour. That is the NON-privileged
    # direction: the field grants nothing and gates no affordance, it only
    # says whether a fetch is still owed, so an absent field must not leave a
    # client waiting forever on a hydration call it will never make. It is a
    # data-state marker, NOT a capability — #2128's rule (the roster payload is
    # the portal capability channel) is untouched.
    briefing_state: Literal["pending", "ready", "unavailable"] = "ready"
    # #2196 — whether this agent can currently run. Roster MEMBERSHIP is a DB
    # fact (`agent_ownership` / `agent_sharing`); this is a Docker fact
    # PROJECTED onto the card, and is never a membership filter. A live
    # ownership row with no container is routine (#1747), so hiding those rows
    # would make "not shared with me" indistinguishable from "shared but
    # containerless" on the one surface a client has.
    #
    #   ready       container exists and runs        (renders as today)
    #   stopped     container exists, not running    (chip)
    #   unavailable no container at all — #2196      (chip)
    #   unknown     Docker could not be asked        (renders as today)
    #
    # ⚠️ The default is fail-OPEN, which is the OPPOSITE of `voice_available`
    # above and `PortalRoster.multi_agent_chat_available` below, and that
    # inversion is deliberate — do not "tidy" it into consistency. Those bits
    # fail closed because their bug is promising an affordance that cannot work.
    # This one's bug is the mirror image: denying a working agent, and — since
    # one unreadable Docker socket marks EVERY card at once — emptying a paying
    # customer's roster over an infrastructure fault. When Docker is unreadable
    # every card reads `unknown` and the roster renders exactly as it does today.
    availability: Literal["ready", "stopped", "unavailable", "unknown"] = "unknown"
    # #2582 — is this caller the agent's OWNER, as the roster union resolved it?
    # The Files tab's "Delete for everyone" affordance is gated on this, and
    # `service.portal_owns_agent` enforces the same membership server-side, so
    # the button and the gate cannot disagree. Fails CLOSED (`False`): the bug
    # to avoid is offering a destructive action the server will refuse. Note it
    # is session-type dependent by construction — `include_owned` is
    # `principal.is_platform` (ent#358) — so an owner on a magic-link portal
    # token reads `False` here, and that is correct rather than a defect.
    owned: bool = False

    # ent#403 — what THIS agent runs on when the composer's model control is left
    # on "Agent's default": the agent's #894 `public_channel_model` when one is
    # set and still valid, else the platform default.
    #
    # `None` means the control does not render AT ALL — for every non-platform
    # principal (the Workspace model choice is platform-users-only, per the
    # operator ruling) and for a non-Claude runtime (the platform does not pass
    # `--model` to Codex, so a Claude-model list there is a dead affordance).
    # Fails CLOSED, like `voice_available` and `multi_agent_chat_available` and
    # deliberately UNLIKE the `availability` field above: the bug this guards is
    # promising an affordance that cannot work, not denying a working one. An
    # older client, a partial payload or a failed read renders no control.
    model_default: Optional[PortalModelDefault] = None

    # ent#1172 — True when this agent was created for an invited hub member (the
    # `enterprise_member_agents` table, via `_member_agent_names()`). Used by the
    # frontend to suppress description / skill hints / suggestions / error line
    # for a share-tier viewer (the owner still sees the full briefing).
    is_member_agent: bool = False


class PortalBriefing(BaseModel):
    """ONE agent's briefing, hydrated off the roster's critical path (#2163).

    The same four fields `PortalAgentCard` carries, plus the state that says
    whether they are real. `state` is `"unavailable"` by default because an
    entry that failed to build must never read as a completed empty briefing.
    """
    description: Optional[str] = None
    playbooks: list[PortalPlaybook] = Field(default_factory=list)
    searchable_playbooks: list[PortalPlaybook] = Field(default_factory=list)
    playbooks_total: int = 0
    state: Literal["ready", "unavailable"] = "unavailable"


class PortalBriefings(BaseModel):
    """`GET /briefings` — briefings keyed by agent name (#2163).

    Keys are always a SUBSET of the caller's roster: an unknown or off-roster
    name in `?agents=` is dropped silently rather than answered, so the route
    is no existence oracle (Invariant #8) and the caller learns nothing beyond
    what its own roster already told it.
    """
    briefings: dict[str, PortalBriefing] = Field(default_factory=dict)


class PortalTtsRequest(BaseModel):
    """A reply to speak in portal voice mode."""
    text: str = Field(min_length=1, max_length=8000)


class PortalRealtimeVoice(BaseModel):
    """Whether THIS principal may start a real-time voice call from the
    Workspace (ent#534), and — for a platform user on an instance that cannot —
    why, in words. Named for the capability, not the provider (ent#354 may add
    a second one behind the same field). Distinct from the per-agent
    `voice_available`, which means "this agent has a TTS voice to narrate with".

    Fail-closed like `voice_available`: the bug this guards is promising an
    affordance that cannot work. `reason` is None for a portal-token client —
    the WebSocket needs a platform JWT they do not hold, so the control is not
    rendered at all rather than rendered disabled with an explanation that is
    not theirs to act on.
    """
    available: bool = False
    reason: Optional[str] = None


class PortalDirectVoice(BaseModel):
    """Whether THIS principal may start a Direct call (trinity-enterprise#1046), why
    not when not, and which speech provider it would use. Fail-closed, and None reason
    for a portal-token client, for the reasons on `PortalRealtimeVoice`."""
    available: bool = False
    reason: Optional[str] = None
    provider: Optional[str] = None


class PortalVoiceStartRequest(BaseModel):
    """Start a voice call bound to a Workspace thread (ent#534)."""
    portal_session_id: str = Field(..., min_length=1, max_length=64)
    voice_name: Optional[str] = None
    # trinity-enterprise#1046. Absent means today's call.
    mode: Literal["live", "direct"] = "live"


class PortalVoiceStartResponse(BaseModel):
    voice_session_id: str
    websocket_url: str
    portal_session_id: str
    max_duration_seconds: int
    # trinity-enterprise#595: the voice socket's single-use credential, sent as
    # its first frame; `websocket_url` never carries one.
    websocket_ticket: str
    websocket_ticket_expires_in: int
    # trinity-enterprise#1046: Direct only. `early_speech` is False on a runtime that
    # speaks only once its turn has finished, and the status line says so.
    mode: str = "live"
    provider: Optional[str] = None
    runtime: Optional[str] = None
    early_speech: Optional[bool] = None


class PortalRoster(BaseModel):
    """The client-facing roster: every agent the signed-in email may reach."""
    client_email: Optional[str] = None
    agents: list[PortalAgentCard]
    # ent#534 — see PortalRealtimeVoice. Resolved once per roster load.
    realtime_voice: PortalRealtimeVoice = Field(default_factory=PortalRealtimeVoice)
    # trinity-enterprise#1046. Resolved once per roster load, like the field above.
    direct_voice: PortalDirectVoice = Field(default_factory=PortalDirectVoice)
    # #2128 — whether a chat may include MORE THAN ONE agent on this instance.
    # Named for the capability, never the module or the edition: this payload
    # goes to an operator's customer, who can neither buy a missing module nor
    # act on knowing it exists.
    # Defaults False so an older client, a partial payload or a failed read
    # never advertises an affordance that cannot work (the whole of this bug).
    multi_agent_chat_available: bool = False
    # ent#661 — whether this principal may use Workspace Projects: a platform
    # user on an entitled build, or an outside client invited to a project.
    # Defaults False (fails closed on an older backend or a failed read).
    projects_available: bool = False
    # ent#1201 — the viewer's own agent is still being set up (accepted, not
    # yet seated or not yet started), so the Workspace shows a "being set up"
    # landing instead of an empty roster. Asked through
    # `services.portal_capabilities` (only a module knows); keyed on the
    # caller's address. Defaults False: no provider, a raise, an older backend.
    agent_setup_pending: bool = False
    # trinity-enterprise#1226 — the viewer's set-up failed and the team has been
    # told, so the Workspace may say so. Asked through the same seam, and only
    # while `agent_setup_pending` is True. Defaults False: no provider, a raise,
    # an older backend; the Workspace then makes no promise.
    agent_setup_stalled: bool = False
    # ent#403 — the curated model list the composer offers. INSTANCE-level, like
    # the two fields above and for the same reason `realtime_voice` is: the
    # option list is identical for every agent, and putting it on each card would
    # ship N copies of it on exactly the path #2159/#2163 exist to keep small.
    # Only the resolved default varies per agent (`PortalAgentCard.model_default`).
    #
    # Empty by default, and an empty list renders no control — the same
    # fail-closed direction as `model_default`.
    model_options: list[PortalModelOption] = Field(default_factory=list)


class PortalAuthRequest(BaseModel):
    """Step 1 of portal sign-in: request a 6-digit code for an email."""
    email: str


class PortalAuthVerify(BaseModel):
    """Step 2: verify the code and receive a portal session token.

    `client` (trinity-enterprise#1107 ruling A): the Workspace SPA sends
    `"web"`, and only then does the session carry the `interactive` claim the
    terms gate asks; any other caller gets a bare session."""
    email: str
    code: str
    client: Optional[str] = None


class PortalSession(BaseModel):
    """A minted portal session — a verified email, not a platform account."""
    token: str
    email: str


class PortalExchangeRequest(BaseModel):
    """ent#163 — a trusted issuer asserting WHICH of its end users this is for.

    The issuer has already authenticated this person on their own side; Trinity
    is the agent backend, not the identity provider.
    """
    email: str


class PortalExchangeResponse(BaseModel):
    """A delegated portal session. `expires_in` is seconds, so the issuer can
    cache one token per end user instead of exchanging on every request."""
    token: str
    email: str
    expires_in: int


#: The most files one chat turn carries (#3265) — the composer's
#: `MAX_BATCH_FILES`, mirrored.
MAX_TURN_ATTACHMENTS = 20


class PortalTurnAttachment(BaseModel):
    """One file the client attached to a chat turn (#3265).

    A NAME, never content: the upload already landed through
    `POST /agents/{agent_name}/documents`. The server keeps a successful entry
    only when that filename is in the caller's own uploads to this agent, and
    takes its size and type from there. `failed` marks an upload that did not
    land, so the message says so instead of dropping it.
    """
    filename: str = Field(min_length=1, max_length=255)
    failed: bool = False
    # Trimmed, not rejected: a long client-side upload error must never cost
    # the person their message (a 422 here fails the whole turn, and Retry
    # resends the same list).
    error: Optional[str] = None

    @field_validator("error", mode="before")
    @classmethod
    def _trim_error(cls, v):
        return v[:300] if isinstance(v, str) else v


class PortalMessageAttachment(BaseModel):
    """What a user turn carried, as stored on its row (#3265)."""
    filename: str
    size_bytes: Optional[int] = None
    mime_type: Optional[str] = None
    failed: bool = False
    error: Optional[str] = None


class PortalChatRequest(BaseModel):
    """A client's chat turn to a rostered agent. ``session_id`` targets a specific
    thread; when omitted the turn lands in the client's most-recent session (or a
    new one if they've never chatted with this agent)."""
    message: str = Field(min_length=1, max_length=100_000)
    session_id: Optional[str] = None
    # ent#451: ask for a FRESH thread rather than the client's most recent one.
    # An absent `session_id` alone could not say this — it also means "I don't
    # know which thread", which is how New chat kept landing in the existing
    # conversation. Ignored when `session_id` names a thread: the id is a fact,
    # this is an intent. Defaults False so no existing caller changes behaviour.
    new_thread: bool = False
    # trinity-enterprise#1046: this turn belongs to the caller's live Direct call on
    # this thread. Honoured on the streaming route, after `turn_may_join_call`.
    voice_call_id: Optional[str] = Field(default=None, max_length=64)
    # ent#555 — which canvas the client has open on screen, so "add a column to
    # this" resolves without asking. Client-supplied and therefore VALIDATED
    # server-side against the agent's own visible canvases; an unrecognised
    # value degrades to "nothing open" rather than erroring. Optional, so every
    # existing caller (and the headless integration surface ent#83 documents)
    # is unaffected.
    open_canvas_id: Optional[str] = Field(None, max_length=64)
    # ent#610 sign-off — the message this turn replies to (the Inbox pane's
    # arrow → the composer's "replying to" chip). An ID, never text: the server
    # resolves it against the caller's own thread and builds the quote itself,
    # so a client cannot put words in the agent's mouth. Optional; every
    # existing caller is unaffected.
    reply_to_message_id: Optional[str] = Field(None, max_length=64)
    # #3265 — the files attached to this turn, by upload filename. Optional;
    # every existing caller is unaffected. Bounded like an upload batch
    # (`MAX_BATCH_FILES`), and resolved against the caller's own uploads before
    # anything is stored (`service.resolve_turn_attachments`). The bound KEEPS
    # the first 20 rather than rejecting: a message that sent fine before #3265
    # must not start failing with a 422 because of what it carries.
    attachments: Optional[list[PortalTurnAttachment]] = None
    # trinity-enterprise#631 — the PEOPLE this turn tags, by address, as picked
    # in the composer. Optional; every existing caller is unaffected. Refused by
    # name before anything is written; the service enforces the per-message cap.
    tags: Optional[list[Annotated[str, Field(min_length=1, max_length=320)]]] = Field(
        default=None, max_length=50)

    @field_validator("attachments", mode="before")
    @classmethod
    def _keep_first_attachments(cls, v):
        return v[:MAX_TURN_ATTACHMENTS] if isinstance(v, list) else v
    # ent#403 — the model this turn should run on. THREE states, preserving the
    # #894 shape rather than collapsing it to two: a curated id = an explicit
    # choice; `None`/`""`/whitespace = INHERIT (the agent's `public_channel_model`,
    # else the platform default). The router normalises blank to None BEFORE it
    # validates — `""` is the control's own default-option value, so validating
    # the raw field would 422 every default turn on day one.
    #
    # Typed `Optional[str]` and NOT validated here: the closed-allow-list check
    # is the security control and it lives at the router, which also knows
    # whether this principal may choose at all. A payload-level enum would refuse
    # before the 403 and leak which ids exist to a principal with no control.
    model: Optional[str] = None


class PortalChatResponse(BaseModel):
    """The agent's reply to a portal chat turn. ``session_id`` echoes the thread
    the turn landed in, so a client that sent none learns which session was used.

    No ``cost`` (#3063): external clients never see a turn's cost, and this
    synchronous route is the streaming path's fallback. The service still
    returns it for internal accounting; not declaring it is what keeps it off
    the wire (``response_model`` drops undeclared keys)."""
    response: str
    session_id: Optional[str] = None
    # #2580: the persisted row's id, so the caller can rate the reply it was just
    # given instead of waiting for a reload to learn what to point at. The
    # streaming path never needed this — it reads the row back out of history —
    # but this synchronous route is its fallback, and a defect that only shows up
    # on the fallback is still the defect.
    #
    # Optional, and genuinely so: the history write is best-effort (a hiccup must
    # not fail an already-billed turn), so a reply can exist with no row behind
    # it. `None` then, and the client's `v-if="message.id"` correctly withholds
    # the thumbs rather than offering a control whose POST would 404.
    message_id: Optional[str] = None
    # trinity-enterprise#754: the turn went through without approval because the
    # asker is the approver (and the asker is this caller) — as on history rows.
    gate_self_approved: bool = False
    gate_self_approved_by_viewer: bool = False


class PortalTurnStarted(BaseModel):
    """A turn that has been dispatched but not finished (ent#286).

    The 202 answer from the streaming route. ``execution_id`` is what the
    client subscribes to for live tool activity; ``session_id`` echoes the
    thread so a client that sent none can adopt it immediately rather than
    waiting for the turn to end.
    """
    execution_id: str
    session_id: Optional[str] = None
    # #2133: how long the client may wait before concluding it has lost track of
    # the turn. Sent by the server because the server owns the timeout; a
    # frontend constant would drift the next time it changes.
    wait_budget_seconds: Optional[int] = None


class PortalSessionSummary(BaseModel):
    """One conversation thread in a client↔agent history list."""
    id: str
    title: Optional[str] = None
    created_at: Optional[str] = None
    last_message_at: Optional[str] = None
    message_count: int = 0
    # ent#523 — the pinned Main chat, and the tombstone Reset leaves. Both
    # default to the pre-#523 reading (an ordinary live chat), so a row from an
    # install that has not run the migration still validates.
    is_main: bool = False
    archived_at: Optional[str] = None


class PortalMainReset(BaseModel):
    """ent#523 — what Reset did, so the client can say it rather than guess.

    `archived_title` is the name the retired chat now carries in the list, which
    is what the system line in the new Main names too — the client renders the
    server's word for it instead of composing a second one that could differ.

    `archived_session_id` is **nullable, and that is the no-op signal**:
    resetting an untouched Main archives nothing, because an untouched Main is
    already what Reset produces. The client says "this is already a fresh chat"
    on a null rather than naming an archive that was never created."""
    main_session_id: str
    archived_session_id: Optional[str] = None
    archived_title: Optional[str] = None


class PortalSessionRename(BaseModel):
    """ent#473 — a person's title for their thread. Bounded here only against
    abuse; the one-line / non-empty / 100-char rules are `services/chat_title`'s,
    applied in the service so the refusal is a NAMED 400 (`invalid_title`) the
    person can act on rather than a 422 about a schema."""
    title: str = Field(max_length=4000)


class PortalSessions(BaseModel):
    """A client's conversation threads with a rostered agent (most-recent first)."""
    agent_name: str
    sessions: list[PortalSessionSummary]


class PortalAllSessionsItem(PortalSessionSummary):
    """One thread in the cross-agent sidebar list — the per-agent summary plus the
    one field a flat list cannot infer from its position (#2198)."""
    agent_name: str


class PortalAllSessions(BaseModel):
    """Every thread the caller has, across every agent on their roster (#2198).

    Deliberately NO cap and NO `total`. Today's per-agent route is unbounded and
    the sidebar calls it once per rostered agent, so this ships the same row
    volume in one request — a cap would be a new behaviour, and it would collide
    with the starred-chat pinning guarantee in requirements §5.10 (a pure recency
    LIMIT can drop a starred-but-old thread out of the pinned section). That is a
    real product question and it deserves its own issue, not a side effect of a
    request-count fix.
    """
    sessions: list[PortalAllSessionsItem]


class PortalAgentWork(BaseModel):
    """One execution: shape, plus the name of the schedule behind it.

    No message, response, cost or model — the viewer may be an external client,
    and AC #7 excludes costs outright. `schedule_name` (#2161) is the one label
    that crosses deliberately: never the schedule's own `message`, which is a
    prompt. It is truncated at the service, and treated as untrusted — a
    schedule can be created by an agent-scoped key, so its name is not
    necessarily human-written.
    """
    id: Optional[str] = None
    status: Optional[str] = None
    triggered_by: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    duration_ms: Optional[int] = None
    schedule_name: Optional[str] = None


class PortalFirstTry(BaseModel):
    """Successes that needed no retry, over the window. `rate` is None with no
    terminal executions — a fresh agent has no first-try rate, and 0% would read
    as "it fails every time"."""
    terminal: int = 0
    first_try: int = 0
    rate: Optional[float] = None


class PortalAgentStats(BaseModel):
    window: str
    window_hours: int
    total_executions: int = 0
    success_rate: Optional[float] = None
    first_try: PortalFirstTry = Field(default_factory=PortalFirstTry)
    timeline: list = Field(default_factory=list)
    by_type: list = Field(default_factory=list)
    # Canonical stack order for the chart, straight from the analytics accessor
    # (#2161) — so the portal never re-derives an ordering that could drift from
    # the operator surface's.
    buckets: list[str] = Field(default_factory=list)
    unavailable: bool = False


class PortalAgentHealth(BaseModel):
    status: str = "unknown"
    checked_at: Optional[str] = None


class PortalAgentHeader(BaseModel):
    name: str
    description: Optional[str] = None
    avatar_url: Optional[str] = None
    owner: Optional[str] = None
    health: PortalAgentHealth = Field(default_factory=PortalAgentHealth)
    # #2196 — a projection of the roster card's field, NOT a second Docker read,
    # and a SECOND FACT beside `health` rather than a replacement for it. The two
    # differ in freshness by construction: `health` is the last persisted
    # `agent_health_checks` row (stale by design, and `unknown` on most installs
    # because monitoring is default-OFF), while this is read at request time.
    # One widget carrying both freshness semantics would tell the viewer neither.
    # Same fail-open default and rationale as `PortalAgentCard.availability`.
    availability: Literal["ready", "stopped", "unavailable", "unknown"] = "unknown"
    last_active: Optional[str] = None


class PortalMemoryWrite(BaseModel):
    """ent#637 — one change to the notes an agent keeps about the viewer.

    `schedule_name` is the bounded label the agent page already uses; `kind`
    says who wrote it in the viewer's vocabulary — `scheduled_run` for a seat
    run, `conversation` for anything the viewer was present for. `notes` is the
    text the write left; `previous_notes` is what undo restores. `undoable` is
    computed server-side (latest, not already undone), so the client never
    guesses which button to show."""
    id: str
    kind: Literal["scheduled_run", "conversation"]
    execution_id: Optional[str] = None
    schedule_name: Optional[str] = None
    written_at: str
    undone_at: Optional[str] = None
    # trinity-enterprise#962: someone other than the viewer undid it (the agent's
    # owner or an admin). Never WHO — one line for both, no role disclosed.
    undone_by_operator: bool = False
    undoable: bool = False
    notes: str = ""
    previous_notes: str = ""


class PortalAgentMemory(BaseModel):
    """ent#637 — what this agent remembers about the viewer, and what changed it.

    Only the viewer's own memory ever leaves through here (keyed on the
    principal's email inside the accessor); `writes` is newest-first and bounded."""
    agent_name: str
    notes: str = ""
    updated_at: Optional[str] = None
    writes: list[PortalMemoryWrite] = Field(default_factory=list)
    # trinity-enterprise#962: the keyset cursor for the next page (`?before=`),
    # or None when this page is the last.
    next_before: Optional[str] = None


class PortalMemoryUndo(BaseModel):
    """ent#637 — what Undo did: the notes as they now stand."""
    write_id: str
    notes: str = ""
class PortalRoleReadiness(BaseModel):
    """ent#527 / #663 — the effective readiness state. `source` says whether an
    owner's stamp or the template's word produced it; `unstamped_ready` flags a
    template that claims `ready` with no owner stamp."""
    status: Literal["calibrating", "ready"]
    changed_at: Optional[str] = None
    changed_by: Optional[str] = None
    # ent#689: `rollout` — the one-time seed at the readiness gate's rollout,
    # not an owner's act (`changed_by` is then None, never a person).
    source: Literal["owner", "template", "rollout"]
    unstamped_ready: bool = False


class PortalRoleMetricGap(BaseModel):
    """Position relative to the target — never pace, and never the delta."""
    status: str  # behind | on_target | ahead | off_target | not_computable


class PortalRoleMetricFinding(BaseModel):
    """ent#676 — a finding crosses to the Workspace as its CODE. The sentence
    beside it on the operator door is remediation that names files a client
    does not own; the Workspace renders its own copy per code."""
    code: str


class PortalRoleMetric(BaseModel):
    """ent#676 — one objective metric as a Workspace client sees it: a
    projection of the objective ↔ metric join (`ObjectiveMetricRead`), never
    that model whole. A field added here is a disclosure decision."""
    name: str
    # ent#843: what the card shows — the declared label, the label every
    # declaring agent agrees on, or the code name turned into words. Never a
    # raw snake_case name.
    label: str = ""
    # primary | guard (ent#731) — a fixed value, so a guard row can be labelled
    # without any author text crossing.
    role: str = "primary"
    # The registry's declared type and unit — what the card formats the two
    # numbers with. None for a metric this agent does not declare.
    type: Optional[str] = None
    unit: Optional[str] = None
    target: Optional[float | int | str] = None
    actual: Optional[float | int | str] = None
    last_point_at: Optional[str] = None
    stale: bool = False
    # fresh | stale | no_cadence | no_points — the platform's one stale rule
    # (2× cadence); None for a metric this agent does not declare.
    freshness: Optional[str] = None
    gap: PortalRoleMetricGap
    finding: Optional[PortalRoleMetricFinding] = None


class PortalRoleObjective(BaseModel):
    id: str
    statement: Optional[str] = None
    # ent#843: the canon's plain heading for client screens, when written.
    client_heading: Optional[str] = None
    horizon: Optional[str] = None
    status: Optional[str] = None
    owned: bool = False
    # ent#843: for a SUPPORTED objective — another of the owner's agents
    # declares its numbers. Said once per objective, never per metric, and
    # never which agent: external clients read this card.
    tracked_elsewhere: bool = False
    metrics: list[PortalRoleMetric] = Field(default_factory=list)


class PortalRoleInfo(BaseModel):
    id: Optional[str] = None
    title: Optional[str] = None
    mission: Optional[str] = None
    status: Optional[str] = None
    review_by: Optional[str] = None
    stale: bool = False
    path: Optional[str] = None
    # role_file_not_found | role_file_unreadable | role_file_invalid |
    # role_id_invalid | canon_path_invalid | no_seat — the card SAYS why.
    error: Optional[str] = None


class PortalRoleWalkthrough(BaseModel):
    asks: int = 0
    target: int = 10
    rated_down: int = 0
    unavailable: bool = False


class PortalRoleCard(BaseModel):
    """ent#527 — the role card, a projection of the agent's own files.
    `role` is None when the agent carries no `x-role` (no card is rendered)."""
    agent_name: str
    role: Optional[PortalRoleInfo] = None
    # ent#814: where the seat on the card came from, for THIS viewer —
    # holds (the agent's own) | person (the viewer's own) | primary | none.
    # Never a person: the old `seat` carried x-role's email.
    seat_source: Optional[Literal["holds", "person", "primary", "none"]] = None
    # `template.yaml` names a role under `x-role` (mapping or plain form). It is
    # not read: the seat on record is the role. A flag, never the declared text;
    # always false for a client on a portal link.
    template_role_unread: bool = False
    objectives: list[PortalRoleObjective] = Field(default_factory=list)
    # ent#676 — why `objectives` is empty when that is NOT simply true:
    # objectives_rate_limited | agent_unreachable | objectives_timeout |
    # objectives_unreadable | objectives_incomplete. None = a real empty.
    objectives_error: Optional[str] = None
    # ent#676 — objectives joined, but some objective files were not read (would
    # not read or parse, refused by name, beyond the scan bound): the list may be
    # missing some. Never set together with `objectives_error`.
    objectives_partial: bool = False
    # The join's findings as distinct codes — never the sentences, paths or ids.
    finding_codes: list[str] = Field(default_factory=list)
    readiness: Optional[PortalRoleReadiness] = None
    walkthrough: Optional[PortalRoleWalkthrough] = None
    # The viewer's assignment kind on the agent (`kinds_for`): primary |
    # approver | collaborator | viewer. None renders as "no assignment recorded".
    relationship: Optional[str] = None
    can_flip_readiness: bool = False
    # ent#689: a live seat-delivery schedule is being held because readiness is
    # not `ready` — the card says "its scheduled brief is paused".
    brief_held: bool = False
    # agent_stopped | agent_unreachable — the files live in the container.
    unavailable: Optional[str] = None


class PortalRoleReadinessFlip(BaseModel):
    status: Literal["calibrating", "ready"]


class PortalDecisionBy(BaseModel):
    role: Optional[str] = None
    person: Optional[str] = None


class PortalSeatDecision(BaseModel):
    """ent#638 — one seat decision as the Workspace sees it. `status` is the
    EFFECTIVE state (`expired` is computed from `review_by`, never stored);
    `writable` says whether this principal may act on it."""
    id: str
    seat: str
    outcome: Literal["approved", "deferred", "killed"]
    decided: str
    alternatives: list[str] = Field(default_factory=list)
    criterion: str
    reversal: str
    decided_by: PortalDecisionBy
    decided_at: str
    review_by: str
    notes: Optional[str] = None
    ask_class: Optional[str] = None
    scope: Literal["seat", "direction"] = "seat"
    status: Literal["active", "expired", "superseded", "closed", "reversed", "routed"]
    supersedes_id: Optional[str] = None
    cites: list[str] = Field(default_factory=list)
    request_id: Optional[str] = None
    close_reason: Optional[str] = None
    closed_at: Optional[str] = None
    closed_by: Optional[str] = None
    reconfirmed_at: Optional[str] = None
    writable: bool = False


class PortalDecisionClassEvidence(BaseModel):
    ask_class: str
    count: int
    criteria: list[str] = Field(default_factory=list)
    reversals: int = 0
    expired: int = 0
    stable: bool = False


class PortalDecisionStats(BaseModel):
    """ent#638 — conversion, not volume: `reused` = records a LATER record
    cited; per ask class the evidence the autonomy dial (#641) reads."""
    recorded: int = 0
    reused: int = 0
    reuse_rate: float = 0.0
    reversed: int = 0
    ask_classes: list[PortalDecisionClassEvidence] = Field(default_factory=list)


class PortalSeatDecisions(BaseModel):
    """ent#638 — the seats this principal may read on the agent, their
    decisions (newest first, history included and marked), the stats of the
    principal's OWN seat, and which seat is theirs."""
    agent_name: str
    my_seat: str
    seats: list[str] = Field(default_factory=list)
    decisions: list[PortalSeatDecision] = Field(default_factory=list)
    stats: PortalDecisionStats = Field(default_factory=PortalDecisionStats)
    can_record: bool = True


class PortalSeatDecisionRecord(BaseModel):
    """The person records a decision for their own seat (or the owner for a
    named seat). Grammar is checked by the service, which answers a receipt."""
    outcome: str = Field(..., max_length=16)
    decided: str = Field(..., max_length=2000)
    alternatives: list[str] = Field(default_factory=list, max_length=32)
    criterion: str = Field(..., max_length=2000)
    reversal: str = Field(..., max_length=2000)
    review_by: str = Field(..., max_length=32)
    scope: str = Field("seat", max_length=16)
    notes: Optional[str] = Field(None, max_length=4000)
    ask_class: Optional[str] = Field(None, max_length=128)
    decided_by_role: Optional[str] = Field(None, max_length=128)
    cites: list[str] = Field(default_factory=list, max_length=32)
    request_id: Optional[str] = Field(None, max_length=200)
    seat: Optional[str] = Field(None, max_length=254)   # owner only; default = own seat


class PortalSeatDecisionAction(BaseModel):
    """close / reverse / reconfirm / supersede an active decision."""
    action: Literal["close", "reverse", "reconfirm", "supersede"]
    reason: Optional[str] = Field(None, max_length=2000)
    review_by: Optional[str] = Field(None, max_length=32)
    fields: Optional[dict] = None


class PortalAskClassState(BaseModel):
    """ent#641 — one ask class of one seat, as the panel sees it.

    `state` is the LIVE verdict (the earned state ANDed with the instance
    ceiling, the agent's autonomy switch and the clock); `earned_state` is what
    the evidence bought, so a person can tell "not yet earned" from "earned but
    the dial is down". `blocked_by` is every reason, never just the first."""
    ask_class: str
    seat: str
    state: Literal["on_request", "graduated"]
    earned_state: Literal["on_request", "graduated"]
    unprompted: bool = False
    blocked_by: list[str] = Field(default_factory=list)
    evidence: dict = Field(default_factory=dict)
    evidence_expires_at: Optional[str] = None
    guard_metric: Literal["not_assessed", "capped", "clear"] = "not_assessed"
    held: bool = False
    writable: bool = False


class PortalAutonomyDial(BaseModel):
    """ent#641 — the seat's dial panel: the instance ceiling, the hard off, and
    every readable seat's classes."""
    agent_name: str
    my_seat: str
    level: str
    level_label: str
    ceiling_allows_unprompted: bool
    agent_autonomy_enabled: bool
    rating_window_days: int
    rule_version: str
    can_hold: bool = True
    can_release: bool = False
    classes: list[PortalAskClassState] = Field(default_factory=list)
    other_seats: list[PortalAskClassState] = Field(default_factory=list)
    #: blocker code -> the sentence the companion's prompt also uses
    #: (`autonomy_dial_service.BLOCKER_TEXT`), so the panel never words it differently.
    blocker_text: dict[str, str] = Field(default_factory=dict)


class PortalAutonomyAction(BaseModel):
    """hold (refuse unprompted work) / release (owner only — a grant)."""
    action: Literal["hold", "release"]
    seat: Optional[str] = Field(None, max_length=254)


class PortalAutonomyGuard(BaseModel):
    """Canon's hard cap for a class, recorded by the owner."""
    guard_metric: Literal["not_assessed", "capped", "clear"]
    seat: Optional[str] = Field(None, max_length=254)


class PortalAutonomyResult(BaseModel):
    class_: PortalAskClassState = Field(alias="class")

    model_config = {"populate_by_name": True}


class PortalSeatDecisionResult(BaseModel):
    decision: PortalSeatDecision
    hint: Optional[str] = None


class PortalAgentPage(BaseModel):
    """The Workspace agent page (ent#360) — one call, because the page is one
    screen and five round trips would render it in pieces."""
    agent_name: str
    header: PortalAgentHeader
    capabilities: list[PortalPlaybook] = Field(default_factory=list)
    # trinity-enterprise#584: `unavailable` when the briefing never got an
    # answer out of the agent (#2163), so an empty `capabilities` is not read as
    # "this agent has published nothing".
    capabilities_state: Literal["ready", "unavailable"] = "ready"
    stats: PortalAgentStats
    recent_work: list[PortalAgentWork] = Field(default_factory=list)
    # ent#366 — raw up/down counts (never a percentage). `unavailable` keeps an
    # unread tally from rendering as a real zero.
    ratings: dict = Field(default_factory=lambda: {"up": 0, "down": 0, "total": 0, "unavailable": False})
    # trinity-enterprise#1621 — the reader's own seat reach on this agent: True
    # (it works in full for them), False (their seat would, and the owner's
    # switch is off), None (anyone else, or unreadable: nothing is shown).
    works_in_full: Optional[bool] = None
    # Beside `works_in_full: False` or `owner_keeps: True`: True (the agent takes
    # this person's messages), False (it refuses them before the CLI starts),
    # None (unreadable, or neither holds).
    turn_runs: Optional[bool] = None
    # trinity-enterprise#1636 — the agent's owner keeps some files or tools from
    # this person. Never which ones. None: not a person, or unreadable.
    owner_keeps: Optional[bool] = None


class PortalAgentReport(BaseModel):
    """Report metadata for the agent page's Reports tab (#918 surface reused)."""
    id: str
    report_type: Optional[str] = None
    title: Optional[str] = None
    display_hint: Optional[str] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    created_at: Optional[str] = None


class PortalAgentReports(BaseModel):
    agent_name: str
    reports: list[PortalAgentReport] = Field(default_factory=list)


class PortalChatArrival(BaseModel):
    """The newest unread arrival in a chat (ent#610 D5), for the Inbox preview.

    ``kind`` is ``message`` (an agent message) or ``deliverable`` (a report
    addressed to the viewer). ``excerpt`` is plain text, markdown stripped, at
    most 160 chars (a deliverable's is its title). ``outcome`` is ``done`` /
    ``failed`` only for a platform-written run-completion message — read from
    the ``source`` marker, never the body — else null.

    Deliberately NO ``cost`` / ``execution_id``: AC 7 — nothing #610 adds
    projects run cost or execution detail to a Workspace viewer.
    """
    kind: str
    id: str
    at: Optional[str] = None
    excerpt: Optional[str] = None
    outcome: Optional[str] = None


class PortalChatStateEntry(BaseModel):
    """One chat's per-viewer state (ent#359). ``kind`` is ``thread`` (a portal
    session) or ``room`` (a multi-agent room) — two independent id spaces, so
    both fields are needed to address a chat.

    ``latest`` / ``first_unread_message_id`` (ent#610) are filled only by
    ``GET /chat-state?previews=true`` and only for a thread with unread
    arrivals; the route drops None fields, so without previews the payload is
    exactly the ent#359 shape."""
    kind: str
    id: str
    starred: bool = False
    unread: int = 0
    latest: Optional[PortalChatArrival] = None
    first_unread_message_id: Optional[str] = None


class PortalChatState(BaseModel):
    """The signed-in viewer's star + unread state across every chat (ent#359).

    One call rather than a field on each list: threads and rooms are served by
    different endpoints (and live in different repos), and the sidebar has to
    order them together.
    """
    chats: list[PortalChatStateEntry] = []
    # trinity-enterprise#1010: the instant this state was read. The client sends
    # it back as the read write's `through` when it has rendered nothing newer.
    as_of: Optional[str] = None


class PortalChatRead(BaseModel):
    """Body of `POST /chat-state/{kind}/{id}/read` (trinity-enterprise#1010).

    ``through`` is the newest instant the client actually held for this chat —
    the `as_of` of the state it was shown, or the newest message it rendered.
    The cursor moves there (clamped to now, never backwards), so an arrival
    after the client's last fetch still counts as unread. Omitted, or no body,
    the cursor moves to now: the meaning before #1010."""
    through: Optional[str] = None


class PortalSearchResult(BaseModel):
    """One matching conversation from a cross-chat search."""
    agent_name: str
    session_id: str
    title: Optional[str] = None
    snippet: Optional[str] = None            # excerpt around the match (or title)
    last_message_at: Optional[str] = None


class PortalSearchResults(BaseModel):
    """Cross-agent search over a client's conversations (newest-active first)."""
    query: str
    results: list[PortalSearchResult]


class PortalDocument(BaseModel):
    """A file a rostered agent has shared, downloadable by the client."""
    id: str
    filename: str
    size_bytes: int
    mime_type: Optional[str] = None
    download_url: str
    created_at: Optional[str] = None


class PortalDocuments(BaseModel):
    """The documents a rostered agent has made available to the client."""
    agent_name: str
    documents: list[PortalDocument]


class PortalUpload(BaseModel):
    """Result of a client → agent file upload (landed in the agent inbox)."""
    filename: str
    size_bytes: int
    path: str


class PortalUploadItem(BaseModel):
    """A file the client has previously uploaded to the agent (their inbox)."""
    filename: str
    size_bytes: int
    uploaded_at: Optional[str] = None
    # #2582 — guessed from the extension by `_read_inbox`, because a client
    # upload has no DB row to carry a detected type. Declaring it here is what
    # makes it reach the client at all: the route's `response_model` silently
    # strips undeclared keys, so `PortalRailFiles.vue`'s `<FileIcon :mime>` has
    # been rendering the generic icon unconditionally since it shipped.
    mime_type: Optional[str] = None


class PortalUploads(BaseModel):
    """The files a client has sent to an agent — so they can review what they sent."""
    agent_name: str
    uploads: list[PortalUploadItem]


class PortalRatingRequest(BaseModel):
    """One click on a message or a deliverable (ent#366).

    `comment` is optional and only meaningful on a negative rating — it is the
    box that opens under a thumbs-down. Capped here as well as at the service,
    because this is the boundary a client writes to.
    """
    target_kind: str                  # 'message' | 'deliverable'
    target_id: str = Field(..., max_length=128)
    rating: str                       # 'up' | 'down'
    comment: Optional[str] = Field(None, max_length=2000)


class PortalRatingResult(BaseModel):
    """What was recorded, and whether the words went anywhere further."""
    target_kind: str
    target_id: str
    rating: str
    comment_recorded: bool
    rated_at: Optional[str] = None
    # ent#366 AC #6: absent the capture-feedback skill the rating still records
    # and this says so, so the UI can thank the person honestly instead of
    # implying a follow-up that will not happen.
    capture_feedback: Optional[str] = None   # 'dispatched' | 'already_dispatched' | 'skill_not_installed' | None


class PortalHistoryMessage(BaseModel):
    """One persisted turn in a client↔agent conversation."""
    # ent#366: the row's own id, so a thumb has something to point at. Optional
    # because a message composed client-side during a live turn has no row yet.
    id: Optional[str] = None
    role: str                       # 'user' | 'assistant'
    content: str
    # #3063: no `cost`. The row stores it, but a turn's cost is never a
    # Workspace field — the viewer may be an external client and the contract
    # excludes costs outright (the Work projection's rule). Undeclared here, the
    # route's `response_model` strips it for every principal; nothing in the
    # client read it.
    created_at: Optional[str] = None
    # The caller's OWN rating of this message, if any — never anyone else's.
    # Present so a reload shows the thumb the person already gave.
    my_rating: Optional[str] = None  # 'up' | 'down' | None
    # ent#534: `'voice'` for a turn spoken in a Workspace voice call (NULL/None
    # for a typed one), and the call it belongs to — the chat folds one call's
    # rows into a single collapsed block keyed on this id.
    source: Optional[str] = None
    voice_call_id: Optional[str] = None
    # #3265: the files a user turn carried, so a reload shows them on the
    # message. None for every other row.
    attachments: Optional[list[PortalMessageAttachment]] = None
    # trinity-enterprise#631: on the reader's OWN message, the people it tagged
    # and whether each has read it. None on every other row.
    tags: Optional[list[PersonTagState]] = None
    # #3166: the turn that wrote this row, so the client can take its own reply
    # off a thread another turn is also writing to, and place each reply under
    # its own question. The caller already holds these ids (the dispatch
    # response, `in_flight_execution_id`, `last_turn_outcome`); NULL on rows
    # written before the column existed and on rows no turn wrote (reports).
    execution_id: Optional[str] = None
    # trinity-enterprise#754: on an agent reply, its turn went through without
    # approval because the asker IS the approver (ent#752's self-approved
    # record), and whether the viewer is that person. Booleans only — derived
    # server-side; false on questions and rows no turn wrote.
    gate_self_approved: bool = False
    gate_self_approved_by_viewer: bool = False


class PortalTurnOutcome(BaseModel):
    """Why the last turn on this thread ended badly (#2320).

    A turn that fails before or at start persists no assistant message and
    clears its in-flight marker, so the client sees a thread that looks idle and
    reports "we've lost track of this turn" — for a turn the backend diagnosed
    precisely. This is that diagnosis, in the only form a client may receive it.

    ``message`` is client-safe by construction: every producer is a
    ``ClientPortalError`` detail already authored as client copy, and the one
    uncategorised path substitutes a fixed sentence. The raw
    ``schedule_executions.error`` text is never carried here.

    ``retryable`` is decided at the raise site and answers exactly one question:
    is re-sending guaranteed to be wrong? It is True only where nothing reached
    the agent, so nothing was billed — the case the #2120/#2133 no-Retry rule
    was never about.
    """
    execution_id: str
    category: str          # see PORTAL_FAILURE_CATEGORIES in service.py
    message: str
    retryable: bool = False


class PortalHistory(BaseModel):
    """A client's persisted conversation with a rostered agent (oldest-first).
    ``session_id`` is the thread these messages belong to (None for an empty or
    never-started conversation)."""
    agent_name: str
    session_id: Optional[str] = None
    messages: list[PortalHistoryMessage]
    # ent#286: set when a turn is running on this thread RIGHT NOW. A client
    # that reloaded mid-turn subscribes to this id to reattach to the live
    # stream instead of showing a thread that looks finished.
    in_flight_execution_id: Optional[str] = None
    # #2214: how long the reattaching client may honestly keep waiting for that
    # turn — the in-flight marker's REMAINING TTL in seconds, measured at this
    # read (the budget was fixed at dispatch, so a fresh full budget here would
    # over-wait by the turn's elapsed time). None when nothing is in flight or
    # the TTL is unreadable; the client then falls back. Optional and additive —
    # declared here because the route's `response_model` strips undeclared
    # fields, so without this line the budget would silently never leave the
    # server.
    in_flight_wait_budget_seconds: Optional[int] = None
    # #2320: the last turn's failure, when it failed. Present only while the
    # record lives (15 min) and only for a turn that ended badly — a thread
    # whose last turn answered carries None. Declared here for the same reason
    # the budget above is: an undeclared key is stripped by `response_model` and
    # never reaches the client.
    last_turn_outcome: Optional[PortalTurnOutcome] = None
    # #2694: the window is counted in typed turns and bounded by a row ceiling;
    # True when the ceiling cut rows off the OLD end, so the client can say
    # "earlier messages aren't shown" instead of rendering a thread that
    # silently starts mid-call. Declared for the same reason as the two above.
    # Superseded by `has_earlier`; kept one release for tabs on the old client.
    truncated: bool = False
    # trinity-enterprise#594: rows older than the first message exist (whether
    # the ceiling or the typed-turn count cut them), and the opaque `?before=`
    # cursor that reads the next older page (None when there is none).
    has_earlier: bool = False
    next_before: Optional[str] = None


# --- Operator controls over a signed-in client (ent#281) ----------------------

class PortalClientState(BaseModel):
    """One client of an agent, with the operator controls' current state.

    Deliberately carries no `active_sessions` count: portal sessions are
    stateless JWTs with no server-side store, so a count would be a guess. What
    is knowable is honest here — when they were last active, and whether the
    durable block is on.
    """
    email: str
    shared_at: Optional[str] = None
    last_active: Optional[str] = None
    message_count: int = 0
    blocked: bool = False
    blocked_at: Optional[str] = None
    blocked_by_email: Optional[str] = None
    block_reason: Optional[str] = None
    # Absent when Redis is unavailable — the same condition under which a
    # log-out would not have landed. Not a claim that no revoke ever happened.
    sessions_revoked_at: Optional[str] = None


class PortalClientRoster(BaseModel):
    agent_name: str
    clients: list[PortalClientState]


class PortalBlockRequest(BaseModel):
    """Optional operator note recorded with the block (why they were barred)."""
    reason: Optional[str] = None


class PortalLogoutResult(BaseModel):
    """``revoked=False`` means the cutoff did NOT land (Redis down) and the
    client's session is still live — reported rather than hidden behind a 200."""
    email: str
    revoked: bool


class PortalBlockResult(BaseModel):
    email: str
    blocked: bool
    # False ⇒ the durable block is in place but live sessions were not killed;
    # the client stays signed in until their token expires.
    sessions_revoked: bool = False
    reason: Optional[str] = None


class PortalUnblockResult(BaseModel):
    email: str
    blocked: bool
    # False ⇒ there was nothing to lift; the call changed nothing.
    was_blocked: bool
