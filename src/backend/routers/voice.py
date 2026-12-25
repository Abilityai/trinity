# mcp: none — browser voice sessions and the voice settings of the UI; an agent speaks through send_voice_reply / call_user
"""
Voice chat routes for Trinity backend (VOICE-001).

Provides real-time voice conversations with agents via Gemini Live API.
Endpoints:
  POST /api/agents/{name}/voice/start - Initialize voice session
  POST /api/agents/{name}/voice/stop  - End voice session and save transcript
  WS   /ws/voice/{voice_session_id}   - Audio streaming bridge (audio + tool_call + tool_result)

The socket authenticates with the single-use ticket the start response carries,
sent as its first frame (trinity-enterprise#595, `services/voice_auth_service.py`);
no session token appears in any URL.
"""

import asyncio
import base64
import json
import logging
import types

from fastapi import APIRouter, Depends, HTTPException, Response, WebSocket, WebSocketDisconnect

from models import (
    DEFAULT_CANVAS_ID,
    User,
    VoiceStartRequest,
    VoiceStartResponse,
    VoiceStopRequest,
    VoiceStopResponse,
)
from dependencies import (
    get_current_user, get_authorized_agent, get_owned_agent, assert_owns_or_admin,
    require_interactive, workspace_route,
)
from database import db
from config import VOICE_ENABLED, DEFAULT_VOICE_NAME, GEMINI_VOICE_NAMES
from services import canvas_service
from services.chat_persistence_service import is_gate_message
from services.gemini_voice import voice_service, WORKSPACE_PANEL_INSTRUCTIONS
from services.agent_auth import agent_httpx_client
from services.docker_service import get_agent_container
from services.platform_audit_service import platform_audit_service, AuditEventType
from services.runtime_secret_scrub import get_staged_values, scrub_text
from services.voice_auth_service import (
    CLOSE_FORBIDDEN,
    CLOSE_NOT_FOUND,
    MSG_NOT_OWNER,
    MSG_SESSION_GONE,
    ORIGIN_OPERATOR,
    START_UNAVAILABLE_DETAIL,
    VoiceAuthRefused,
    VoiceTicketIssueError,
    authenticate_voice_socket,
    issue_voice_ticket,
    refuse_voice_socket,
)
from utils.person_label import recorded_email
from db.write_params import ChatMessageFields

logger = logging.getLogger(__name__)

router = APIRouter(tags=["voice"])


# ── REST Endpoints ───────────────────────────────────────────────────────────

