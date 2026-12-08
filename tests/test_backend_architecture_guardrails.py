"""Check production import boundaries without importing the application."""
import ast
from graphlib import TopologicalSorter
from importlib.util import resolve_name
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
LEGACY_ROOTS = {"dashboard_server", "agent_gateway", "runtime_planner_service"}
HTTP_ROUTERS = "backend.transport.http"


@pytest.fixture(scope="module")
def imports():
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

    graph = {}
    for module, path in files.items():
        source = (ROOT / path).read_bytes()
        # Outside backend only imports of the three legacy roots are relevant.
        if path.parts[0] != "backend" and not any(root.encode() in source for root in LEGACY_ROOTS):
            continue
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        targets = set()
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if isinstance(node, ast.Import):
                targets.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                for alias in node.names:
                    child = f"{base}.{alias.name}"
                    targets.add(child if child in files else base)
        graph[module] = targets
    return graph


def test_product_code_does_not_import_legacy_roots(imports):
    assert not sorted((source, target) for source, targets in imports.items() for target in targets
                      if target.partition(".")[0] in LEGACY_ROOTS)


def test_backend_file_dependencies_are_acyclic(imports):
    backend = {module for module in imports if module == "backend" or module.startswith("backend.")}
    # CycleError includes the closed chain of modules that introduced the cycle.
    TopologicalSorter({module: imports[module] & backend for module in sorted(backend)}).prepare()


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
