"""Check workspace backend growth, or compare the legacy roots at two revisions."""
import argparse
import ast
import json
import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PATHS = ("dashboard_server.py", "runtime_planner_service.py", "agent_gateway.py")
RATCHET = "packaging/backend_growth_ratchet.json"


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def git_paths(*args: str) -> set[str]:
    return {os.fsdecode(path) for path in git(*args).split(b"\0") if path}


def line_count(blob: bytes) -> int:
    return blob.count(b"\n") + int(bool(blob) and not blob.endswith(b"\n"))


def physical_lines(revision: str, path: str) -> int | None:
    if not git("ls-tree", "-z", revision, "--", path):
        return None
    return line_count(git("cat-file", "blob", f"{revision}:{path}"))


def commit_id(ref: str) -> str:
    return git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def compare_legacy_roots(base: str, tip: str) -> int:
    base, tip = commit_id(base), commit_id(tip)
    git("merge-base", "--is-ancestor", base, tip)
    failed = False
    for path in PATHS:
        before, after = physical_lines(base, path), physical_lines(tip, path)
        message = f"{path}: {before or 0} -> {after or 0}"
        if before is None and after is not None:
            message += " (retired path restored)"
            failed = True
        elif before is not None and after is not None and after > before:
            message += " (grew)"
            failed = True
        print(message)
    return int(failed)


def workspace_check(base_ref: str | None) -> int:
    baseline = json.loads((ROOT / RATCHET).read_text(encoding="utf-8"))
    daily_buffer = baseline["daily_buffer"]
    roots = baseline["root"]
    exceptions = baseline["backend_over_600"]
    tracked = git_paths("ls-files", "-z", "--", ":(top,glob)*.py", "backend/*.py")
    tracked_roots = {path for path in tracked if "/" not in path}
    untracked_backend = git_paths("ls-files", "--others", "--exclude-standard", "-z", "--", "backend/*.py")
    base = commit_id(base_ref) if base_ref is not None else None
    # History identifies new files, even if a batch enrolls them in its own
    # exception list. Only the JSON anchor sets an existing file's allowance.
    revisions = git("rev-list", "--first-parent", "--max-count=2", "HEAD").decode().splitlines()
    if base:
        revisions = [revisions[0], base]
    added = set()
    for revision in dict.fromkeys(revisions):
        if git("ls-tree", revision, "--", RATCHET):
            added.update(git_paths("diff", "--name-only", "--diff-filter=A", "--no-renames", "-z",
                                   revision, "--", ":(top,glob)*.py", "backend/*.py"))
    existing_roots = roots.keys() - added
    errors = [f"{path}: new tracked root module" for path in sorted(tracked_roots - existing_roots)]

    for path in PATHS[1:]:
        if os.path.lexists(ROOT / path):
            errors.append(f"{path}: retired path restored")
    dashboard = ROOT / PATHS[0]
    if dashboard.is_file():
        source = dashboard.read_bytes()
        size = line_count(source)
        if size > 25:
            errors.append(f"{dashboard.name}: entry point exceeds 25 lines")
        if base:
            before = physical_lines(base, dashboard.name)
            if before is not None and size > before:
                errors.append(f"{dashboard.name}: grew from {before} to {size} lines since {base[:8]}")
        # Python decorators (including routes) can only attach to these definitions.
        for node in ast.walk(ast.parse(source, filename=dashboard.name)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                errors.append(f"{dashboard.name}:{node.lineno}: entry point cannot define {node.name}")

    limits = roots | exceptions
    warnings = []
    for path in sorted(tracked | untracked_backend):
        source_path = ROOT / path
        if not source_path.is_file():  # A removed module contributes zero lines.
            continue
        size = line_count(source_path.read_bytes())
        limit = 600
        if path in limits and path in tracked and path not in added:
            anchor = limits[path]
            limit = anchor + daily_buffer
            if anchor < size <= limit:
                warnings.append(f"WARNING: {path}: +{size - anchor} lines over JSON anchor {anchor}")
        if source_path.parent == ROOT / "backend/transport/http":
            limit = min(limit, 400)
        if size > limit:
            errors.append(f"{path}: {size} lines exceeds {limit}")

    for warning in warnings:
        print(warning)
    for error in errors:
        print(error)
    print(f"Backend growth check: {len(tracked_roots)} tracked root modules, "
          f"{len(tracked - tracked_roots) + len(untracked_backend)} backend modules, {len(errors)} errors.")
    return int(bool(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("refs", nargs="*", metavar="REF")
    parser.add_argument("--check", action="store_true", help="Check the working tree against the backend ratchet (default).")
    parser.add_argument("--base-ref", help="Also check the batch base for new roots and dashboard entry point growth.")
    args = parser.parse_args()
    if not args.refs:
        return workspace_check(args.base_ref)
    if len(args.refs) != 2 or args.check or args.base_ref is not None:
        parser.error("use --check [--base-ref REF] or supply BASE TIP")
    return compare_legacy_roots(*args.refs)


if __name__ == "__main__":
    raise SystemExit(main())
