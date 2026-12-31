from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_command_safety import normalize_filesystem_path
from backend.common.paths import user_constraints_path
from backend.common.atomic_io import atomic_write_durable_json
from backend.common.values import ensure_list, utc_now_iso


CHECKPOINT_ARCHIVE_DEFAULT_MAX_SIZE_MB = 4 * 1024
CHECKPOINT_ARCHIVE_MAX_SIZE_MB_LIMIT = 1024 * 1024
SHELL_PREFIX_APPROVAL_CATEGORY = "shell-prefix"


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
    computer_use_apps: list[str] = field(default_factory=list)
    background_goal_notifications_enabled: bool = True
    checkpoint_archive_max_size_mb: int = CHECKPOINT_ARCHIVE_DEFAULT_MAX_SIZE_MB
    auto_checkpoints_enabled: bool = True
    checkpoint_archive_dir: str = ""
    project_category_allow_rules: list[dict[str, Any]] = field(default_factory=list)
    agent_budget_policy: dict[str, Any] = field(default_factory=dict)


def normalize_execution_mode(value: Any) -> str:
    """Three permission tiers:

    - "approval"          受限模式（沙箱）：高风险 shell 与写操作逐项审批。
    - "auto"              自动审批：审批仍然生成并留痕，但删除和项目外路径仍需确认。
    - "roslyn_full_auto"  兼容旧配置名的完全权限：自动审批所有请求，不启用动态代码执行。
    """
    mode = str(value or "approval").strip().lower().replace("-", "_")
    if mode in {
        "roslyn_full_auto",
        "full_auto",
        "roslyn_auto",
        "advanced",
        "full",
        "full_permission",
    }:
        return "roslyn_full_auto"
    if mode in {"auto", "auto_approve", "auto_approval", "autoapprove"}:
        return "auto"
    return "approval"


def normalize_checkpoint_archive_max_size_mb(value: Any) -> int:
    try:
        amount = int(float(value))
    except (TypeError, ValueError):
        return CHECKPOINT_ARCHIVE_DEFAULT_MAX_SIZE_MB
    if amount <= 0:
        return 0
    return min(amount, CHECKPOINT_ARCHIVE_MAX_SIZE_MB_LIMIT)


def normalize_checkpoint_archive_dir(value: Any) -> str:
    """检查点存档迁移目录：仅做去空白，存在性/可写性在迁移时再校验。"""
    return str(value or "").strip()


