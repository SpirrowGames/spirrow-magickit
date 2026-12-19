"""The subprocess allow-list matches the code (service-user r3 Obj-2-11)."""

from __future__ import annotations

import ast
from pathlib import Path

from magickit.subprocess_allowlist import SUBPROCESS_CALL_SITES

PKG = Path(__file__).resolve().parents[2] / "src" / "magickit"
SPAWNERS = {
    ("subprocess", "run"), ("subprocess", "Popen"), ("subprocess", "call"),
    ("subprocess", "check_call"), ("subprocess", "check_output"),
    ("asyncio", "create_subprocess_exec"), ("asyncio", "create_subprocess_shell"),
    ("os", "system"), ("os", "popen"), ("os", "execv"), ("os", "execvp"),
    ("os", "execve"), ("os", "spawnv"), ("os", "posix_spawn"),
}


def _call_sites() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        stack: list[str] = []

        class Visitor(ast.NodeVisitor):
            def _scope(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_FunctionDef = visit_AsyncFunctionDef = _scope

            def visit_Attribute(self, node):
                if isinstance(node.value, ast.Name) and (node.value.id, node.attr) in SPAWNERS:
                    found.add((rel, stack[-1] if stack else "<module>"))
                self.generic_visit(node)

            def visit_ImportFrom(self, node):
                if node.module in ("subprocess", "asyncio", "os") and any(
                    (node.module, a.name) in SPAWNERS for a in node.names
                ):
                    found.add((rel, f"<from {node.module} import>"))

        Visitor().visit(tree)
    return found


def test_every_call_site_is_listed():
    sites = _call_sites()
    assert sites - set(SUBPROCESS_CALL_SITES) == set(), "unlisted child-process call sites"
    assert set(SUBPROCESS_CALL_SITES) - sites == set(), "listed call sites that no longer exist"
