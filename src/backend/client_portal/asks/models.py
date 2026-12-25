"""Pydantic models for Workspace asks (ent#364). OSS core since ent#428."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class WorkspaceAsk(BaseModel):
    """One ask, as the addressee sees it.

    Deliberately NOT the whole queue row. An operator-queue item carries fields a
    client has no business reading — `context` is agent-authored and may hold
    execution ids, internal paths, whatever the agent put there — so this is an
    explicit projection rather than a dump with a blocklist. A field reaches the
    client because it is named here.
    """
    id: str
    agent_name: str
    kind: str                       # question | approval | alert | credential
    priority: str
    title: str
    question: str
    options: Optional[List[Any]] = None
    # trinity-enterprise#611: the exact action an approval asks this person to
    # approve. Agent-authored like `context`, but named here on purpose: it is the
    # thing being decided, and the prompt tells agents to put it here "so the
    # operator can verify what they are approving". `context` stays off.
    proposal: Optional[Dict[str, Any]] = None
    created_at: str
    expires_at: Optional[str] = None
    # pending | answered | dismissed | cancelled | expired (`dismissed`:
    # trinity-enterprise#748, the addressee chose not to answer). A listing carries pending asks,
    # plus — with `include_ended` — the ones that ended in the last 7 days
    # (trinity-enterprise#611); the ANSWER response projects the row it recorded.
    status: str
    # How the ask ended, COARSE on purpose (trinity-enterprise#611): `ended_by`
    # is `you` | `operator` | `someone_else` (ent#816) | `platform` (#3246) |
    # `agent` | `timeout`, never an
    # email (`agent`: the agent replaced it with a newer ask, #3247, or withdrew
    # it, trinity-enterprise#901 — `agent_ending` says which), and the operator's
    # cancel reason never crosses. `ended_at` is when it ended — None when the
    # platform does not know (a row that ended before the ledger), never the
    # time the ask was filed.
    ended_at: Optional[str] = None
    ended_by: Optional[str] = None
    # trinity-enterprise#816: an ask to a role several people fill is ONE row
    # delivered to each of them (`shared`); the first answer wins. The others
    # read `ended_by = someone_else` and `answered_by` — that co-addressee's
    # account name, else their address. Set ONLY for a co-addressee's answer:
    # an operator's ending stays the coarse `operator`, unnamed. Dismiss and
    # Discuss are refused on a shared ask (`shared_ask`) until they are per
    # person.
    answered_by: Optional[str] = None
    # abilityai/trinity-enterprise#1631: the channel an answer came through
    # ("Telegram"), on the viewer's own answer or a co-addressee's. None for
    # every other door, and for an operator's ending.
    answered_through: Optional[str] = None
    # trinity#3524: the viewer's OWN answer to an ask they answered (`ended_by
    # = you`) — the decision as `WorkspaceAskAnswered.answer` reads it, and
    # their note when they gave one; both excerpts. None on every other ask:
    # an operator's or a co-addressee's note never crosses.
    answer: Optional[str] = None
    answer_note: Optional[str] = None
    shared: bool = False
    chat_id: Optional[str] = None   # the thread it was attached to, when known
    # ent#734: raised BY the turn serving `chat_id` (draw it as a tile there),
    # as opposed to a background ask (schedule / loop / gate) whose `chat_id` is
    # Main only as the reply target and which renders in no chat.
    raised_in_turn: bool = False
    # trinity-enterprise#747: the chat this ask's addressee opened to discuss it,
    # when they did. Platform-written; Discuss on an ask that has one continues
    # it instead of opening a second.
    discussion_chat_id: Optional[str] = None
    # trinity-enterprise#981: the project a row the platform raised about this
    # person is attached to — `{id, task_id, event}` — from the platform-written
    # context keys only (stripped from agent content at both ingestion
    # boundaries); None when the row carries no project.
    project: Optional[Dict[str, Any]] = None
    # #2915: what the platform last established about the agent's own copy of
    # this ask, COARSE on purpose — `confirmed | changed | closed | unconfirmed`.
    # A client never sees the reason (it names the operator's infrastructure)
    # nor a poller timestamp. `aging` is the operator's configured bound.
    sync: str = "unconfirmed"
    aging: bool = False
    # #3242: an approval decided only by its options (platform-minted — a skill
    # gate). The surface hides the "Something else" chip, which the sink would
    # refuse (`not_off_menu`). Says nothing else about the gate.
    decided_by_options: bool = False
    # trinity-enterprise#755: the gated-skill approval card's platform view
    # (`skill_gate_service.card_view`) — the skills and their descriptions, who
    # asked, who it waits on, and how the request ended. Platform-computed from
    # the gate's record, for an ask the gate raised; None otherwise. Execution
    # ids are filled for a platform viewer only.
    gate: Optional[Dict[str, Any]] = None
    # ent#430 AC #5: whether answering this ask sets work in motion, so a
    # surface can say "answered" without implying the agent started working.
    # Populated only on the ANSWER response — a pending ask has not been
    # answered, so the question does not arise, and defaulting it to False on a
    # listing would read as "answering this does nothing".
    resume_requested: Optional[bool] = None
    # #3247: the two ends of an agent's replace, each the OTHER ask's
    # `request_id` and nothing else about it — and only when this ask's
    # addressee could already see that ask (`service._linked_request_id`).
    replaces: Optional[str] = None
    replaced_by: Optional[str] = None
    # abilityai/trinity-enterprise#1367: an alert raised again — when the
    # condition was FIRST raised and how many times (>= 2), the same two facts
    # an operator reads, whoever the alert now reaches. They name no earlier
    # ask (`replaces` keeps its own rule); `created_at` stays this copy's own
    # filing time.
    first_raised_at: Optional[str] = None
    raise_count: Optional[int] = None
    # trinity-enterprise#901: which ending the agent authored — `replaced` |
    # `withdrawn` | None — derived once server-side from the raw row
    # (`ask_service.agent_ending_kind`), never inferred from `replaced_by`,
    # which the projection withholds when the addressee cannot see the
    # successor. `ending_reason` is the agent's one-line reason, set ONLY for
    # a withdraw: agent text like `title`, for the person who was asked. The
    # operator's cancel reason, a platform ending's token and a timeout never
    # cross.
    agent_ending: Optional[str] = None
    ending_reason: Optional[str] = None
    # trinity-enterprise#1066: for a `credential` ask, the NAME of the
    # environment variable the person is filling — the one context key this
    # projection forwards, because it is what the secret field is labelled
    # with. Never a value: the value goes to the agent's environment and to
    # nothing a reader sees.
    credential_name: Optional[str] = None
    # abilityai/trinity-enterprise#1108 AC #4: the answer wake's status, plain —
    # `pending` ("agent not yet woken": the answer landed, the agent was not
    # running, its next start picks it up) | `woken` | None (no wake owed).
    wake_state: Optional[str] = None
    # trinity-enterprise#1109: where the value LANDS when that is not the
    # asking agent — `{agent_name, host}` in plain words for the field's
    # caption. Never the name of the variable that holds the asking agent's
    # key to that instance.
    credential_destination: Optional[Dict[str, str]] = None
    # trinity-enterprise#1134: where the ask went, as the reader is told —
    # `{"kind": "project", "seat": "steward" | "creator"}` on an ask addressed
    # `to: project` (which rule picked this reader), None on every other ask.
    # The same field carries `{"kind": "operators", "reason": …}` on a
    # `WorkspaceAskNotice`; ent#1135's room line reads it in this shape.
    destination: Optional[Dict[str, str]] = None
    # trinity-enterprise#1437: what THIS viewer's answer will do, for the
    # agent's owner or an admin signed in with their platform account only —
    # `{"code": "approver", "option", "source", "reply"}` (the option that runs
    # the proposal with owner-level access), `{"code": "limited", "reason"}` or
    # `{"code": "no_wake"}`; None for everyone else and every ended ask.
    approval_run: Optional[Dict[str, Any]] = None
    # trinity-enterprise#1749: `{"text", "options"}` — the answers THIS viewer
    # may not give on a pending platform request and what they read instead
    # (`ask_service.withheld_answer`); None for everyone else.
    not_approvable: Optional[Dict[str, Any]] = None


class WorkspaceAskNotice(BaseModel):
    """trinity-enterprise#1134 (AC4): an ask a chat's own turn raised that fell
    to the operators — nobody is assigned as primary and the owner cannot
    stand in. One row in THAT chat's read, for the chat's owner only.

    Content-free on purpose: the person in the chat is not the ask's
    addressee, so no title, question, options, proposal or context — only what
    kind of ask, its state, when, and where it went and why. `notice` is
    required (never defaulted) so a full ask can never validate as a notice in
    the route's response union."""
    notice: Literal[True]
    id: str
    agent_name: str
    kind: str
    status: str
    created_at: str
    chat_id: str
    # `{"kind": "operators", "reason": "owner_no_email" | "no_owner"}`; the
    # reason is absent when the ownership row could not be read at raise time.
    destination: Dict[str, str]


