from __future__ import annotations

import os
import stat
from pathlib import Path


def strip_url_query_fragment(value: str) -> str:
    return str(value or "").split("?", 1)[0].split("#", 1)[0]


def user_state_dir(config_path: Path) -> Path:
    if config_path.parent.name.lower() == "config":
        return config_path.parent.parent
    user_data_dir = os.environ.get("VRCFORGE_USER_DATA_DIR", "").strip()
    return Path(user_data_dir) if user_data_dir else config_path.parent


def user_constraints_path(config_path: Path) -> Path:
    return user_state_dir(config_path) / "AGENTS.md"


def path_is_reparse_or_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse_flag and attributes & reparse_flag)
    except OSError:
        return True