def normalize_project_category_allow_rules(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    rules: list[dict[str, Any]] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        project_root = str(item.get("projectRoot") or item.get("project_root") or "").strip()
        category = str(item.get("category") or "").strip()
        if not project_root or not category:
            continue
        prefix: tuple[str, ...] = ()
        if category == SHELL_PREFIX_APPROVAL_CATEGORY:
            raw_prefix = item.get("prefix")
            if (
                not isinstance(raw_prefix, list)
                or len(raw_prefix) < 4
                or not all(isinstance(token, str) and token for token in raw_prefix)
            ):
                continue
            prefix = tuple(raw_prefix)
        key = (normalize_filesystem_path(project_root), category, prefix)
        if not key[0] or key in seen:
            continue
        seen.add(key)
        rules.append({"projectRoot": key[0], "category": category, **({"prefix": list(prefix)} if prefix else {})})
    return rules


def roslyn_available(config: AgentGatewayConfig | None = None) -> bool:
    return False


class ExternalConfigStore:
    def __init__(self, path: Path, lock: AbstractContextManager) -> None:
        self.path = path
        self._lock = lock
        self.checkpoint_store_override: Path | None = None

    def user_instructions_path(self) -> Path:
        return user_constraints_path(self.path)

    def ensure_config(self) -> AgentGatewayConfig:
        with self._lock:
            raw = self._read_config_payload()
            changed = False

            if not raw.get("token"):
                raw["token"] = secrets.token_urlsafe(32)
                now = utc_now_iso()
                raw["token_created_at"] = now
                raw["token_rotated_at"] = now
                changed = True
            if not raw.get("approval_token"):
                raw["approval_token"] = secrets.token_urlsafe(32)
                changed = True

            execution_mode = normalize_execution_mode(raw.get("execution_mode"))
            risk_acknowledged = bool(raw.get("roslyn_risk_acknowledged", False))
            # Current mode and legacy acknowledgement are evidence of prior use.
            full_permission_history = (
                bool(raw.get("roslyn_full_auto_ever_enabled")) or execution_mode == "roslyn_full_auto" or risk_acknowledged
            )
            defaults = {
                "enabled": False,
                "require_token": True,
                "allow_roslyn_advanced": False,
                "approval_timeout_seconds": 600,
                "execution_mode": "approval",
                "roslyn_risk_acknowledged": False,
                "roslyn_full_auto_ever_enabled": full_permission_history,
                "developer_options_enabled": False,
                "developer_options_ever_enabled": False,
                "background_goal_notifications_enabled": True,
                "checkpoint_archive_max_size_mb": CHECKPOINT_ARCHIVE_DEFAULT_MAX_SIZE_MB,
                "auto_checkpoints_enabled": True,
                "checkpoint_archive_dir": "",
                "project_category_allow_rules": [],
                "agent_budget_policy": {},
                "token_created_at": "",
                "token_rotated_at": "",
            }
            for key, value in defaults.items():
                if key not in raw:
                    raw[key] = value
                    changed = True
            if type(raw.get("auto_checkpoints_enabled")) is not bool:
                raw["auto_checkpoints_enabled"] = True
                changed = True

            config = AgentGatewayConfig(
                enabled=bool(raw.get("enabled")),
                require_token=bool(raw.get("require_token", True)),
                token=str(raw.get("token") or ""),
                approval_token=str(raw.get("approval_token") or ""),
                token_created_at=str(raw.get("token_created_at") or ""),
                token_rotated_at=str(raw.get("token_rotated_at") or ""),
                allow_roslyn_advanced=bool(raw.get("allow_roslyn_advanced", False)),
                approval_timeout_seconds=int(raw.get("approval_timeout_seconds", 600)),
                execution_mode=execution_mode,
                roslyn_risk_acknowledged=risk_acknowledged,
                roslyn_full_auto_ever_enabled=full_permission_history,
                developer_options_enabled=bool(raw.get("developer_options_enabled", False)),
                developer_options_ever_enabled=bool(raw.get("developer_options_ever_enabled", False)),
                computer_use_apps=list(ensure_list(raw.get("computer_use_apps"))),
                background_goal_notifications_enabled=bool(
                    raw.get("background_goal_notifications_enabled", True)
                ),
                checkpoint_archive_max_size_mb=normalize_checkpoint_archive_max_size_mb(
                    raw.get("checkpoint_archive_max_size_mb")
                ),
                auto_checkpoints_enabled=raw["auto_checkpoints_enabled"],
                checkpoint_archive_dir=normalize_checkpoint_archive_dir(
                    raw.get("checkpoint_archive_dir")
                ),
                project_category_allow_rules=normalize_project_category_allow_rules(
                    raw.get("project_category_allow_rules")
                ),
                agent_budget_policy=dict(raw.get("agent_budget_policy") or {}) if isinstance(raw.get("agent_budget_policy"), dict) else {},
            )
            self._sync_checkpoint_store_override(config)
            if changed:
                self.save_config(config)
            return config

    @contextmanager
    def edit_config(self) -> Iterator[AgentGatewayConfig]:
        """Keep a settings edit from overwriting a concurrent permission change."""
        with self._lock:
            config = self.ensure_config()
            yield config
            self.save_config(config)

    def save_config(self, config: AgentGatewayConfig) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not config.token:
                now = utc_now_iso()
                config.token = secrets.token_urlsafe(32)
                config.token_created_at = config.token_created_at or now
                config.token_rotated_at = config.token_rotated_at or now
            if not config.approval_token:
                config.approval_token = secrets.token_urlsafe(32)
            payload = {
                "enabled": bool(config.enabled),
                "require_token": bool(config.require_token),
                "token": config.token,
                "approval_token": config.approval_token,
                "token_created_at": str(config.token_created_at or ""),
                "token_rotated_at": str(config.token_rotated_at or ""),
                "allow_roslyn_advanced": bool(config.allow_roslyn_advanced),
                "approval_timeout_seconds": int(config.approval_timeout_seconds),
                "execution_mode": normalize_execution_mode(config.execution_mode),
                "roslyn_risk_acknowledged": bool(config.roslyn_risk_acknowledged),
                "roslyn_full_auto_ever_enabled": bool(config.roslyn_full_auto_ever_enabled),
                "developer_options_enabled": bool(config.developer_options_enabled),
                "developer_options_ever_enabled": bool(config.developer_options_ever_enabled),
                "computer_use_apps": list(config.computer_use_apps),
                "background_goal_notifications_enabled": bool(
                    config.background_goal_notifications_enabled
                ),
                "checkpoint_archive_max_size_mb": normalize_checkpoint_archive_max_size_mb(
                    config.checkpoint_archive_max_size_mb
                ),
                "auto_checkpoints_enabled": config.auto_checkpoints_enabled is not False,
                "checkpoint_archive_dir": normalize_checkpoint_archive_dir(
                    config.checkpoint_archive_dir
                ),
                "project_category_allow_rules": normalize_project_category_allow_rules(
                    config.project_category_allow_rules
                ),
                "agent_budget_policy": dict(config.agent_budget_policy or {}),
            }
            atomic_write_durable_json(self.path, payload)
            self._sync_checkpoint_store_override(config)

    def _read_config_payload(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _sync_checkpoint_store_override(self, config: AgentGatewayConfig) -> None:
        """根据配置里的迁移目录刷新内存覆盖路径，供 checkpoint_store_dir 读取。"""
        raw = normalize_checkpoint_archive_dir(config.checkpoint_archive_dir)
        if raw:
            try:
                self.checkpoint_store_override = Path(raw)
            except (TypeError, ValueError):
                self.checkpoint_store_override = None
        else:
            self.checkpoint_store_override = None