class WorkspaceAskAnswer(BaseModel):
    """An answer from the addressee.

    `response` is the DECISION — the chosen option or the typed answer — and it
    is what the agent reads: the sync write-back copies it to the queue file
    verbatim and the ent#329 resume framing presents it as "the answer".
    `response_text` is an optional free-text NOTE riding alongside a decision;
    it cannot stand alone (#2375: the Workspace panel used to post a typed
    answer as `response_text`, the service coerced the missing `response` to
    "", and the agent read an empty answer). Both stay Optional at the model so
    the service can refuse with its own named 422 (`empty_answer`) instead of a
    bare validation shape; the service is the gate.
    """
    response: Optional[str] = Field(default=None, max_length=500)
    response_text: Optional[str] = Field(default=None, max_length=4000)
    # #2915: see `OperatorResponse.acknowledge_divergence`.
    acknowledge_divergence: bool = False


class WorkspaceCredentialValue(BaseModel):
    """The secret field's body (trinity-enterprise#1066): the value the person
    typed for a `credential` ask. TYPES ONLY — no `max_length`, no pattern:
    every bound is the sink's (`credential_sink._check_value`), so the one
    refusal a value gets is a named 422 that never echoes it, and no validator
    path ever handles the value a second time. Unknown fields are refused."""
    model_config = ConfigDict(extra="forbid")

    value: str


