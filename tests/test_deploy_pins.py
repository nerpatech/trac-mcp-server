"""The deploy pins are tracked and cover every runtime dependency (Trac #109).

Until #109 the pin set lived only as an untracked file in debian's deploy
clone. These tests hold the pins to the dependencies: they must cover every
runtime dependency, direct and transitive, and each must satisfy its
specifier. The dependencies in turn are held to the code: every package
``src/`` imports is declared in pyproject.toml (Trac #280).
"""

import ast
import importlib.metadata
import re
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

REPO = Path(__file__).resolve().parent.parent
PINS = REPO / "constraints" / "deploy.txt"


def _norm(name: str) -> str:
    """PEP 503 name normalisation, so `PyYAML` matches `pyyaml`."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _pins() -> dict[str, Version]:
    pins = {}
    for line in PINS.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, version = line.partition("==")
        assert sep, (
            f"constraints/deploy.txt: not an exact pin: {line!r}"
        )
        pins[_norm(name)] = Version(version)
    return pins


def _runtime_deps() -> list[Requirement]:
    with open(REPO / "pyproject.toml", "rb") as f:
        deps = tomllib.load(f)["project"]["dependencies"]
    return [Requirement(d) for d in deps]


def _imported_modules(tree: ast.AST) -> set[str]:
    """Top-level names of every absolute import, at any depth."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name.partition(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            assert node.module is not None
            found.add(node.module.partition(".")[0])
    return found


def test_every_imported_package_is_declared():
    # An import that works only because another dependency pulls the
    # package in breaks when that dependency drops it (Trac #280).
    imported: dict[str, str] = {}
    for path in sorted((REPO / "src").rglob("*.py")):
        for module in _imported_modules(ast.parse(path.read_text())):
            imported.setdefault(module, str(path.relative_to(REPO)))
    third_party = (
        set(imported) - sys.stdlib_module_names - {"trac_mcp_server"}
    )
    assert "requests" in third_party, (
        f"walk found too little to be real: {sorted(imported)}"
    )
    declared = {_norm(r.name) for r in _runtime_deps()}
    providers = importlib.metadata.packages_distributions()
    undeclared = [
        f"{module} ({imported[module]})"
        for module in sorted(third_party)
        if not declared & {_norm(d) for d in providers.get(module, [])}
    ]
    assert not undeclared, (
        f"imported in src/ but not declared: {undeclared}"
    )


def test_every_runtime_dependency_is_pinned():
    pins = _pins()
    missing = [
        r.name for r in _runtime_deps() if _norm(r.name) not in pins
    ]
    assert not missing, f"runtime dependencies with no pin: {missing}"


def test_every_pin_satisfies_its_specifier():
    # Every GitHub job installs with `-c constraints/deploy.txt` (#262), so
    # pip would refuse a pin pyproject.toml no longer accepts -- but only
    # when a job runs a fresh install. This test names the offending pin
    # and package up front, instead of failing on the deploy host after
    # the deploy has already pulled.
    pins = _pins()
    rejected = [
        f"{r.name}: pinned {pins[_norm(r.name)]}, pyproject wants {r.specifier}"
        for r in _runtime_deps()
        if _norm(r.name) in pins
        and not r.specifier.contains(
            pins[_norm(r.name)], prereleases=True
        )
    ]
    assert not rejected, rejected


def test_every_transitive_dependency_is_pinned():
    # The root is pyproject.toml's runtime dependencies (no extras, so the
    # dev extra stays out), not the installed trac-mcp-server metadata: an
    # editable install's metadata goes stale after a pyproject edit until the
    # venv is reinstalled (scripts/check_env.py seeds its walk the same way,
    # for the same reason). Below the root it walks the installed metadata,
    # following the extras each requirement asks for (pyright[nodejs] pulls
    # in nodejs-wheel-binaries) and skipping requirements whose marker is
    # false here.
    pins = _pins()
    seen: set[tuple[str, frozenset[str]]] = set()
    todo: list[tuple[str, frozenset[str]]] = []

    def push(reqs: list[Requirement], extras: frozenset[str]) -> None:
        envs = [{"extra": e} for e in extras] or [{"extra": ""}]
        for req in reqs:
            if req.marker and not any(
                req.marker.evaluate(e) for e in envs
            ):
                continue
            todo.append((req.name, frozenset(req.extras)))

    push(_runtime_deps(), frozenset())
    while todo:
        name, extras = todo.pop()
        if (_norm(name), extras) in seen:
            continue
        seen.add((_norm(name), extras))
        dist = importlib.metadata.distribution(name)
        push(
            [Requirement(spec) for spec in dist.requires or []], extras
        )
    names = {name for name, _ in seen} - {"trac-mcp-server"}
    assert len(names) > 20, f"walk found too little to be real: {names}"
    missing = sorted(n for n in names if n not in pins)
    assert not missing, (
        f"transitive dependencies with no pin: {missing}"
    )


def test_package_itself_is_not_pinned():
    # `pip install -c constraints/deploy.txt .` installs the checkout; a pin on
    # the package itself would fight it.
    assert "trac-mcp-server" not in _pins()
