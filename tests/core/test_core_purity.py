"""Keep ambient effects and Shell/command dependencies out of Core."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path


_FORBIDDEN_IMPORTS = frozenset({
    "tela.shell", "tela.commands",
    "io", "os", "pathlib", "shutil", "tempfile",
    "http", "httpx", "socket", "requests", "urllib.request", "mcp",
    "subprocess", "multiprocessing", "time", "random", "secrets",
})
_FORBIDDEN_CALLS = frozenset({
    "builtins.open", "builtins.input", "builtins.print",
    "datetime.datetime.now", "datetime.datetime.utcnow", "datetime.datetime.today",
    "datetime.date.today",
})


def _imports(tree: ast.AST, package: str) -> Iterator[tuple[str, str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.asname or alias.name, alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = resolve_name("." * node.level + module, package)
            for alias in node.names:
                yield alias.asname or alias.name, f"{module}.{alias.name}", node.lineno


def _dotted_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted_name(node.value)}.{node.attr}"
    return ""


def test_core_import_and_effect_boundaries() -> None:
    core = Path(__file__).resolve().parents[2] / "src" / "tela" / "core"
    paths = sorted(core.rglob("*.py"))
    assert paths, f"No Core modules found under {core}"
    violations: list[str] = []
    for path in paths:
        relpath = path.relative_to(core)
        package = ".".join(("tela", "core", *relpath.parts[:-1]))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relpath))
        imports: dict[str, str] = {}
        for local, source, lineno in _imports(tree, package):
            imports[local] = source
            if any(source == prefix or source.startswith(prefix + ".") for prefix in _FORBIDDEN_IMPORTS):
                violations.append(f"{relpath}:{lineno}: imports {source}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _dotted_name(node.func)
            base, dot, tail = name.partition(".")
            resolved = imports.get(base, f"builtins.{base}") + dot + tail
            # Core currently uses asyncio's exception type, not its executors,
            # event loop, streams, subprocess APIs or clock.
            if resolved in _FORBIDDEN_CALLS or resolved.startswith("asyncio."):
                violations.append(f"{relpath}:{node.lineno}: calls {resolved}")
    assert not violations, "Core purity violations:\n" + "\n".join(violations)