@router.post("/api/agents/{name}/voice/start", response_model=VoiceStartResponse)
async def voice_start(
    request: VoiceStartRequest,
    response: Response,
    current_user: User = Depends(require_interactive),
    name: str = Depends(get_authorized_agent),
):
    """Initialize a voice session with an agent.

    1. Loads the agent's voice system prompt
    2. Summarizes prior chat history for context
    3. Creates a voice session ready for WebSocket connection
    4. Issues the socket's single-use ticket for that session and this caller
       (trinity-enterprise#595) — which is why only an interactive session may
       start: a credential minter is stricter than what it mints (§2.8).
    """
    if not VOICE_ENABLED:
        raise HTTPException(status_code=503, detail="Voice chat is disabled")
    if not voice_service.is_available():
        raise HTTPException(status_code=503, detail="GEMINI_API_KEY not configured")

    # Get or create the chat session
    if request.session_id:
        chat_session = db.get_chat_session(request.session_id)
        # The call continues the caller's own chat with this agent (an admin's,
        # any on it): the rule `/stop` holds the voice session to (#600), with
        # one answer for a session that is missing or not theirs.
        if not chat_session or chat_session.agent_name != name:
            raise HTTPException(status_code=404, detail="Chat session not found")
        try:
            assert_owns_or_admin(current_user, chat_session.user_id)
        except HTTPException:
            raise HTTPException(status_code=404, detail="Chat session not found")
        chat_session_id = chat_session.id
    else:
        chat_session = db.get_or_create_chat_session(
            agent_name=name,
            user_id=current_user.id,
            user_email=current_user.email or current_user.username,
        )
        chat_session_id = chat_session.id

    # Build the system prompt
    voice_prompt = await _get_voice_system_prompt(name)
    context_summary = _build_context_summary(chat_session_id)

    combined_prompt = voice_prompt
    if context_summary:
        combined_prompt += f"\n\n## Conversation so far:\n{context_summary}"
    if request.workspace_mode:
        combined_prompt += WORKSPACE_PANEL_INSTRUCTIONS

    voice_name = request.voice_name or _get_voice_name(name)

    try:
        session = await voice_service.create_session(
            agent_name=name,
            chat_session_id=chat_session_id,
            user_id=current_user.id,
            user_email=recorded_email(current_user),
            system_prompt=combined_prompt,
            voice_name=voice_name,
            workspace_mode=request.workspace_mode,
        )
    except RuntimeError:
        # The session could not be persisted (Redis down): words, not the
        # exception text, and no id the socket would refuse.
        logger.error("voice start: the session could not be stored for %s", name)
        raise HTTPException(status_code=503, detail=START_UNAVAILABLE_DETAIL)

    try:
        credential = await issue_voice_ticket(
            current_user, session.session_id,
            origin=ORIGIN_OPERATOR, remove_session=voice_service.remove_session,
        )
    except VoiceTicketIssueError:
        raise HTTPException(status_code=503, detail=START_UNAVAILABLE_DETAIL)

    response.headers["Cache-Control"] = "no-store"
    return VoiceStartResponse(
        voice_session_id=session.session_id,
        websocket_url=f"/ws/voice/{session.session_id}",
        chat_session_id=chat_session_id,
        **credential,
    )


