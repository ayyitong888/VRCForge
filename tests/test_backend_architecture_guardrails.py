"""Check production import boundaries without importing the application."""
import ast
import json
from graphlib import TopologicalSorter
from importlib.util import resolve_name
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
LEGACY_ROOTS = {"dashboard_server", "agent_gateway", "runtime_planner_service"}
HTTP_ROUTERS = "backend.transport.http"


class _RuntimeImportVisitor(ast.NodeVisitor):
    """Collect runtime imports while ignoring only the TYPE_CHECKING body."""

    def __init__(self, files, package):
        self.files = files
        self.package = package
        self.targets = set()
        self.typing_aliases = set()
        self.type_checking_names = set()

    def visit_If(self, node):
        negated = isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not)
        test = node.test.operand if negated else node.test
        if ((isinstance(test, ast.Name) and test.id in self.type_checking_names)
                or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
                    and isinstance(test.value, ast.Name) and test.value.id in self.typing_aliases)):
            for child in node.body if negated else node.orelse:
                self.visit(child)
            return
        self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Store):
            self.type_checking_names.discard(node.id)
            self.typing_aliases.discard(node.id)

    def visit_Import(self, node):
        for alias in node.names:
            if alias.name == "typing":
                self.typing_aliases.add(alias.asname or "typing")
        self.targets.update(alias.name for alias in node.names)

    def visit_ImportFrom(self, node):
        if node.level == 0 and node.module == "typing":
            for alias in node.names:
                if alias.name == "TYPE_CHECKING":
                    self.type_checking_names.add(alias.asname or alias.name)
        base = resolve_name("." * node.level + (node.module or ""), self.package)
        for alias in node.names:
            child = f"{base}.{alias.name}"
            self.targets.add(child if child in self.files else base)


@pytest.fixture(scope="module")
def product_files():
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.py",
         ":(exclude)tests/**", ":(exclude)packaging/**", ":(exclude)scripts/**",
         ":(exclude)setup/**", ":(exclude)reports/**"],
        cwd=ROOT,
    )
    files = {}
    for name in os.fsdecode(paths).split("\0"):
        path = Path(name)
        if name and (ROOT / path).is_file():
            parts = path.parent.parts if path.name == "__init__.py" else path.with_suffix("").parts
            files[".".join(parts)] = path
    return files


@pytest.fixture(scope="module")
def imports(product_files):
    graph = {}
    for module, path in product_files.items():
        source = (ROOT / path).read_bytes()
        # Outside backend only imports of the three legacy roots are relevant.
        if path.parts[0] != "backend" and not any(root.encode() in source for root in LEGACY_ROOTS):
            continue
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        visitor = _RuntimeImportVisitor(product_files, package)
        visitor.visit(ast.parse(source, filename=str(path)))
        graph[module] = visitor.targets
    return graph


def test_product_code_does_not_import_legacy_roots(imports):
    assert not sorted((source, target) for source, targets in imports.items() for target in targets
                      if target.partition(".")[0] in LEGACY_ROOTS)


def test_backend_file_dependencies_are_acyclic(imports):
    backend = {module for module in imports if module == "backend" or module.startswith("backend.")}
    # CycleError includes the closed chain of modules that introduced the cycle.
    TopologicalSorter({module: imports[module] & backend for module in sorted(backend)}).prepare()


def test_backend_does_not_add_root_dependencies(product_files, imports):
    from tests.backend_root_imports import ROOT_IMPORTS

    roots = {module for module, path in product_files.items() if path.parent == Path(".")}
    actual = {source: targets & roots for source, targets in imports.items()
              if product_files[source].parts[0] == "backend" and targets & roots}
    # Requiring removal of stale allowances prevents a retired edge from silently returning.
    assert actual == ROOT_IMPORTS


def test_backend_imports_follow_layers(imports):
    # All domain packages share the layer between common and application.
    layers = {"common": 0, "application": 2, "transport": 3, "host": 4}

    def layer(module):
        return layers.get(module.split(".")[1], 1)

    assert not sorted((source, target) for source, targets in imports.items() if source.startswith("backend.")
                      for target in targets if target.startswith("backend.") and layer(target) > layer(source))


