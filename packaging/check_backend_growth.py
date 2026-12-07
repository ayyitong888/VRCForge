"""Compare the three legacy backend files at the endpoints of a batch or PR."""
import argparse
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PATHS = ("dashboard_server.py", "runtime_planner_service.py", "agent_gateway.py")


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def physical_lines(revision: str, path: str) -> int | None:
    if not git("ls-tree", "-z", revision, "--", path):
        return None
    blob = git("cat-file", "blob", f"{revision}:{path}")
    return blob.count(b"\n") + int(bool(blob) and not blob.endswith(b"\n"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("tip")
    args = parser.parse_args()
    base, tip = (git("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()
                 for rev in (args.base, args.tip))
    git("merge-base", "--is-ancestor", base, tip)
    failed = False
    for path in PATHS:
        before, after = physical_lines(base, path), physical_lines(tip, path)
        message = f"{path}: {before if before is not None else 'absent'} -> {after if after is not None else 'absent'}"
        if before is None and after is not None:
            message += " (retired path restored)"
            failed = True
        elif before is not None and after is not None and after > before:
            message += " (grew)"
            failed = True
        print(message)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