@router.post("/api/agents/{name}/voice/stop", response_model=VoiceStopResponse)
async def voice_stop(
    request: VoiceStopRequest,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
):
    """End a voice session and save the transcript to chat messages."""
    # Ownership gate (#600): the path agent and the JWT user must both match
    # the session before any mutation happens — otherwise any authenticated
    # user with access to ANY agent could end and persist a transcript onto
    # someone else's session by passing its 128-bit id in the body.
    preview = await voice_service.get_session(request.voice_session_id)
    if not preview:
        raise HTTPException(status_code=404, detail="Voice session not found")
    if preview.agent_name != name:
        raise HTTPException(status_code=403, detail="Voice session does not belong to this agent")
    assert_owns_or_admin(current_user, preview.user_id, detail="Not authorized for this voice session")

    session = await voice_service.end_session(request.voice_session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Voice session not found")

    # Save transcript as chat messages. A Workspace call (ent#534) persists
    # turn by turn on the worker holding the live socket and is closed there;
    # this route only ends it — a `/stop` that lands on the OTHER worker holds
    # a reconstructed session with no transcript and must write nothing.
    messages_saved = 0
    if not getattr(session, "portal_session_id", None) and await _claim_save(session.session_id):
        messages_saved = _save_transcript(session)
    else:
        # #2694: a `/stop` that lands BEFORE the socket closes ends the session
        # here, so the bridge's `finally` gets None back. The bridge releases
        # its own lease unconditionally now (#2700), so this is not a second
        # live clear path — the Workspace UI never calls it (`restStop: false`)
        # — but it stays because it is idempotent, owner-matched, and reachable
        # by a direct API client. What it is NOT is durable while that bridge is
        # still up: the bridge's renewer re-arms the lease within a tick, so the
        # thread reopens only once the socket is actually gone (then the
        # bridge's own release fires). Bounded like every other live-bridge
        # residual by the renewer's `cap + slack` lifetime.
        from client_portal.voice import clear_voice_call_active
        clear_voice_call_active(getattr(session, "portal_session_id", None),
                                owner=request.voice_session_id)

    # Clean up
    await voice_service.remove_session(request.voice_session_id)

    return VoiceStopResponse(
        transcript=[
            {"role": entry.role, "text": entry.text}
            for entry in session.transcript
        ],
        messages_saved=messages_saved,
        duration_seconds=session._duration_seconds,
    )


@router.get("/api/agents/{name}/voice/status")
async def voice_status(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
):
    """Check voice chat availability for an agent."""
    return {
        "enabled": VOICE_ENABLED,
        "available": voice_service.is_available(),
        "voice_prompt_set": bool(db.get_voice_system_prompt(name)),
    }


@router.get("/api/agents/{name}/voice/{session_id}/panel")
@workspace_route("the Workspace voice call shows the live canvas beside the conversation")
async def get_voice_panel(
    session_id: str,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
):
    """Return the canvas a workspace voice session draws on (ent#536).

    The voice panel IS the agent's default canvas, so this is the canvas row —
    the same blocks the Canvas tab renders — not an in-memory copy. Returns an
    empty canvas shape (not 404) when the session has ended or nothing has been
    drawn yet, so the poll loop never raises during the teardown window.
    """
    session = await voice_service.get_session(session_id)
    if not session:
        return canvas_service.empty_canvas(name)
    if session.agent_name != name:
        raise HTTPException(status_code=403, detail="Session does not belong to this agent")
    assert_owns_or_admin(current_user, session.user_id, detail="Not authorized for this voice session")
    canvas = db.get_agent_canvas(name, DEFAULT_CANVAS_ID)
    if not canvas:
        return canvas_service.empty_canvas(name)
    return canvas_service.decorate([canvas], name)[0]


@router.get("/api/agents/{name}/voice/prompt")
async def get_voice_prompt(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
):
    """Get the agent's voice system prompt."""
    prompt = db.get_voice_system_prompt(name)
    return {"voice_system_prompt": prompt}


@router.put("/api/agents/{name}/voice/prompt")
async def set_voice_prompt(
    name: str = Depends(get_owned_agent),
    current_user: User = Depends(get_current_user),
    body: dict = None,
):
    """Set the agent's voice system prompt (owner-only, like `voice/name`)."""
    prompt = (body or {}).get("voice_system_prompt", "")
    db.set_voice_system_prompt(name, prompt)
    return {"ok": True, "voice_system_prompt": prompt}


@router.get("/api/agents/{name}/voice/name")
async def get_voice_name(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
):
    """Get the agent's persisted voice + the selectable voice list (#28)."""
    return {
        "voice_name": db.get_voice_name(name),
        "available_voices": list(GEMINI_VOICE_NAMES),
        "default_voice": DEFAULT_VOICE_NAME,
    }


@router.put("/api/agents/{name}/voice/name")
async def set_voice_name(
    name: str = Depends(get_owned_agent),
    current_user: User = Depends(get_current_user),
    body: dict = None,
):
    """Set the agent's persisted voice (owner-only) (#28).

    Validates against the canonical GEMINI_VOICE_NAMES set (400 on unknown). An
    empty/None value clears the override, reverting to DEFAULT_VOICE_NAME.
    """
    voice_name = (body or {}).get("voice_name")
    if voice_name in (None, ""):
        db.set_voice_name(name, None)
        return {"ok": True, "voice_name": db.get_voice_name(name)}
    if voice_name not in GEMINI_VOICE_NAMES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown voice '{voice_name}'. Allowed: {', '.join(GEMINI_VOICE_NAMES)}",
        )
    db.set_voice_name(name, voice_name)
    return {"ok": True, "voice_name": voice_name}


# ── WebSocket Handler ────────────────────────────────────────────────────────

