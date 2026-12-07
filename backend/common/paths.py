from __future__ import annotations

import os
from pathlib import Path


def user_state_dir(config_path: Path) -> Path:
    if config_path.parent.name.lower() == "config":
        return config_path.parent.parent
    user_data_dir = os.environ.get("VRCFORGE_USER_DATA_DIR", "").strip()
    return Path(user_data_dir) if user_data_dir else config_path.parent


def user_constraints_path(config_path: Path) -> Path:
    return user_state_dir(config_path) / "AGENTS.md"
