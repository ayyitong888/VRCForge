from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


CHECKPOINT_ARCHIVE_DEFAULT_MAX_SIZE_MB = 4 * 1024


@dataclass
class AgentGatewayConfig:
    enabled: bool = False
    require_token: bool = True
    token: str = ""
    approval_token: str = ""
    token_created_at: str = ""
    token_rotated_at: str = ""
    allow_roslyn_advanced: bool = False
    approval_timeout_seconds: int = 600
    execution_mode: str = "approval"
    roslyn_risk_acknowledged: bool = False
    roslyn_full_auto_ever_enabled: bool = False
    developer_options_enabled: bool = False
    developer_options_ever_enabled: bool = False
    computer_use_enabled: bool = False
    computer_use_apps: list[str] = field(default_factory=list)
    computer_use_ever_enabled: bool = False
    background_goal_notifications_enabled: bool = True
    checkpoint_archive_max_size_mb: int = CHECKPOINT_ARCHIVE_DEFAULT_MAX_SIZE_MB
    checkpoint_archive_dir: str = ""
    project_category_allow_rules: list[dict[str, Any]] = field(default_factory=list)
    agent_budget_policy: dict[str, Any] = field(default_factory=dict)
