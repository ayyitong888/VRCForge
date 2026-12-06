"""Historical deterministic IDs for unbound execution-target test fixtures."""

import hashlib
import os


def project_identity(project_root: str) -> str:
    root = os.path.abspath(os.path.expanduser(project_root))
    return hashlib.sha256(root.encode("utf-8")).hexdigest()
