"""Hard denials for directly recognizable destructive Agent Shell commands."""

from __future__ import annotations

import ntpath
import os
import re
import shlex
import stat
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from agent_command_safety import is_path_within, literal_shell_path, shell_option_paths, shell_targets, strip_quotes
from backend.approval.checkpoints import CHECKPOINT_POLICY_REASON, checkpoint_target_overlaps
from backend.desktop.shell_cross_project import COPY_COMMANDS
from backend.desktop.shell_policy_receipts import ShellDenial


_SEPARATORS = ";|&{}\r\n"
_STOP = {"taskkill", "stop-process", "kill", "killall", "pkill"}
_DISK = {"diskpart", "format", "format-volume", "clear-disk", "remove-partition", "deltree"}
_SHUTDOWN = {"shutdown", "stop-computer", "restart-computer"}
_REMOVE = {"remove-item", "del", "erase", "rd", "ri", "rm", "rmdir"}
_MOVE = {"move-item", "move", "mv", "mi", "rename-item", "ren", "rename", "rni"}
_COPY = COPY_COMMANDS | {"xcopy"}
_CONTENT = {"add-content", "clear-content", "set-content", "set-item", "out-file", "tee-object", "new-item", "mkdir", "md"}
_FILE_OUTPUT = {"ac", "clc", "sc", "si", "ni", "tee", "export-csv", "export-clixml", "export-alias"}
_LOCATION = {"cd", "chdir", "set-location", "pushd", "push-location"}
_PROJECT_DIRS = {"assets", "packages", "projectsettings"}
_PROJECT_FILES = {"manifest.json", "packages-lock.json"}
_PROFILE_FILES = {"chat-transcripts.json", "chat-projects.json", "agent_gateway.json"}
PROJECT_SHELL_EXCLUDED_DIRS = {".git"}


def _segments(command: str) -> Iterator[list[str]]:
    # Keep quoted data as a token. Only literal command positions are inspected;
    # this is not an interpreter for arbitrary PowerShell or external programs.
    lexer = shlex.shlex(command, posix=False, punctuation_chars=_SEPARATORS + "<>")
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    words: list[str] = []
    try:
        for token in lexer:
            if token and all(ch in _SEPARATORS for ch in token):
                if words:
                    yield words
                    words = []
            else:
                words.append(token)
    except ValueError:
        return
    if words:
        yield words


def _name(word: str) -> str:
    return ntpath.basename(strip_quotes(word)).casefold().removesuffix(".exe").removesuffix(".com")


def needs_target_expansion(command: str, tokens: list[str]) -> bool:
    """PowerShell can bind one path argument to an array of targets."""
    return bool("," in command and tokens and _name(tokens[0]) in _REMOVE | _MOVE | _CONTENT | _FILE_OUTPUT)


