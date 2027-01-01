"""Every place that reads a run's key column, or the id of the credential that
started one (abilityai/trinity-enterprise#1752).

The value is an MCP key's id OR a sign-in grant (`signin:<32 hex>`,
`utils/sign_in_token.py`). A new reader that takes it for a key's id would look a
person's sign-in up as a key, or show it as one. So each reader is listed here
once, with what it does about a grant, and one that is not listed fails.

To add one: decide which list it belongs in. DECIDES needs a test with a grant
(`test_ent1752_grant_in_run_row.py`). The private tree has its own list.

Found by name, in code and in SQL text: `mcp_key_id` in any prefix,
`requester_key_id`, and callers of `get_execution_requester`. TypeScript and Vue
are scanned as text, per file.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit

NAMES = re.compile(r"mcp_key_id|requester_key_id|get_execution_requester")

#: The value changes what happens. Each is tested with a grant.
DECIDES = {
    "src/backend/db/schedules/executions.py::_or_started_by",
    "src/backend/dependencies.py::own_dispatch_reach",
    "src/backend/dependencies.py::row_is_own_agents_dispatch",
    "src/backend/routers/internal.py::log_audit_entry",
    "src/backend/services/dispatch_admission_service.py::_audit_chat_started",
    "src/backend/services/dispatch_admission_service.py::_audit_idempotent_replay",
    "src/backend/services/dispatch_admission_service.py::_record_depth_refusal",
    "src/backend/services/idempotency_service.py::caller_principal",
    "src/backend/services/memory_subject.py::_started_by_a_key_beside_a_shell_turn",
    "src/backend/services/peer_skill_policy.py::audit_in_container_refusal",
    "src/backend/services/peer_skill_policy.py::_audit_refusal",
    "src/backend/services/peer_skill_policy.py::enforce",
    "src/backend/services/peer_skill_policy.py::run_requester",
    "src/backend/services/platform_audit_service.py::PlatformAuditService._resolve_actor",
    "src/backend/services/platform_audit_service.py::PlatformAuditService.log",
    "src/backend/services/platform_audit_service.py::principal_actor",
    "src/backend/services/platform_prompt_service.py::_render_triggered_by",
    "src/backend/services/script_playbook_service.py::_requester",
    "src/backend/services/script_playbook_service.py::check_gate",
    "src/backend/services/skill_gate_service.py::Requester.__post_init__",
    "src/backend/services/skill_gate_service.py::_audit_refusal",
    "src/backend/services/skill_gate_service.py::_peer_verdict",
    "src/backend/services/skill_gate_service.py::audit_self_approved",
    "src/backend/services/skill_gate_service.py::enforce",
    "src/backend/services/skill_gate_service.py::requester_for_dispatch",
    "src/backend/services/skill_gate_service.py::requester_from_principal",
    "src/backend/services/turn_tier_service.py::_sent_with_an_agents_key",
    "src/backend/services/turn_tier_service.py::persons_conversation_turn",
}

#: The value is carried to a row, a payload or a model, unchanged.
COPIES = {
    "src/backend/database.py::DatabaseManager.get_execution_requester",
    "src/backend/database.py::DatabaseManager.insert_reminder",
    "src/backend/db/audit.py::PlatformAuditOperations._filter_conditions",
    "src/backend/db/audit.py::PlatformAuditOperations._insert_stmt",
    "src/backend/db/audit.py::PlatformAuditOperations.count_audit_entries",
    "src/backend/db/audit.py::PlatformAuditOperations.get_audit_entries",
    "src/backend/db/loops.py::LoopOperations.create_loop",
    "src/backend/db/loops.py::_loop_row_to_dict",
    "src/backend/db/reminders.py::RemindersOperations._row_to_dict",
    "src/backend/db/reminders.py::RemindersOperations.insert_reminder",
    "src/backend/db/schedules/executions.py::ExecutionRequester.<body>",
    "src/backend/db/schedules/executions.py::ScheduleExecutionsMixin._row_to_schedule_execution",
    "src/backend/db/schedules/executions.py::ScheduleExecutionsMixin.get_agent_executions_summary",
    "src/backend/db/schedules/executions.py::ScheduleExecutionsMixin.get_execution_requester",
    "src/backend/db/schedules/executions.py::ScheduleExecutionsMixin.get_running_turn_attribution",
    "src/backend/db/schedules/executions.py::ScheduleExecutionsMixin.get_turn_attribution",
    "src/backend/db/schedules/queue.py::ScheduleQueueMixin.claim_next_queued",
    "src/backend/db/schedules/stats.py::ScheduleStatsMixin.get_fleet_executions",
    "src/backend/db/write_params.py::ExecutionSource.<body>",
    "src/backend/db_models.py::ScheduleExecution.<body>",
    "src/backend/models.py::AuditLogEntry.<body>",
    "src/backend/models.py::ExecutionResponse.<body>",
    "src/backend/models.py::ExecutionSummary.<body>",
    "src/backend/models.py::FleetExecutionSummary.<body>",
    "src/backend/models.py::InternalAuditRequest.<body>",
    "src/backend/models.py::User.<body>",
    "src/backend/routers/agent_brain_orb.py::_dispatch_process_transcript",
    "src/backend/routers/agent_brain_orb.py::post_brain_orb_action",
    "src/backend/routers/audit_log.py::list_audit_log",
    "src/backend/routers/schedules.py::<body>",   # STARTED_BY_FIELDS: names it to blank it on a share holder's list
    "src/backend/services/brain_orb_postprocess.py::dispatch_postprocess",
    "src/backend/services/caller_wake_service.py::_is_event_delivery",
    "src/backend/services/caller_wake_service.py::_standing_person",
    "src/backend/services/chat_execution_service.py::_dispatch_sync_immediate",
    "src/backend/services/chat_execution_service.py::build_chat_payload",
    "src/backend/services/chat_execution_service.py::create_task_execution_and_activities",
    "src/backend/services/chat_execution_service.py::dispatch_parallel_task",
    "src/backend/services/chat_execution_service.py::prepare_chat_execution",
    "src/backend/services/chat_execution_service.py::run_pulled_chat_turn",
    "src/backend/services/dispatch_admission_service.py::admit_chat_request",
    "src/backend/services/fan_out_service.py::FanOutService._dispatch_all",
    "src/backend/services/fan_out_service.py::FanOutService.execute",
    "src/backend/services/loop_service.py::LoopService._dispatch_run",
    "src/backend/services/loop_service.py::LoopService._run_and_advance",
    "src/backend/services/loop_service.py::LoopService.start_loop",
    "src/backend/services/platform_prompt_service.py::ExecutionContext.<body>",
    "src/backend/services/pull_coordination_service.py::_build_claim_response",
    "src/backend/services/pull_coordination_service.py::_compose_pull_system_prompt",
    "src/backend/services/reminder_service.py::create_reminder",
    "src/backend/services/skill_gate_service.py::Requester.<body>",
    "src/backend/services/skill_gate_service.py::_dispatch_approved",
    "src/backend/services/skill_gate_service.py::_replay_actor",
    "src/backend/services/skill_gate_service.py::<body>",
    "src/backend/services/task_execution_service.py::<body>",
    "src/backend/services/task_execution_service.py::TaskExecutionService._compose_effective_system_prompt",
    "src/backend/services/task_execution_service.py::TaskExecutionService._skill_gate_backstop",
    "src/backend/services/task_execution_service.py::TaskExecutionService.execute_task",
    "src/backend/services/terms_service.py::PortalPerson.<body>",
    "src/backend/services/turn_tier_service.py::<body>",
    "src/backend/services/turn_tier_service.py::_agents_key_names_nobody",
    "src/scheduler/database.py::SchedulerDatabase._row_to_execution",
    "src/scheduler/database.py::SchedulerDatabase._row_to_reminder",
    "src/scheduler/database.py::SchedulerDatabase.create_execution",
    "src/scheduler/models.py::ExecutionOrigin.<body>",
    "src/scheduler/models.py::ExecutionOrigin.from_payload",
    "src/scheduler/models.py::ExecutionOrigin.is_empty",
    "src/scheduler/models.py::Reminder.<body>",
    "src/scheduler/models.py::ScheduleExecution.<body>",
    "src/scheduler/service.py::SchedulerService._execute_reminder",
    "src/scheduler/service.py::SchedulerService._execute_retry",
    "src/scheduler/service.py::SchedulerService._execute_schedule_with_lock",
}

#: Reads the CALLER's credential on a route a sign-in token is refused at the
#: entry (`dependencies`, four routes only), so it never sees a grant.
FENCED = {
    "src/backend/dependencies.py::admit_act_as",
    "src/backend/error_handlers.py::_record_human_only_refusal",
    "src/backend/error_handlers.py::_refusal_actor",
    "src/backend/routers/a2a.py::_a2a_idem_scope",
    "src/backend/routers/a2a.py::_bearer_started_by",
    "src/backend/routers/a2a.py::_mint_a2a_execution",
    "src/backend/routers/a2a.py::_run_a2a_paid_execution",
    "src/backend/routers/a2a.py::_run_a2a_task",
    "src/backend/routers/aauth_person.py::request_person_token",
    "src/backend/routers/aauth_resource.py::call_aauth_resource",
    "src/backend/routers/fan_out.py::fan_out",
    "src/backend/routers/loops.py::start_loop",
    "src/backend/routers/mcp_keys.py::get_mcp_api_key_endpoint",
    "src/backend/routers/reminders.py::create_reminder_endpoint",
    "src/backend/routers/schedules.py::_record_change",
    "src/backend/routers/schedules.py::trigger_schedule",
    "src/backend/routers/sessions.py::send_session_message",
    "src/backend/services/agent_service/files.py::_audit_actor",
    "src/backend/services/ask_service.py::raise_ask",
    "src/backend/services/ask_service.py::withdraw",
    "src/backend/services/metric_access_service.py::_actor_kwargs",
    "src/backend/services/skill_gate_map_service.py::_audit",
    "src/scheduler/main.py::SchedulerApp._trigger_handler",
}

#: Where the value is made, or where the tables are declared.
DECLARES = {
    "src/backend/db/migrations.py::_migrate_agent_loops_tables",
    "src/backend/db/migrations.py::_migrate_agent_reminders_table",
    "src/backend/db/migrations.py::_migrate_audit_log_table",
    "src/backend/db/migrations.py::_migrate_execution_origin_tracking",
    "src/backend/db/migrations.py::_migrate_skill_gate_requests_table",
    "src/backend/db/schema.py::<body>",
    "src/backend/db/tables.py::<body>",
    "src/backend/dependencies.py::_resolve_platform_credential",
    "src/backend/services/mcp_sign_in_gate.py::is_sign_in_principal",
    "src/backend/services/mcp_sign_in_gate.py::resolve_principal",
    "src/backend/services/mcp_sign_in_gate.py::validate",
}

LISTS = {"DECIDES": DECIDES, "COPIES": COPIES, "FENCED": FENCED, "DECLARES": DECLARES}

#: TypeScript and Vue files that hold a credential's id, and why a grant is safe there.
TEXT_FILES = {
    "src/mcp-server/src/audit.ts": "reports it; the backend's audit service files a grant under the account",
    "src/mcp-server/src/client.ts": "looks for an operator's own run on a route a sign-in token cannot reach",
    "src/mcp-server/src/server.ts": "where the value arrives from the backend",
    "src/mcp-server/src/tools/chat.ts": "operator tools, which a sign-in session does not see",
    "src/mcp-server/src/tools/connector.ts": "the retry key: an opaque part of a string",
    "src/mcp-server/src/tools/schedules.ts": "operator tools, which a sign-in session does not see",
    "src/mcp-server/src/types.ts": "the type",
    "src/frontend/src/views/ExecutionDetail.vue": "shows a sign-in as a sign-in, without the id",
}
_TEXT = re.compile(r"mcp_key_id|MCP-Key-ID|\bkeyId\b")


def _mentions(node) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Attribute):
            words = n.attr
        elif isinstance(n, ast.Name):
            words = n.id
        elif isinstance(n, (ast.keyword, ast.arg)):
            words = n.arg or ""
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            words = n.value
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            words = n.name
        else:
            continue
        if NAMES.search(words):
            return True
    return False


def _is_docstring(node) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
        and isinstance(node.value.value, str)


def readers(source: str, rel: str) -> set:
    found = set()

    def visit(body, prefix):
        loose = []
        for node in body:
            if _is_docstring(node):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                node.body = [n for n in node.body if not _is_docstring(n)] or [ast.Pass()]
                if _mentions(node):
                    found.add(f"{rel}::{prefix}{node.name}")
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")
            else:
                loose.append(node)
        if _mentions(ast.Module(body=loose, type_ignores=[])):
            found.add(f"{rel}::{prefix}<body>")

    visit(ast.parse(source).body, "")
    return found


def _python_readers() -> set:
    found = set()
    for root in ("src/backend", "src/scheduler"):
        for path in sorted((_REPO / root).rglob("*.py")):
            rel = path.relative_to(_REPO).as_posix()
            if rel.startswith("src/backend/enterprise/") or "/migrations/versions/" in rel:
                continue
            found |= readers(path.read_text(encoding="utf-8"), rel)
    return found


def test_every_reader_of_the_key_column_is_listed_once():
    listed = [r for names in LISTS.values() for r in names]
    assert len(listed) == len(set(listed)), "a reader is in two lists"
    found = _python_readers()
    assert len(found) > 80, "the scan found almost nothing"
    assert not sorted(found - set(listed)), \
        "new readers of a run's key column; a sign-in grant may reach them: see this file's docstring"
    assert not sorted(set(listed) - found), "listed, but they no longer read it"


def test_every_typescript_and_vue_reader_is_listed():
    found = set()
    for root, suffixes in (("src/mcp-server/src", (".ts",)), ("src/frontend/src", (".vue", ".js"))):
        for path in (_REPO / root).rglob("*"):
            if path.suffix not in suffixes or ".test." in path.name or "node_modules" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            if _TEXT.search(text):
                found.add(path.relative_to(_REPO).as_posix())
    found.discard("src/frontend/src/components/settings/McpKeysTab.vue")   # lists keys themselves
    assert found == set(TEXT_FILES)


@pytest.mark.parametrize("source", [
    "def f(row):\n    return row.source_mcp_key_id",
    "def f(row):\n    return row['source_mcp_key_id']",
    "def f(row):\n    return getattr(row, 'source_mcp_key_id', None)",
    "def f(c):\n    return c.execute('SELECT source_mcp_key_id FROM schedule_executions')",
    "def f(c, t):\n    return c.execute(f'SELECT source_mcp_key_id FROM {t}')",
    "def f(db, run):\n    return db.get_execution_requester(run)[3]",
    "def f(requester_key_id):\n    return 1",
    "async def f(u):\n    return g(x_mcp_key_id=u)",
])
def test_the_scan_sees_each_way_of_reading_it(source):
    assert readers(source, "x.py") == {"x.py::f"}


def test_the_scan_does_not_read_prose():
    assert readers('def f():\n    """about source_mcp_key_id"""\n    return 1', "x.py") == set()