@router.websocket("/ws/voice/{voice_session_id}")
async def voice_websocket(
    websocket: WebSocket,
    voice_session_id: str,
):
    """
    WebSocket audio bridge: Browser ↔ Backend ↔ Gemini Live API.

    Client sends: {"type": "auth", "ticket": "<websocket_ticket>"}   (first frame only)
                  {"type": "audio", "data": "<base64 PCM 16kHz mono>"}
    Server sends: {"type": "auth_ok"}                                (before any media)
                  {"type": "audio", "data": "<base64 PCM 24kHz mono>"}
                  {"type": "transcript", "role": "user|assistant", "text": "..."}
                  {"type": "status", "state": "connecting|listening|speaking|ended"}
                  {"type": "task", "state": "started|finished|failed", "task_id": "t1", "label": "...", "running": 1}

    Admission (trinity-enterprise#595): the transport is accepted first, because
    the credential arrives in the first frame, never in the URL. Then
    authentication (4001), then the session lookup (4004), then the owner gate
    (4003), then `auth_ok`, then the provider. Every refusal sends a `status`
    frame with words before it closes.
    """
    await websocket.accept()

    # ent#534 review: the caller is authenticated BEFORE the session is looked
    # up, so an unauthenticated caller cannot use 4004-vs-4001 to learn whether
    # a session id exists. A ticket minted for another session is refused here.
    try:
        user = await authenticate_voice_socket(websocket, voice_session_id)
    except VoiceAuthRefused as refused:
        await refuse_voice_socket(websocket, refused)
        return

    # trinity-enterprise#1046: a Direct call shares this door and everything above it.
    # Its session is the person's alone, with no admin attach: the socket speaks a
    # person's private turns, and their thread is theirs.
    from services import direct_voice_service
    if voice_session_id.startswith(direct_voice_service.DIRECT_PREFIX):
        direct = direct_voice_service.get_session(voice_session_id)
        if not direct:
            await refuse_voice_socket(websocket, VoiceAuthRefused(
                CLOSE_NOT_FOUND, MSG_SESSION_GONE, "Voice session not found"))
            return
        if user.id != direct.user_id:
            logger.warning("voice_ws: user_id=%s refused on a Direct call owned by user_id=%s",
                           user.id, direct.user_id)
            await refuse_voice_socket(websocket, VoiceAuthRefused(
                CLOSE_FORBIDDEN, MSG_NOT_OWNER, "Not authorized for this voice session"))
            return
        # trinity-enterprise#595: the transport was accepted before the auth
        # frame; the client starts its microphone only on this.
        try:
            await websocket.send_json({"type": "auth_ok"})
        except Exception:  # noqa: BLE001 — the client left before the call began
            logger.info("Direct call socket closed before authentication was acknowledged: %s",
                        voice_session_id)
            direct_voice_service.discard_session(voice_session_id)
            return
        from client_portal.router import direct_call_stream
        from services.docker_service import get_agent_runtime
        await direct_voice_service.run_bridge(
            websocket, direct, stream_attach=direct_call_stream,
            runtime=get_agent_runtime(direct.agent_name),
        )
        return

    session = await voice_service.get_session(voice_session_id)
    if not session:
        await refuse_voice_socket(websocket, VoiceAuthRefused(
            CLOSE_NOT_FOUND, MSG_SESSION_GONE, "Voice session not found"))
        return

    # Ownership gate (#600): the authenticated user must own the voice session,
    # or be admin. The start routes only ever issue a ticket for the caller's
    # own new session; this stays as defence in depth.
    try:
        assert_owns_or_admin(user, session.user_id, detail="Not authorized for this voice session")
    except HTTPException:
        logger.warning(
            "voice_ws ownership rejected: user_id=%s tried to attach to session owned by user_id=%s",
            user.id, session.user_id,
        )
        await refuse_voice_socket(websocket, VoiceAuthRefused(
            CLOSE_FORBIDDEN, MSG_NOT_OWNER, "Not authorized for this voice session"))
        return

    # Callbacks that forward Gemini output to the browser WebSocket
    async def on_audio_out(audio_bytes: bytes):
        try:
            await websocket.send_json({
                "type": "audio",
                "data": base64.b64encode(audio_bytes).decode("ascii"),
            })
        except Exception:
            pass

    async def on_transcript(role: str, text: str):
        try:
            await websocket.send_json({
                "type": "transcript",
                "role": role,
                "text": text,
            })
        except Exception:
            pass

    async def on_status(state: str):
        frame = {"type": "status", "state": state}
        if state == "ended":
            # ent#534: never a silent drop — the surface is told WHY the call
            # ended (cap / error / provider_closed; absent when the person did).
            frame["reason"] = getattr(session, "end_reason", None)
            frame["message"] = getattr(session, "end_message", None)
        try:
            await websocket.send_json(frame)
        except Exception:
            pass

    # ent#534: a Workspace call writes each spoken turn into its thread as it
    # completes, on THIS worker (the one holding the live provider socket).
    portal_session_id = getattr(session, "portal_session_id", None)
    on_turn = None
    marker_renew_task = None
    if portal_session_id:
        from client_portal.voice import persist_voice_turn
        # #2700: the marker names are hoisted HERE, before the `try` — an import
        # inside the `finally` is itself a path that can skip the release and
        # replace the in-flight exception. Still inside the `if` so a non-portal
        # (Agent Detail / VoIP) bridge never imports `client_portal`, and every
        # use site below therefore sits under an `if portal_session_id:` too.
        from client_portal.voice import (
            VOICE_MARKER_LEASE_SECONDS,
            VOICE_MARKER_SLACK_SECONDS,
            clear_voice_call_active,
            mark_voice_call_active,
            persist_voice_call_end,
            renew_voice_call_marker,
        )

        async def on_turn(role: str, text: str):
            persist_voice_turn(session, role, text)

    async def on_tool_call(tool_name: str, args: dict):
        try:
            await websocket.send_json({
                "type": "tool_call",
                "tool": tool_name,
                "args": args,
            })
        except Exception:
            pass
        asyncio.create_task(platform_audit_service.log(
            event_type=AuditEventType.EXECUTION,
            event_action="voice_tool_call",
            source="api",
            actor_user=types.SimpleNamespace(id=user.id, email=user.email),
            target_type="agent",
            target_id=session.agent_name,
            details={"tool": tool_name, "prompt_preview": str(args.get("prompt", ""))[:100]},
        ))

    async def on_tool_result(tool_name: str, result: str):
        try:
            await websocket.send_json({
                "type": "tool_result",
                "tool": tool_name,
                "result_preview": result[:200],
            })
        except Exception:
            pass

    # ent#551: a background task's lifecycle — started / finished / failed —
    # so the orb can show work in flight across turns, distinct from the
    # per-call amber badge, and the canvas column can refetch when it lands.
    async def on_task_event(event: dict):
        try:
            await websocket.send_json({"type": "task", **event})
        except Exception:
            pass

    # The provider connection starts only after `auth_ok` (trinity-enterprise#595),
    # inside the `try` below, so a client that leaves before the acknowledgement
    # still reaches the close-out and the lease release.
    gemini_task = None

    try:
        # #2700: the party that opens the effect closes it. The lease is armed
        # HERE — the first statement inside the `try` whose `finally` releases
        # it, which is the only placement structurally guaranteed to pair — and
        # renewed while this bridge lives, never past the call's own cap.
        if portal_session_id:
            mark_voice_call_active(portal_session_id, VOICE_MARKER_LEASE_SECONDS,
                                   owner=voice_session_id)
            marker_renew_task = asyncio.create_task(renew_voice_call_marker(
                portal_session_id,
                owner=voice_session_id,
                max_seconds=int(getattr(session, "max_duration", 0) or 0) + VOICE_MARKER_SLACK_SECONDS,
            ))

        # trinity-enterprise#595: the client starts its microphone only on this.
        try:
            await websocket.send_json({"type": "auth_ok"})
        except Exception:  # noqa: BLE001 — the client left; the `finally` closes out
            logger.info("Voice WebSocket closed before authentication was acknowledged: %s", voice_session_id)
            return

        # Start the Gemini connection in a background task
        gemini_task = asyncio.create_task(
            voice_service.connect_and_stream(
                voice_session_id,
                on_audio_out=on_audio_out,
                on_transcript=on_transcript,
                on_status=on_status,
                on_tool_call=on_tool_call,
                on_tool_result=on_tool_result,
                on_turn=on_turn,
                on_task_event=on_task_event,
            )
        )

        # Forward audio from browser to Gemini
        while True:
            data = await websocket.receive_text()
            try:
                msg = json.loads(data)
                if msg.get("type") == "audio" and msg.get("data"):
                    audio_bytes = base64.b64decode(msg["data"])
                    await voice_service.send_audio(voice_session_id, audio_bytes)
                elif msg.get("type") == "end":
                    break
                elif msg.get("type") == "auth":
                    # Identity is fixed at admission; a second credential ends
                    # the call rather than re-authenticating it. Not logged.
                    logger.warning("voice_ws: a repeated auth frame ended %s", voice_session_id)
                    break
            except (json.JSONDecodeError, Exception) as e:
                logger.warning(f"Invalid voice WS message: {e}")

    except WebSocketDisconnect:
        logger.info(f"Voice WebSocket disconnected: {voice_session_id}")
    finally:
        # #2700: stop renewing FIRST, before anything that can await, so a
        # renewer suspended at its `asyncio.sleep` can never tick again. It is
        # NOT a total ordering, and the honest bound is worth more than the
        # neat claim: `asyncio.to_thread` hands the Redis write to a worker
        # thread that cancellation does not reach, so a renewal already inside
        # that write can land AFTER the release below — re-arming the lease for
        # one TTL. It needs the renewer to be inside its ~1 ms `SET` at exactly
        # this instant AND that `SET` to outlast the whole close-out, so the
        # cost is a thread that keeps refusing typed turns for <= 60 s after a
        # call ends, self-healing, with the read still fail-OPEN. Recorded in
        # `workspace-voice-conversation.md` -> Known limits.
        if marker_renew_task is not None and not marker_renew_task.done():
            marker_renew_task.cancel()

        ended = None
        messages_saved = 0
        try:
            try:
                # End the session and persist the transcript
                ended = await voice_service.end_session(voice_session_id)
                if ended:
                    if getattr(ended, "portal_session_id", None):
                        # Workspace (ent#534): turns are already in the thread;
                        # close the call with its one summary row.
                        messages_saved = persist_voice_call_end(
                            ended, ended._duration_seconds, ended.end_reason, ended.end_message,
                        )
                    elif await _claim_save(voice_session_id):
                        messages_saved = _save_transcript(ended)
                    await voice_service.remove_session(voice_session_id)
            except Exception:
                # #2700: NOT BaseException — `CancelledError` still propagates.
                # A raising close-out used to skip the gemini cancel, the
                # `saved` frame and the close; the tail below is always reached
                # now, and so is the release.
                logger.exception("voice bridge: close-out failed for %s", voice_session_id)

            # Cancel Gemini task
            if gemini_task is not None and not gemini_task.done():
                gemini_task.cancel()
                try:
                    await gemini_task
                except (asyncio.CancelledError, Exception):
                    pass

            # ent#534: the `ended` status frame precedes this write, so a client that
            # reloads its thread on `ended` races the DB. `saved` is the frame to
            # reload on; it is sent after the rows exist and before the close.
            try:
                await websocket.send_json({
                    "type": "saved",
                    "messages_saved": messages_saved,
                    "duration_seconds": ended._duration_seconds if ended else 0.0,
                    "reason": getattr(ended, "end_reason", None) if ended else None,
                    "message": getattr(ended, "end_message", None) if ended else None,
                })
            except Exception:
                pass

            try:
                await websocket.close()
            except Exception:
                pass
        finally:
            # #2700: the release is the LAST thing the bridge does, on every
            # exit — unconditional, keyed on the `portal_session_id` local
            # captured before the `try` (never on `ended.portal_session_id`: an
            # `ended is None` return would re-strand the marker, the same
            # defect moved), owner-matched so a closing bridge cannot free a
            # newer call's thread, and synchronous so it also runs when this
            # `finally` is entered by cancellation.
            if portal_session_id:
                clear_voice_call_active(portal_session_id, owner=voice_session_id)


