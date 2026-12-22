"""The subprocess allow-list matches the code (service-user r3 Obj-2-11).

#207 round 1 finding 16: the guard has to catch every way a call site can be
written -- ``subprocess.run``, ``import subprocess as sp; sp.run``,
``from subprocess import run as r; r(...)`` -- and every spawner family, not
only the spellings the allow-list happens to use. The guard itself is pinned
by ``test_the_guard_catches_every_spelling``.
"""

from __future__ import annotations

import ast
from collections import Counter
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
    "asyncio.subprocess": {"create_subprocess_exec", "create_subprocess_shell"},
    "os": _OS_SPAWNERS,
    "pty": {"spawn", "fork"},
    "multiprocessing": None,
    "concurrent.futures": {"ProcessPoolExecutor"},
}


# Constants and exception classes of a whole-module spawner start nothing.
NOT_SPAWNING = {"PIPE", "DEVNULL", "STDOUT", "CalledProcessError", "TimeoutExpired",
                "SubprocessError", "CompletedProcess"}


def _spawns_qualname(qual: str) -> bool:
    """Whether a fully qualified name (``concurrent.futures.ProcessPoolExecutor``) starts a child."""
    parts = qual.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        module, rest = ".".join(parts[:cut]), parts[cut:]
        if module not in SPAWNERS:
            continue
        names = SPAWNERS[module]
        if names is None:
            return not any(r.startswith("_") for r in rest) and rest[-1] not in NOT_SPAWNING
        return len(rest) == 1 and rest[0] in names
    return False