# --- trinity-enterprise#610 PR A2, §3g L7 (E1): an ask's context ---------------
#
# Platform data only, and deliberately STRICTER than the Work tab's projection
# (`work/models.py::WorkItem` carries the run id): no `cost` and no
# `execution_id` anywhere below (§6.9). `execution_id` is AGENT-written on the
# queue row, so it is a lookup key the service validates, never a fact it
# forwards.


class WorkspaceAskOriginMessage(BaseModel):
    """One message of the chat the ask came from — an excerpt, never the body
    (`chat_previews._arrival_excerpt`: credentials redacted, markdown stripped,
    at most 280 chars). No `cost`."""
    id: str
    role: str
    at: str
    excerpt: str


class WorkspaceAskOrigin(BaseModel):
    """Where the ask came from. `verified` is True only when the run's portal
    session is the viewer's own thread; only then are `messages` filled (the
    three before the ask). Otherwise it is the ask's own chat — Main, for every
    ingested ask — with no excerpt, because what precedes an ask in Main is
    usually unrelated to it."""
    chat_id: str
    title: Optional[str] = None
    is_main: bool = False
    verified: bool = False
    messages: List[WorkspaceAskOriginMessage] = []


class WorkspaceAskRun(BaseModel):
    """The run that raised the ask — shown only after the agent, live-window and
    audience checks pass. `label` names the schedule for a platform principal
    only ("Asked by the nightly-billing run"); a client reads "Asked during a
    scheduled run" (T12)."""
    kind: str               # schedule | manual | turn | delegated | loop | room | other
    label: str
    started_at: Optional[str] = None


class WorkspaceAskAnswered(BaseModel):
    """One of the viewer's own recent answers to this agent — how they answered
    a similar ask. The answer is an excerpt of the decision, never the note."""
    id: str
    title: str
    answer: Optional[str] = None
    ended_at: Optional[str] = None
    # trinity#3524: what a gated-skill approval asked for — every gate ask on
    # one agent shares a title — as a short excerpt of the request typed that
    # turn. None for any other ask.
    request: Optional[str] = None


class WorkspaceAskContext(BaseModel):
    origin: Optional[WorkspaceAskOrigin] = None
    run: Optional[WorkspaceAskRun] = None
    recent_answers: List[WorkspaceAskAnswered] = []


class WorkspaceAskDiscussion(BaseModel):
    """The chat an ask is discussed in (trinity-enterprise#747). `created` is
    False when Discuss continued the chat an earlier click opened."""
    chat_id: str
    agent_name: str
    title: Optional[str] = None
    created: bool
    ask: WorkspaceAsk