def _git_subcommand(args: list[str]) -> tuple[str, list[str]]:
    index = 0
    while index < len(args):
        arg = strip_quotes(args[index])
        if not arg.startswith("-"):
            return arg.casefold(), [strip_quotes(item) for item in args[index + 1:]]
        index += 2 if arg in {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"} else 1
    return "", []


def _protected_path(
    raw: str, cwd: Path, roots: tuple[Path, ...], find_project: Callable[[Path], Path | None], *, tree: bool,
) -> bool | None:
    """None means the target cannot be resolved before the command runs."""
    raw = strip_quotes(raw)
    wildcard = bool(re.search(r"[*?]", raw))
    literal = re.split(r"[*?]", raw, maxsplit=1)[0].replace("\\", os.sep)
    if "$" in literal or "%" in literal:
        return None
    try:
        path = (cwd / Path(literal or ".").expanduser()).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path == Path(path.anchor) or any(is_path_within(root, path) for root in roots):
        return True
    names = {part.casefold() for part in path.parts}
    if names & {".git", ".vrcforge"} or path.name.casefold() in _PROFILE_FILES:
        return True
    project = find_project(path)
    if project is None:
        return False
    parts = tuple(part.casefold() for part in path.relative_to(project).parts)
    if not parts or parts[0] == "projectsettings":
        return True
    if parts[0] == "packages" and parts[-1] in _PROJECT_FILES:
        return True
    if parts[0] in _PROJECT_DIRS and (len(parts) == 1 or tree or wildcard or path.is_dir()):
        return True
    return parts[0] == "assets" and path.suffix.casefold() in {".unity", ".prefab", ".meta", ".controller"}


def _checkpoint_path_issue(path: Path, root: Path) -> tuple[str, str] | None:
    try:
        lexical = Path(os.path.abspath(path))
        if not lexical.is_relative_to(root) or lexical == root:
            return "shell_write_target_outside_checkpoint", f"{lexical} is outside the Unity Shell checkpoint child paths."
        relative = lexical.relative_to(root)
        resolved = lexical.resolve()
        if resolved != lexical:
            return "shell_write_target_link", f"The lexical path {lexical} resolves to {resolved}."
        folded = [part.casefold() for part in relative.parts]
        if folded[0] in PROJECT_SHELL_EXCLUDED_DIRS or ".git" in folded:
            return "shell_write_target_excluded", f"The path {lexical} contains an excluded checkpoint directory."
    except (OSError, RuntimeError, ValueError) as exc:
        return "shell_write_target_inspection_failed", f"{type(exc).__name__}: {exc}"
    return None


def _unrestorable_member(path: Path) -> dict | None:
    if not path.is_dir():
        return None
    pending = [path]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.name.casefold() == ".git" or entry.is_symlink():
                        return {"path": entry.path, "entryType": "git metadata" if entry.name.casefold() == ".git" else "symbolic link"}
                    if entry.is_dir(follow_symlinks=False):
                        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            return {"path": entry.path, "entryType": "reparse point"}
                        pending.append(entry.path)
    except OSError as exc:
        return {"path": str(exc.filename or path), "exception": {"type": type(exc).__name__, "message": str(exc)}}
    return None


def _meta_warning(source: Path, destination: Path, root: Path) -> dict | None:
    if (not is_path_within(source, root) and is_path_within(destination, root / "Assets")
            and source.name and not source.name.casefold().endswith(".meta")
            and not destination.with_name(destination.name + ".meta").is_file()):
        source_meta_exists = source.with_name(source.name + ".meta").is_file()
        if source_meta_exists:
            message = f"Include {source.name}.meta next to the imported asset to preserve its Unity GUID."
        else:
            message = f"{source.name} has no matching .meta file. Unity can assign a new GUID on import, which may break existing references."
        return {"source": str(source), "sourceMetaExists": source_meta_exists,
                "destination": str(destination), "destinationMetaExists": False, "message": message}
    return None


def destructive_shell_denial(
    command: str, cwd: Path, workspace_root: Path, registered_roots: tuple[str, ...],
    find_project: Callable[[Path], Path | None], *, segments: Iterable[list[str]] | None = None,
    checkpoint_paths: tuple[Path, ...],
    transaction_root: Path | None = None, environment: dict[str, str] | None = None,
    meta_warnings: list[dict] | None = None,
    _depth: int = 0,
) -> ShellDenial | None:
    roots = (workspace_root, *(Path(root) for root in registered_roots))
    environment = environment or {}

    def reject(rule: str, reason: str, instruction: str, target: str = "", **details: object) -> ShellDenial:
        facts = {"segmentTokens": list(words), "segmentCwd": str(cwd), **details}
        if target:
            facts["target"] = target
        if transaction_root:
            facts["checkpointRoot"] = str(transaction_root)
        return ShellDenial(rule, reason, instruction, facts)

    def checkpoint_denial(paths: list[str], *, removing: int = 0) -> ShellDenial | None:
        for index, raw in enumerate(paths):
            target = literal_shell_path(raw, cwd, environment, pattern=True)
            if target and checkpoint_target_overlaps(target, checkpoint_paths, removing=index < removing):
                return reject("shell_checkpoint_storage", CHECKPOINT_POLICY_REASON,
                              "Ask the user to manage checkpoints in the desktop Settings.", raw)
        return None

    for words in segments if segments is not None else _segments(command):
        if not words:
            continue
        head = _name(words[0])
        args = words[1:]
        flags = {strip_quotes(word).casefold() for word in args}
        if "-whatif" not in flags:
            outputs = list(shell_option_paths(args, "-outfile", "-destinationpath"))
            if head in _FILE_OUTPUT:
                outputs.extend(list(shell_option_paths(args, "-path", "-literalpath", "-filepath")) or list(shell_targets(args))[:1])
            if head == "robocopy" and len(args) >= 2:
                outputs.append(args[1])
            if denial := checkpoint_denial(outputs):
                return denial
        if head in {"cmd", "pwsh", "powershell", "bash", "sh"}:
            if head in {"pwsh", "powershell"} and flags & {"-encodedcommand", "-enc", "-ec", "-e"}:
                return reject("shell_encoded_command", "Encoded PowerShell (-EncodedCommand) cannot be inspected before execution.",
                              "Submit the command as plain text.")
            for index, arg in enumerate(args[:-1]):
                if arg.casefold() in {"-command", "-c", "/c", "/k"}:
                    if _depth >= 3:
                        return reject("shell_nesting_limit", "Too many nested shell commands.",
                                      "Pass the intended operation directly.")
                    tail = args[index + 1:]
                    script = strip_quotes(tail[0]) if len(tail) == 1 else " ".join(tail)
                    reason = destructive_shell_denial(
                        script, cwd, workspace_root, registered_roots, find_project, _depth=_depth + 1,
                        checkpoint_paths=checkpoint_paths,
                        transaction_root=transaction_root, environment=environment, meta_warnings=meta_warnings,
                    )
                    if reason:
                        return reason
                    break
        if head in _STOP:
            return reject("shell_process_ownership", f"Direct process termination ({head}) is blocked because the process may be outside the Agent's ownership.",
                          "Use Shell Process to stop an Agent-owned process.")
        if head in _DISK or head in _SHUTDOWN:
            return reject("shell_disk_or_shutdown", "Disk and computer shutdown commands are blocked in Agent Shell.",
                          "Use read-only disk or process inspection.")
        if transaction_root and (head in {"mklink", "ln"} or (head in {"new-item", "mkdir", "md"}
                and (flags & {"symboliclink", "junction", "hardlink"}
                     or any(flag.endswith((":symboliclink", ":junction", ":hardlink")) for flag in flags)))):
            return reject("shell_checkpoint_link", "Shell cannot create links in a Unity project checkpoint.",
                          "Use a regular file inside the checkpoint.")
        if head == "robocopy" and flags & {"/mir", "/purge"}:
            return reject("shell_destructive_mirror", "Destructive directory mirroring is blocked.",
                          "Copy the exact files without mirroring or purging.")
        write_paths = [words[i + 1] for i, word in enumerate(words[:-1]) if word in {">", ">>"}]
        if head == "git":
            for index, raw in enumerate(args):
                if raw == "--":
                    break
                if raw.startswith("--output="):
                    write_paths.append(raw.split("=", 1)[1])
                if raw == "--output" and index + 1 < len(args):
                    write_paths.append(args[index + 1])
        removal_paths = []
        if head in _REMOVE | _MOVE and "-whatif" not in flags:
            tree = bool(flags & {"-recurse", "/s", "--recursive"}) or any(
                re.fullmatch(r"-[rfivd]*r[rfivd]*", word, re.I) for word in args
            )
            raw_paths = list(shell_targets(args))
            paths = raw_paths
            if head in _MOVE and len(paths) >= 2:
                named_destination = next(shell_option_paths(args, "-destination", "-newname"), None)
                if named_destination == paths[0]:
                    paths = [paths[1], paths[0], *paths[2:]]
                source = literal_shell_path(paths[0], cwd, environment)
                destination = literal_shell_path(paths[1], cwd, environment)
                if source is not None and head in {"rename-item", "ren", "rename", "rni"}:
                    destination = source.parent / strip_quotes(paths[1])
                elif source is not None and destination is not None and destination.is_dir():
                    destination /= source.name
                if destination is not None:
                    paths = [paths[0], str(destination), *paths[2:]]
            if denial := checkpoint_denial(paths, removing=len(paths) if head in _REMOVE else 1):
                return denial
            if transaction_root:
                removal_paths = paths
                sources = paths if head in _REMOVE else paths[:1]
                for path in sources:
                    target = literal_shell_path(path, cwd, environment)
                    if target is not None and not _checkpoint_path_issue(target, transaction_root):
                        if member := _unrestorable_member(target):
                            return reject("shell_directory_not_restorable", "The checkpoint requires an inspectable directory without links or Git metadata.",
                                          "Select only the exact regular files covered by the checkpoint.", path, member=member)
                if head in _MOVE and len(paths) >= 2:
                    if source is not None and not is_path_within(source, transaction_root):
                        if destination is not None and meta_warnings is not None:
                            warning = _meta_warning(source, destination, transaction_root)
                            if warning and warning not in meta_warnings:
                                meta_warnings.append(warning)
                        return reject("shell_move_source_outside_checkpoint", "Moving or renaming the source would remove it outside the Unity Shell checkpoint.",
                                      "Copy the exact source into Assets first.", paths[0])
            else:
                unresolved = None
                for path in raw_paths:
                    protected = _protected_path(path, cwd, roots, find_project, tree=tree)
                    if protected:
                        return reject("shell_protected_removal", f"The removal or move target {path!r} is protected.",
                                      "Use the dedicated VRCForge tool for an exact asset.", path)
                    if tree and protected is None:
                        unresolved = path
                if unresolved is not None:
                    return reject("shell_removal_target_unresolved",
                                  f"Shell cannot resolve the recursive removal or move target {unresolved!r} before execution.",
                                  "Obtain the exact target first, then supply its literal absolute path for review.", unresolved)
        if head in _CONTENT and "-whatif" not in flags:
            paths = list(shell_option_paths(args, "-path", "-literalpath", "-filepath")) or list(shell_targets(args))[:1]
            if head in {"mkdir", "md", "new-item"} and (name := next(shell_option_paths(args, "-name"), "")):
                directory = next(shell_option_paths(args, "-path", "-literalpath"), ".")
                paths = [str(Path(strip_quotes(directory)) / strip_quotes(name))]
            write_paths.extend(paths)
        if head in _COPY and "-whatif" not in flags:
            targets = list(shell_targets(args))
            source = next(shell_option_paths(args, "-path", "-literalpath"), targets[0] if targets else "")
            destination = next(shell_option_paths(args, "-destination"), targets[1] if len(targets) > 1 else "")
            if source and destination:
                dest_path = literal_shell_path(destination, cwd, environment)
                source_path = literal_shell_path(source, cwd, environment)
                if dest_path is not None and source_path is not None and dest_path.is_dir():
                    dest_path /= source_path.name
                if transaction_root and (dest_path is None or source_path is None):
                    unresolved = source if source_path is None else destination
                    return reject("shell_copy_target_unresolved", f"The Unity Shell checkpoint cannot resolve Copy-Item path {unresolved}.",
                                  "The checkpoint requires literal paths and a destination inside its scope.", unresolved)
                if transaction_root and source_path is not None and (member := _unrestorable_member(source_path)):
                    return reject("shell_copy_tree_not_restorable", "The checkpoint requires an inspectable source without links or Git metadata.",
                                  "Copy only regular files to literal destinations inside the checkpoint.", source, member=member)
                if meta_warnings is not None and transaction_root and dest_path is not None and source_path is not None:
                    warning = _meta_warning(source_path, dest_path, transaction_root)
                    if warning and warning not in meta_warnings:
                        meta_warnings.append(warning)
                write_paths.append(str(dest_path) if dest_path is not None else destination)
        if denial := checkpoint_denial(write_paths):
            return denial
        if transaction_root:
            for path in write_paths + removal_paths:
                target = literal_shell_path(path, cwd, environment)
                if target is None:
                    return reject("shell_write_target_unresolved",
                                  f"The write target {path!r} is not statically resolvable for the Unity Shell checkpoint.",
                                  f"Use a literal write target inside {transaction_root} and keep checkpoint approval enabled.", path)
                if issue := _checkpoint_path_issue(target, transaction_root):
                    return reject(issue[0], issue[1],
                                  f"Use a literal path to a regular file or directory beneath {transaction_root}.", path)
        elif any(_protected_path(path, cwd, roots, find_project, tree=False) for path in write_paths):
            return reject("shell_protected_write", "Shell cannot overwrite or clear a protected project or application file.",
                          "Use the dedicated VRCForge tool for the exact asset.")
        if head in _LOCATION:
            paths = list(shell_targets([word for word in args if word.casefold() != "/d"]))
            if len(paths) == 1 and not any(ch in paths[0] for ch in "$%*?"):
                cwd = cwd / strip_quotes(paths[0]).replace("\\", os.sep)
    return None


def irreversible_shell_reason(
    command: str,
    *,
    segments: Iterable[list[str]] | None = None,
    _depth: int = 0,
) -> str:
    for words in segments if segments is not None else _segments(command):
        if not words:
            continue
        head = _name(words[0])
        args = words[1:]
        if head in {"cmd", "pwsh", "powershell", "bash", "sh"}:
            for index, arg in enumerate(args[:-1]):
                if arg.casefold() in {"-command", "-c", "/c", "/k"}:
                    if _depth < 3:
                        tail = args[index + 1:]
                        script = strip_quotes(tail[0]) if len(tail) == 1 else " ".join(tail)
                        reason = irreversible_shell_reason(script, _depth=_depth + 1)
                        if reason:
                            return reason
                    break
        if head != "git":
            continue
        verb, rest = _git_subcommand(args)
        before_dd = rest[:rest.index("--")] if "--" in rest else rest
        lowered = [item.casefold() for item in before_dd]
        if verb == "push" and not any(opt in {"-n", "--dry-run"} for opt in lowered):
            return "git push publishes changes to a remote repository and cannot be undone (不可撤回)."
        if verb == "gc" and any(
            opt == "--prune" or (opt.startswith("--prune=") and opt != "--prune=never")
            for opt in lowered
        ):
            return "git gc --prune permanently deletes unreachable Git objects and cannot be undone (不可撤回)."
        if verb == "prune" and not any(opt in {"-n", "--dry-run"} for opt in lowered):
            return "git prune permanently deletes unreachable Git objects and cannot be undone (不可撤回)."
        if verb == "reflog":
            subcommand = next((item for item in lowered if not item.startswith("-")), "")
            if subcommand in {"expire", "delete"}:
                return f"git reflog {subcommand} permanently removes reflog history and cannot be undone (不可撤回)."
        if verb in {"filter-branch", "filter-repo"}:
            return f"git {verb} rewrites Git history permanently and cannot be undone (不可撤回)."
    return ""