def _chain(node: ast.AST) -> list[str] | None:
    """``a.b.c`` as ``["a", "b", "c"]``; None when the base is not a plain name."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return [node.id, *reversed(parts)]


def _bindings(body_owner: ast.AST) -> dict[str, str | None]:
    """Names bound directly in one scope: an import maps to its qualified
    target, any other binding (parameter, assignment, def, ...) to None."""
    out: dict[str, str | None] = {}
    if isinstance(body_owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        a = body_owner.args
        for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg):
            if arg is not None:
                out[arg.arg] = None
    todo = list(ast.iter_child_nodes(body_owner))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
                else:  # ``import concurrent.futures`` binds ``concurrent``
                    out[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                out[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out[node.name] = None
            continue  # a nested scope's own bindings are not this scope's
        elif isinstance(node, ast.Lambda):
            continue
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            out[node.id] = None
        elif isinstance(node, ast.alias):
            continue
        todo.extend(ast.iter_child_nodes(node))
    return out


def call_sites_in(source: str, rel: str) -> Counter:
    """Spawning calls per ``(rel, qualified enclosing scope)``, counted.

    Names resolve through the scope chain, innermost first, so a local
    binding shadows an import (#218 r1 objection 13), and attribute chains
    resolve through the import that binds their base (objection 11). A
    spawner that is referenced but not called is counted under the key
    ``(rel, "<reference> scope")``: the allow-list never lists such a key,
    so an escape fails the guard instead of passing as a call site.
    """
    tree = ast.parse(source)
    found: Counter = Counter()
    scopes: list[tuple[str, dict[str, str | None], bool]] = [("", _bindings(tree), False)]

    def resolve(node: ast.AST) -> str | None:
        chain = _chain(node)
        if chain is None:
            return None
        # Class bodies are not visible from functions nested in them.
        for i in range(len(scopes) - 1, -1, -1):
            name, binds, is_class = scopes[i]
            if is_class and i != len(scopes) - 1:
                continue
            if chain[0] in binds:
                target = binds[chain[0]]
                if target is None:
                    return None
                return ".".join([target, *chain[1:]])
        return None

    def scope_name() -> str:
        names = [n for n, _, _ in scopes[1:]]
        return ".".join(names) if names else "<module>"

    class Visitor(ast.NodeVisitor):
        def _scope(self, node, is_class=False):
            for d in node.decorator_list:
                self.visit(d)
            scopes.append((node.name, _bindings(node), is_class))
            for child in node.body:
                self.visit(child)
            scopes.pop()

        def visit_FunctionDef(self, node):
            # A spawner given as a parameter default is that function's call
            # site (``spawn=asyncio.create_subprocess_exec`` in
            # web/develop_prs.py::run_ownership): the call itself goes
            # through the parameter, which resolves to nothing.
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is None:
                    continue
                qual = resolve(default)
                if qual is not None and _spawns_qualname(qual):
                    outer = scope_name()
                    key = node.name if outer == "<module>" else f"{outer}.{node.name}"
                    found[(rel, key)] += 1
                else:
                    self.visit(default)
            self._scope(node)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            for b in (*node.bases, *node.keywords):
                self.visit(b)
            self._scope(node, is_class=True)

        def visit_Call(self, node):
            qual = resolve(node.func)
            if qual is not None and _spawns_qualname(qual):
                found[(rel, scope_name())] += 1
                callee = node.func
                # Visit the receiver's parts (not the callee itself) and the arguments.
                while isinstance(callee, ast.Attribute):
                    callee = callee.value
                for arg in (*node.args, *node.keywords):
                    self.visit(arg)
                return
            self.generic_visit(node)

        def _maybe_reference(self, node):
            qual = resolve(node)
            if qual is not None and _spawns_qualname(qual):
                found[(rel, f"<reference> {scope_name()}")] += 1
                return True
            return False

        def visit_Attribute(self, node):
            if not self._maybe_reference(node):
                self.generic_visit(node)

        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load):
                self._maybe_reference(node)

    Visitor().visit(tree)
    return found


def _call_sites() -> Counter:
    found: Counter = Counter()
    for path in PKG.rglob("*.py"):
        found += call_sites_in(path.read_text(encoding="utf-8"), path.relative_to(PKG).as_posix())
    return found


def test_every_call_site_is_listed():
    counts = _call_sites()
    # One spawning call per listed scope (#218 r1 objection 12): a second
    # call in a listed function is a new, undescribed child.
    assert {k: n for k, n in counts.items() if n != 1} == {}, "more than one call per scope"
    sites = set(counts)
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
    # #218 r1 objection 11: qualified chains through a dotted import.
    "import concurrent.futures\ndef f():\n    concurrent.futures.ProcessPoolExecutor()\n",
    "import asyncio\nasync def f():\n    await asyncio.subprocess.create_subprocess_exec('x')\n",
    "import asyncio.subprocess\nasync def f():\n    await asyncio.subprocess.create_subprocess_shell('x')\n",
    "def f():\n    import subprocess\n    subprocess.run(['x'])\n",
])
def test_the_guard_catches_every_spelling(source):
    assert call_sites_in(source, "x.py") == {("x.py", "f"): 1}


def test_a_second_call_in_a_listed_scope_is_counted():
    # #218 r1 objection 12: two calls in one function are two, and methods
    # of the same name in different classes are different scopes.
    source = ("import subprocess\nclass A:\n    def r(self):\n        subprocess.run(['a'])\n"
              "        subprocess.run(['b'])\nclass B:\n    def r(self):\n"
              "        subprocess.run(['c'])\n")
    assert call_sites_in(source, "x.py") == {("x.py", "A.r"): 2, ("x.py", "B.r"): 1}


def test_a_reference_is_an_escape_not_a_call_site():
    # #218 r1 objection 13: a spawner returned, not called, is its own key,
    # which the allow-list never lists.
    source = "from subprocess import run\ndef f():\n    return run\n"
    assert call_sites_in(source, "x.py") == {("x.py", "<reference> f"): 1}


def test_a_spawner_default_is_the_functions_call_site():
    source = ("import asyncio\nasync def f(spawn=asyncio.create_subprocess_exec):\n"
              "    await spawn('x')\n")
    assert call_sites_in(source, "x.py") == {("x.py", "f"): 1}


def test_a_local_binding_shadows_the_import():
    # #218 r1 objection 13: an unrelated local ``run`` is not subprocess.run.
    source = ("from subprocess import run\ndef f(run):\n    run()\n"
              "def g():\n    run = print\n    run('x')\n")
    assert call_sites_in(source, "x.py") == {}


def test_the_guard_ignores_non_spawning_calls():
    source = ("import os\nimport subprocess\ndef f():\n    os.path.join('a')\n"
              "    subprocess._private\n    try:\n        pass\n"
              "    except subprocess.CalledProcessError:\n        subprocess.PIPE\n")
    assert call_sites_in(source, "x.py") == {}