def test_http_routers_do_not_import_one_another(imports):
    routers = {module for module in imports if module == HTTP_ROUTERS or module.rpartition(".")[0] == HTTP_ROUTERS}
    assert not sorted((source, target) for source in routers for target in imports[source] & routers
                      if source != target)


def test_type_checking_imports_are_not_runtime_dependencies():
    visitor = _RuntimeImportVisitor({"pkg", "pkg.runtime", "pkg.forbidden", "pkg.elsewhere"}, "pkg")
    visitor.visit(ast.parse("""
from typing import TYPE_CHECKING as TC
import typing as t
if TC:
    import pkg.forbidden
else:
    import pkg.elsewhere
if t.TYPE_CHECKING:
    import pkg.forbidden
import pkg.runtime
"""))
    assert "pkg.forbidden" not in visitor.targets
    assert {"pkg.elsewhere", "pkg.runtime"} <= visitor.targets


def test_same_named_runtime_flag_is_not_treated_as_type_checking():
    visitor = _RuntimeImportVisitor({"pkg", "pkg.runtime"}, "pkg")
    visitor.visit(ast.parse("""
from typing import TYPE_CHECKING
if not TYPE_CHECKING:
    import pkg.runtime
else:
    import pkg.type_only
TYPE_CHECKING = True
if TYPE_CHECKING:
    import pkg.rebound
"""))
    assert visitor.targets == {"typing", "pkg.runtime", "pkg.rebound"}


@pytest.fixture
def growth_repo(tmp_path):
    package = tmp_path / "packaging"
    package.mkdir()
    for name in ("check_backend_growth.py", "backend_growth_ratchet.json"):
        shutil.copyfile(ROOT / "packaging" / name, package / name)
    baseline = json.loads((package / "backend_growth_ratchet.json").read_text(encoding="utf-8"))
    path = "backend/agent/loop.py"
    anchor = baseline["backend_over_600"][path]
    module = tmp_path / path
    module.parent.mkdir(parents=True)
    # A committed intermediate reduction must not silently tighten the JSON limit.
    module.write_text("# line\n" * (anchor - 10), encoding="utf-8")
    shutil.copyfile(ROOT / "dashboard_server.py", tmp_path / "dashboard_server.py")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "intermediate reduction"], cwd=tmp_path, check=True)
    return tmp_path, module, anchor


def _run_growth_cli(root):
    return subprocess.run(
        [sys.executable, "packaging/check_backend_growth.py"],
        cwd=root, text=True, capture_output=True,
    )


@pytest.mark.parametrize(("delta", "exit_code"), [(1, 0), (50, 0), (51, 1)])
def test_growth_cli_applies_json_anchor_after_committed_reduction(growth_repo, delta, exit_code):
    root, module, anchor = growth_repo
    module.write_text("# line\n" * (anchor + delta), encoding="utf-8")
    result = _run_growth_cli(root)
    assert result.returncode == exit_code, result.stdout + result.stderr
    if exit_code == 0:
        assert f"WARNING: backend/agent/loop.py: +{delta} lines" in result.stdout
    else:
        assert f"backend/agent/loop.py: {anchor + delta} lines exceeds {anchor + 50}" in result.stdout


@pytest.mark.parametrize(("path", "lines", "error"), [
    ("new_root.py", 1, "new tracked root module"),
    ("dashboard_server.py", 26, "entry point exceeds 25 lines"),
    ("backend/new_module.py", 601, "601 lines exceeds 600"),
    ("backend/transport/http/new_router.py", 401, "401 lines exceeds 400"),
])
def test_growth_cli_enforces_hard_limits(growth_repo, path, lines, error):
    root, _, _ = growth_repo
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text("# line\n" * lines, encoding="utf-8")
    subprocess.run(["git", "add", path], cwd=root, check=True)
    result = _run_growth_cli(root)
    assert result.returncode == 1
    assert f"{path}: {error}" in result.stdout