# ── Helper Functions ─────────────────────────────────────────────────────────

async def _get_voice_system_prompt(agent_name: str) -> str:
    """The agent's voice system prompt — see `services/voice_prompt_service.py`.

    Kept as a name on this module (tests and the Agent Detail path call it here);
    the resolver itself moved to a service for ent#534 so the Workspace's start
    route in `client_portal/` can share it without importing a router.
    """
    from services.voice_prompt_service import get_voice_system_prompt
    return await get_voice_system_prompt(agent_name)


def _get_voice_name(agent_name: str) -> str:
    """Resolve the agent's persisted Gemini voice (#28).

    Delegates to the DB accessor, which falls back to DEFAULT_VOICE_NAME ('Kore')
    when unset or invalid. A per-session override (VoiceStartRequest.voice_name)
    still takes precedence at the call site (see voice_start).
    """
    return db.get_voice_name(agent_name)


def _build_context_summary(chat_session_id: str) -> str:
    """Build a concise context summary from recent chat messages."""
    messages = db.get_chat_messages(chat_session_id, limit=20)
    if not messages:
        return ""

    # Simple truncation approach for MVP (no LLM summarization)
    lines = []
    total_chars = 0
    max_chars = 3000  # ~750 tokens

    for msg in messages:
        # trinity#3526: a held gated request and its notice are not conversation.
        if is_gate_message(msg):
            continue
        role_label = "User" if msg.role == "user" else "Assistant"
        # Truncate individual messages
        content = msg.content[:500] + "..." if len(msg.content) > 500 else msg.content
        line = f"{role_label}: {content}"

        if total_chars + len(line) > max_chars:
            break
        lines.append(line)
        total_chars += len(line)

    return "\n".join(lines)


