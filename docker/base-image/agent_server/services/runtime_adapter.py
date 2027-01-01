"""
Runtime Adapter - Abstract interface for agent execution engines.

Allows Trinity to support multiple AI providers (Claude Code, Gemini CLI, etc.)
while maintaining a unified interface for chat, tool execution, and cost tracking.
"""
import os
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from typing import List, Dict, Optional, Tuple
from datetime import datetime

from ..models import ExecutionLogEntry, ExecutionMetadata
from ..model_context import resolve_context_window
from ..runtime_names import (  # noqa: F401 — re-exported for existing importers
    CLAUDE_RUNTIMES,
    CODEX_RUNTIMES,
    GEMINI_RUNTIMES,
    KNOWN_RUNTIMES,
    OPENCODE_RUNTIMES,
    is_claude_runtime,
    normalize_runtime,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeCapabilities:
    """What a runtime supports, so callers gate on a capability instead of
    branching on the runtime name (#1187).

    ``cost_reporting`` is a string, not a bool: ``"native"`` means the CLI
    reports a real cost (Claude Code), ``"estimated"`` means Trinity derives
    it from token counts (Gemini, Codex).
    """
    chat_continuity: bool = False
    session_tab_resume: bool = False
    mcp_support: bool = False
    cost_reporting: str = "estimated"  # "native" | "estimated"
    # #1083 async 202 + result callback: the runtime's `execute_headless` can
    # run detached and its result fits the runtime-agnostic terminal envelope.
    # Claude is gated by name (`result_callback.is_claude_runtime`), so it does
    # not need to set this; OpenCode opts in (Abilityai/lilu#655).
    async_dispatch: bool = False
    # Abilityai/lilu#660: whether an image attached to a turn reaches the
    # model. ``None`` = not reported by this runtime. OpenCode reports it for
    # the agent's configured provider, because there it is per provider.
    image_input: Optional[bool] = None

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class AgentRuntime(ABC):
    """
    Abstract base class for agent execution runtimes.

    Implementations must provide:
    - execute(): Run the agent with a prompt
    - configure_mcp(): Set up MCP tool servers
    - is_available(): Check if runtime is installed
    """

    # #3470: whether `execute`/`execute_headless` accept a per-spawn
    # `auth_override` (a Claude subscription token or the platform API key).
    # Only the Claude runtime does — the others authenticate from their own
    # `.env` and must never receive a Claude credential (#1187 decision 7).
    supports_auth_override: bool = False

    # #4156: whether `execute`/`execute_headless` accept `disable_auto_memory`
    # (spawn with Claude Code's shared auto-memory off). Only the Claude
    # runtime has that memory; the others never receive the keyword.
    supports_auto_memory_switch: bool = False

    # trinity-enterprise#1837: whether `execute` accepts `resume_session_id`,
    # the conversation an isolated turn continues. The others never receive
    # the keyword and run such a turn fresh.
    supports_isolated_resume: bool = False

    @abstractmethod
    async def execute(
        self,
        prompt: str,
        model: Optional[str] = None,
        continue_session: bool = False,
        stream: bool = False,
        system_prompt: Optional[str] = None,
        execution_id: Optional[str] = None,
        isolated_session: bool = False,
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
        """
        Execute agent with the given prompt.

        `isolated_session` (trinity-enterprise#752, #1837): run the turn
        outside the chat's own conversation: never resume it, never keep the
        turn as it, and leave its model and counters alone. Every runtime
        honours it. A runtime with `supports_isolated_resume` also takes
        `resume_session_id`, the conversation such a turn continues.

        Args:
            prompt: User message or task to execute
            model: Model identifier (e.g., "sonnet-4.5", "gemini-2.5-pro")
            continue_session: Whether to continue previous conversation context
            stream: Whether to stream responses (for future use)
            system_prompt: Platform instructions appended via --append-system-prompt
            execution_id: Optional execution ID for process registry (enables termination tracking)

        Returns:
            Tuple of (response_text, execution_log, metadata, raw_messages)
            - execution_log: Simplified ExecutionLogEntry objects for activity tracking
            - raw_messages: Full JSON transcript for execution log viewer
        """
        pass

    @abstractmethod
    def configure_mcp(self, mcp_servers: Dict) -> bool:
        """
        Configure MCP servers for tool access.

        Args:
            mcp_servers: Dict of server configurations from .mcp.json

        Returns:
            True if configuration succeeded, False otherwise
        """
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """
        Check if this runtime is installed and available.

        Returns:
            True if runtime CLI is installed, False otherwise
        """
        pass

    @abstractmethod
    def get_default_model(self) -> str:
        """
        Get the default model for this runtime.

        Returns:
            Model identifier string
        """
        pass

    def get_context_window(self, model: Optional[str] = None) -> int:
        """
        Fallback context window size for a model (#1521).

        Non-abstract by design: a new runtime inherits the shared model catalog
        so it can't ship a silently-wrong 200K denominator by forgetting to
        implement this. Runtimes with a fixed native window (Gemini, Codex)
        override it to resolve against their own default model id. This is a
        FALLBACK — the authoritative value is the runtime-reported window.

        Args:
            model: Optional model identifier (uses default if None)

        Returns:
            Context window size in tokens
        """
        return resolve_context_window(model)

    @abstractmethod
    async def execute_headless(
        self,
        prompt: str,
        model: Optional[str] = None,
        allowed_tools: Optional[List[str]] = None,
        system_prompt: Optional[str] = None,
        timeout_seconds: int = 900,
        max_turns: Optional[int] = None,
        execution_id: Optional[str] = None,
        resume_session_id: Optional[str] = None,
        persist_session: bool = False,
        images: Optional[List[Dict]] = None,
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, str]:
        """
        Execute a stateless task in headless mode (no conversation context).

        Used for:
        - Agent delegation from orchestrators
        - Batch processing without context pollution
        - Parallel task execution
        - Resuming previous sessions (EXEC-023)
        - Session tab turns where the JSONL must persist for the next --resume

        Args:
            prompt: Task description
            model: Model to use
            allowed_tools: List of allowed tool names (None = all tools)
            system_prompt: Custom system prompt
            timeout_seconds: Execution timeout
            max_turns: Per-task turn cap for runaway prevention; may only tighten the
                agent's guardrail (#2328). None = the guardrail (runtimes without a
                turn-cap flag log it and rely on the timeout)
            execution_id: Optional execution ID for process registry (enables termination tracking)
            resume_session_id: Optional Claude Code session ID to resume (EXEC-023)
            persist_session: If True, omit ``--no-session-persistence`` so the
                JSONL is written and a future ``--resume`` can reattach.
                Default False preserves stateless headless behavior for all
                existing callers (schedules, MCP, fan-out, webhooks).

        Returns:
            Tuple of (response_text, execution_log, metadata, session_id)
        """
        pass

    @classmethod
    def capabilities(cls) -> RuntimeCapabilities:
        """Declare what this runtime supports.

        Conservative by default (#1187, AC2): a runtime that forgets to
        override this is treated as the least-capable — no Session-tab
        resume, no assumed MCP, estimated cost. Override per runtime to
        declare real support.
        """
        return RuntimeCapabilities()


# Accepted AGENT_RUNTIME values (lowercased). Unknown values fail loudly
# rather than silently selecting Claude (#1187 Phase D). The name sets and the
# `is_claude_runtime` / `normalize_runtime` predicates live in the
# zero-dependency `runtime_names` leaf so the boot hooks can import them too;
# re-exported here because this is the historical import path.
_CLAUDE_RUNTIMES = CLAUDE_RUNTIMES
_GEMINI_RUNTIMES = GEMINI_RUNTIMES
_CODEX_RUNTIMES = CODEX_RUNTIMES
_OPENCODE_RUNTIMES = OPENCODE_RUNTIMES


def get_runtime() -> AgentRuntime:
    """
    Factory function to get the appropriate runtime based on configuration.

    Reads AGENT_RUNTIME environment variable to determine which runtime to use.
    Defaults to Claude Code (env unset) for backward compatibility, but an
    explicitly-set UNKNOWN value raises instead of silently falling back to
    Claude — a typo'd runtime should fail loudly, not run the wrong engine
    (#1187 Phase D).

    Returns:
        AgentRuntime instance (ClaudeCodeRuntime, GeminiRuntime, CodexRuntime,
        or OpenCodeRuntime)

    Raises:
        ValueError: if AGENT_RUNTIME is set to an unrecognized value.
    """
    runtime_type = normalize_runtime()

    if runtime_type in _GEMINI_RUNTIMES:
        from .gemini_runtime import get_gemini_runtime
        logger.info("Using Gemini CLI runtime")
        return get_gemini_runtime()
    if runtime_type in _CODEX_RUNTIMES:
        from .codex_runtime import get_codex_runtime
        logger.info("Using OpenAI Codex runtime")
        return get_codex_runtime()
    if runtime_type in _OPENCODE_RUNTIMES:
        from .opencode_runtime import get_opencode_runtime
        logger.info("Using OpenCode runtime")
        return get_opencode_runtime()
    if runtime_type in _CLAUDE_RUNTIMES:
        from .claude_code import get_claude_runtime
        logger.info("Using Claude Code runtime")
        return get_claude_runtime()

    raise ValueError(
        f"Unknown AGENT_RUNTIME={runtime_type!r}. "
        f"Known runtimes: {sorted(KNOWN_RUNTIMES)}. "
        "Refusing to silently fall back to Claude Code."
    )

