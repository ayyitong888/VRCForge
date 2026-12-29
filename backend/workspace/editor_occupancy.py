"""Windows evidence used only for offline project eligibility."""

from pathlib import Path


def editor_project(argv: list[str]) -> Path | None:
    """Use the original argument boundaries, never a path prefix or the host's cwd."""
    if not argv or not all(isinstance(arg, str) for arg in argv) or Path(argv[0]).name.casefold() != "unity.exe":
        return None
    paths = []
    for i, arg in enumerate(argv[1:], 1):
        flag, equals, value = arg.partition("=")
        if flag.casefold() in {"-projectpath", "-createproject"}:
            if not equals:
                if i + 1 == len(argv):
                    return None
                value = argv[i + 1]
            paths.append(value)
    if len(paths) != 1:
        return None
    path = Path(paths[0])
    return path if path.is_absolute() and path.is_dir() else None


def check_editor_lock(project_root: Path) -> None:
    """Probe a pre-existing Unity lock as the current user, never creating or deleting it."""
    import _winapi

    marker = project_root / "Temp" / "UnityLockfile"
    try:
        # No sharing: a conflicting handle is evidence of an unknown owner.
        handle = _winapi.CreateFile(str(marker), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    except FileNotFoundError:
        return
    _winapi.CloseHandle(handle)