async def _claim_save(voice_session_id: str) -> bool:
    """Cross-worker "who writes the transcript" claim (ent#534 review).

    `voice_service.claim_transcript_save` is a Redis SETNX; a service stub
    without it (the unit harness) claims trivially, as does a Redis error.
    """
    claim = getattr(voice_service, "claim_transcript_save", None)
    if claim is None:
        return True
    try:
        return bool(await claim(voice_session_id))
    except Exception:  # noqa: BLE001 — never lose a transcript to the guard
        return True


def _save_transcript(session) -> int:
    """Save voice transcript entries as ChatMessage rows (the Agent Detail path).

    Once per call (ent#534 review): both the WebSocket `finally` and `/stop`
    reach this, on the same worker or on two. An empty transcript writes
    nothing (a reconstructed cross-worker session is always empty); the
    in-process flag covers the same-worker double call; the Redis claim covers
    the cross-worker one.
    """
    saved = 0
    if not getattr(session, "transcript", None):
        return 0
    if getattr(session, "_transcript_saved", False) is True:
        return 0
    session._transcript_saved = True
    # ent#279: one staged-set read for the whole transcript; scrub each entry's
    # text before it lands in chat_messages.content.
    _staged = get_staged_values()
    for entry in session.transcript:
        try:
            db.add_chat_message(
                session_id=session.chat_session_id,
                agent_name=session.agent_name,
                user_id=session.user_id,
                user_email=session.user_email,
                role=entry.role,
                content=scrub_text(_staged, entry.text),
                fields=ChatMessageFields(
                    source="voice",
                ),
            )
            saved += 1
        except Exception as e:
            logger.error(f"Failed to save voice transcript entry: {e}")

    logger.info(f"Saved {saved} voice transcript messages for session {session.session_id}")
    return saved
