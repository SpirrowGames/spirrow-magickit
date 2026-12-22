"""The subprocess allow-list matches the code (service-user r3 Obj-2-11).

#207 round 1 finding 16: the guard has to catch every way a call site can be
written -- ``subprocess.run``, ``import subprocess as sp; sp.run``,
``from subprocess import run as r; r(...)`` -- and every spawner family, not
only the spellings the allow-list happens to use. The guard itself is pinned
by ``test_the_guard_catches_every_spelling``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from magickit.subprocess_allowlist import SUBPROCESS_CALL_SITES

PKG = Path(__file__).resolve().parents[2] / "src" / "magickit"
_OS_SPAWNERS = {
    "system", "popen", "fork", "forkpty", "posix_spawn", "posix_spawnp",
    *(f"exec{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")),
    *(f"spawn{s}" for s in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")),
}
SPAWNERS: dict[str, set[str] | None] = {
    "subprocess": None,  # every public callable: run, Popen, call, getoutput, ...
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
    "os": _OS_SPAWNERS,
    "pty": {"spawn", "fork"},
    "multiprocessing": None,
    "concurrent.futures": {"ProcessPoolExecutor"},
}


# Constants and exception classes of a whole-module spawner start nothing.
NOT_SPAWNING = {"PIPE", "DEVNULL", "STDOUT", "CalledProcessError", "TimeoutExpired",
                "SubprocessError", "CompletedProcess"}


def _spawns(module: str, name: str) -> bool:
    if module not in SPAWNERS:
        return False
    names = SPAWNERS[module]
    if names is None:
        return not name.startswith("_") and name not in NOT_SPAWNING
    return name in names


def call_sites_in(source: str, rel: str) -> set[tuple[str, str]]:
    tree = ast.parse(source)
    found: set[tuple[str, str]] = set()
    modules: dict[str, str] = {}  # local name -> spawner module
    functions: set[str] = set()  # local names bound to a spawner function
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name in SPAWNERS:
                    modules[a.asname or a.name.split(".")[0]] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                if node.module in SPAWNERS and _spawns(node.module, a.name):
                    functions.add(a.asname or a.name)
                elif f"{node.module}.{a.name}" in SPAWNERS:
                    modules[a.asname or a.name] = f"{node.module}.{a.name}"
    stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def _scope(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = _scope

        def _hit(self):
            found.add((rel, stack[-1] if stack else "<module>"))

        def visit_Attribute(self, node):
            if isinstance(node.value, ast.Name) and node.value.id in modules \
                    and _spawns(modules[node.value.id], node.attr):
                self._hit()
            self.generic_visit(node)

        def visit_Name(self, node):
            if node.id in functions:
                self._hit()

    Visitor().visit(tree)
    return found


def _call_sites() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in PKG.rglob("*.py"):
        found |= call_sites_in(path.read_text(encoding="utf-8"), path.relative_to(PKG).as_posix())
    return found


def test_every_call_site_is_listed():
    sites = _call_sites()
    assert sites - set(SUBPROCESS_CALL_SITES) == set(), "unlisted child-process call sites"
    assert set(SUBPROCESS_CALL_SITES) - sites == set(), "listed call sites that no longer exist"


@pytest.mark.parametrize("source", [
    "import subprocess\ndef f():\n    subprocess.run(['x'])\n",
    "import subprocess as sp\ndef f():\n    sp.check_output(['x'])\n",
    "from subprocess import run as r\ndef f():\n    r(['x'])\n",
    "from subprocess import Popen\ndef f():\n    Popen(['x'])\n",
    "import subprocess\ndef f():\n    subprocess.getoutput('x')\n",
    "import asyncio\nasync def f():\n    await asyncio.create_subprocess_exec('x')\n",
    "import os\ndef f():\n    os.execvpe('x', [], {})\n",
    "import os as o\ndef f():\n    o.fork()\n",
    "from os import spawnlp\ndef f():\n    spawnlp(0, 'x', 'x')\n",
    "import pty\ndef f():\n    pty.spawn('x')\n",
    "import multiprocessing\ndef f():\n    multiprocessing.Process(target=print).start()\n",
    "from concurrent.futures import ProcessPoolExecutor\ndef f():\n    ProcessPoolExecutor()\n",
    "from concurrent import futures\ndef f():\n    futures.ProcessPoolExecutor()\n",
])
def test_the_guard_catches_every_spelling(source):
    assert call_sites_in(source, "x.py") == {("x.py", "f")}


def test_the_guard_ignores_non_spawning_calls():
    source = ("import os\nimport subprocess\ndef f():\n    os.path.join('a')\n"
              "    subprocess._private\n    try:\n        pass\n"
              "    except subprocess.CalledProcessError:\n        subprocess.PIPE\n")
    assert call_sites_in(source, "x.py") == set()
