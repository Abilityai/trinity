"""
Agent settings submodules organized by concern.

Each module provides a mixin class that AgentOperations inherits from:
- SharingMixin: Agent sharing operations
- ResourcesMixin: Memory, CPU, timeout, parallel capacity
- SecurityMixin: Full capabilities, read-only mode
- AutonomyMixin: Autonomy mode, API key settings
- AvatarMixin: Avatar identity management
- MetadataMixin: Batch queries, rename operations
- GitPATMixin: Per-agent GitHub PAT management (#347)
- FileSharingMixin: Per-agent outbound file-sharing toggle (FILES-001)
- McpExposureMixin: Per-agent MCP-exposure toggle (#846)
- OperatorResumeMixin: Per-agent respond→resume opt-in (ent#329)
- A2AExposureMixin: Per-agent A2A inbound-server exposure toggle (ent#157)
- OpenCodeProviderMixin: The owner's own OpenCode model provider (trinity-enterprise#1385)
"""

from .sharing import SharingMixin
from .resources import ResourcesMixin
from .security import SecurityMixin
from .autonomy import AutonomyMixin
from .avatar import AvatarMixin
from .metadata import MetadataMixin
from .access_policy import AccessPolicyMixin
from .git_pat import GitPATMixin
from .file_sharing import FileSharingMixin
from .display_label import DisplayLabelMixin
from .mcp_exposure import McpExposureMixin
from .operator_resume import OperatorResumeMixin
from .memory import MemoryOptOutMixin
from .a2a_exposure import A2AExposureMixin
from .tts import TtsMixin
from .ephemeral import EphemeralMixin
from .opencode_provider import OpenCodeProviderMixin

__all__ = [
    'SharingMixin',
    'ResourcesMixin',
    'SecurityMixin',
    'AutonomyMixin',
    'AvatarMixin',
    'MetadataMixin',
    'AccessPolicyMixin',
    'GitPATMixin',
    'FileSharingMixin',
    'McpExposureMixin',
    'OperatorResumeMixin',
    'MemoryOptOutMixin',
    'A2AExposureMixin',
    'TtsMixin',
    'EphemeralMixin',
    'OpenCodeProviderMixin',
]
