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
    roots = baseline["root"]
    exceptions = baseline["backend_over_600"]
    tracked = git_paths("ls-files", "-z", "--", ":(top,glob)*.py", "backend/*.py")
    tracked_roots = {path for path in tracked if "/" not in path}
    untracked_backend = git_paths("ls-files", "--others", "--exclude-standard", "-z", "--", "backend/*.py")
    errors = [f"{path}: new tracked root module" for path in sorted(tracked_roots - roots.keys())]

    for path in PATHS[1:]:
        if os.path.lexists(ROOT / path):
            errors.append(f"{path}: retired path restored")
    dashboard = ROOT / PATHS[0]
    if dashboard.is_file():
        source = dashboard.read_bytes()
        if line_count(source) > 25:
            errors.append(f"{dashboard.name}: entry point exceeds 25 lines")
        # Python decorators (including routes) can only attach to these definitions.
        for node in ast.walk(ast.parse(source, filename=dashboard.name)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                errors.append(f"{dashboard.name}:{node.lineno}: entry point cannot define {node.name}")

    limits = roots | exceptions
    sizes = {}
    for path in sorted(tracked | untracked_backend):
        source_path = ROOT / path
        if not source_path.is_file():  # A removed module contributes zero lines.
            continue
        size = sizes[path] = line_count(source_path.read_bytes())
        limit = limits.get(path, 600) if path in tracked else 600
        if source_path.parent == ROOT / "backend/transport/http":
            limit = min(limit, 400)
        if size > limit:
            errors.append(f"{path}: {size} lines exceeds {limit}")

    # A previous reduction tightens the ceiling even when the JSON is unchanged.
    # Check pending edits against HEAD and a committed batch against its base.
    revisions = git("rev-list", "--first-parent", "--max-count=2", "HEAD").decode().splitlines()
    if base_ref is not None:
        revisions = [revisions[0], commit_id(base_ref)]
    for revision in dict.fromkeys(revisions):
        if not git("ls-tree", revision, "--", RATCHET):
            continue  # A revision before the ratchet uses the recorded starting sizes.
        changed = git_paths("diff", "--name-only", "--no-renames", "-z", revision, "--", ":(top,glob)*.py", "backend/*.py")
        for path in sorted(changed & limits.keys() & sizes.keys()):
            previous = physical_lines(revision, path)
            if previous is None and path in roots:
                errors.append(f"{path}: root module added since {revision[:8]}")
            elif sizes[path] > (previous if previous is not None else 600):
                errors.append(f"{path}: grew from {previous or 0} to {sizes[path]} lines since {revision[:8]}")

    for error in errors:
        print(error)
    print(f"Backend growth check: {len(tracked_roots)} tracked root modules, "
          f"{len(tracked - tracked_roots) + len(untracked_backend)} backend modules, {len(errors)} errors.")
    return int(bool(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("refs", nargs="*", metavar="REF")
    parser.add_argument("--check", action="store_true", help="Check the working tree against the backend ratchet (default).")
    parser.add_argument("--base-ref", help="Use this batch base for the workspace ratchet (default: HEAD's first parent).")
    args = parser.parse_args()
    if not args.refs:
        return workspace_check(args.base_ref)
    if len(args.refs) != 2 or args.check or args.base_ref is not None:
        parser.error("use --check [--base-ref REF] or supply BASE TIP")
    return compare_legacy_roots(*args.refs)


if __name__ == "__main__":
    raise SystemExit(main())
