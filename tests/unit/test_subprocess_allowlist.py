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


_COMPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _bindings(body_owner: ast.AST, params: dict[str, str] | None = None) -> dict[str, set]:
    """Names bound directly in one scope, each with every value it is bound to.

    An import maps to its qualified target; a parameter whose default is a
    spawner maps to that spawner (``params``); any other binding (parameter,
    assignment, def, ...) to None. All values are kept, in no order, so a
    scope that binds one name both to a spawner and to something else is a
    conflict (#218 r2 objection 7). A comprehension's targets belong to the
    comprehension's own scope, not this one; only a walrus inside it binds
    here (objection 6).
    """
    params = params or {}
    out: dict[str, set] = {}

    def add(name: str, value: str | None) -> None:
        out.setdefault(name, set()).add(value)

    if isinstance(body_owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        a = body_owner.args
        for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg):
            if arg is not None:
                add(arg.arg, params.get(arg.arg))
    todo = list(ast.iter_child_nodes(body_owner))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    add(a.asname, a.name)
                else:  # ``import concurrent.futures`` binds ``concurrent``
                    add(a.name.split(".")[0], a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                add(a.asname or a.name, f"{node.module}.{a.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            add(node.name, None)
            continue  # a nested scope's own bindings are not this scope's
        elif isinstance(node, ast.Lambda):
            continue
        elif isinstance(node, _COMPS):
            for name in _walrus_targets(node):
                add(name, None)
            continue
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            add(node.id, None)
        elif isinstance(node, ast.alias):
            continue
        todo.extend(ast.iter_child_nodes(node))
    return out


def _target_names(target: ast.AST) -> list[str]:
    """Names an assignment target binds: through Name, Tuple, List and Starred
    only. An Attribute or Subscript binds no name, and the expressions inside
    it (visited separately) are never bindings (#218 r4 objection 1).
    """
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _target_names(elt)]
    return []


def _walrus_targets(node: ast.AST) -> list[str]:
    """Names a walrus inside a comprehension binds in the enclosing scope.

    A lambda body is its own scope, so a walrus there binds nothing here
    (#218 r3 objection 3); the lambda's defaults are still evaluated here.
    """
    out: list[str] = []
    todo = [node]
    while todo:
        sub = todo.pop()
        if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
            out.append(sub.target.id)
        if isinstance(sub, ast.Lambda):
            todo.extend(d for d in (*sub.args.defaults, *sub.args.kw_defaults) if d is not None)
            continue
        todo.extend(ast.iter_child_nodes(sub))
    return out


def _involves_spawner(value: str | None) -> bool:
    """Whether a bound value is a spawner or a module a spawner is reached through."""
    if value is None:
        return False
    return _spawns_qualname(value) or any(
        m == value or m.startswith(value + ".") for m in SPAWNERS)


def call_sites_in(source: str, rel: str) -> Counter:
    """Spawning calls per ``(rel, qualified enclosing scope)``, counted.

    Names resolve through the scope chain, innermost first, so a local
    binding shadows an import (#218 r1 objection 13), and attribute chains
    resolve through the import that binds their base (objection 11). A
    parameter whose default is a spawner is bound to that spawner, so each
    call through it counts and the default alone counts nothing (r2
    objection 5). Two keys the allow-list never lists make the guard fail
    instead of guessing: ``<reference> scope`` for a spawner referenced but
    not called, and ``<conflict> scope:name`` for a name a scope binds both
    to a spawner and to something else (r2 objection 7).
    """
    tree = ast.parse(source)
    found: Counter = Counter()
    # (name, bindings, kind) with kind "module", "function", "class" or "comp".
    scopes: list[tuple[str, dict[str, set], str]] = []

    def scope_name() -> str:
        names = [n for n, _, kind in scopes[1:] if kind != "comp"]
        return ".".join(names) if names else "<module>"

    def push(name: str, binds: dict[str, set], kind: str) -> None:
        scopes.append((name, binds, kind))
        for bound, values in binds.items():
            if len(values) > 1 and any(_involves_spawner(v) for v in values):
                found[(rel, f"<conflict> {scope_name()}:{bound}")] += 1

    def resolve(node: ast.AST) -> str | None:
        chain = _chain(node)
        if chain is None:
            return None
        # Class bodies are not visible from scopes nested in them.
        for i in range(len(scopes) - 1, -1, -1):
            _, binds, kind = scopes[i]
            if kind == "class" and i != len(scopes) - 1:
                continue
            if chain[0] in binds:
                values = binds[chain[0]]
                if len(values) != 1:
                    return None  # a conflict, already counted at push
                target = next(iter(values))
                if target is None:
                    return None
                return ".".join([target, *chain[1:]])
        return None

    push("", _bindings(tree), "module")

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            for d in node.decorator_list:
                self.visit(d)
            a = node.args
            positional = [*a.posonlyargs, *a.args]
            pairs = list(zip(positional[len(positional) - len(a.defaults):], a.defaults))
            pairs += [(arg, d) for arg, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
            params: dict[str, str] = {}
            for arg, default in pairs:
                qual = resolve(default)
                if qual is not None and _spawns_qualname(qual):
                    params[arg.arg] = qual
                else:
                    self.visit(default)
            push(node.name, _bindings(node, params), "function")
            for child in node.body:
                self.visit(child)
            scopes.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            for d in node.decorator_list:
                self.visit(d)
            for b in (*node.bases, *node.keywords):
                self.visit(b)
            push(node.name, _bindings(node), "class")
            for child in node.body:
                self.visit(child)
            scopes.pop()

        def _comprehension(self, node):
            gens = node.generators
            # The outermost iterable is evaluated in the enclosing scope.
            self.visit(gens[0].iter)
            binds: dict[str, set] = {}
            for g in gens:
                # Only the target's own names are bound: ``subprocess.result``
                # or ``values[...]`` binds nothing (#218 r3 objection 2), and a
                # comprehension nested inside a subscript binds only in its own
                # scope (r4 objection 1).
                for name in _target_names(g.target):
                    binds.setdefault(name, set()).add(None)
            push("<comp>", binds, "comp")
            for i, g in enumerate(gens):
                if i:
                    self.visit(g.iter)
                # The target's own expressions (a subscript, an attribute's
                # receiver) run in the comprehension scope.
                self.visit(g.target)
                for cond in g.ifs:
                    self.visit(cond)
            for part in ("elt", "key", "value"):
                if hasattr(node, part):
                    self.visit(getattr(node, part))
            scopes.pop()

        visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension

        def visit_Call(self, node):
            qual = resolve(node.func)
            if qual is not None and _spawns_qualname(qual):
                found[(rel, scope_name())] += 1
                # The callee is the spawner itself; only the arguments remain.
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
            # An assigned attribute (``subprocess.result = ...``) is no
            # reference to a spawner; only its receiver is evaluated.
            if not isinstance(node.ctx, ast.Load):
                self.visit(node.value)
                return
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


@pytest.mark.parametrize("calls", [0, 1, 2])
def test_calls_through_a_spawner_default_are_counted(calls):
    # #218 r2 objection 5: the default alone is no call site; each call
    # through the parameter is one.
    source = ("import asyncio\nasync def f(spawn=asyncio.create_subprocess_exec):\n"
              "    pass\n" + "    await spawn('x')\n" * calls)
    expected = {("x.py", "f"): calls} if calls else {}
    assert call_sites_in(source, "x.py") == expected


def test_a_comprehension_target_does_not_shadow_the_enclosing_import():
    # #218 r2 objection 6: the comprehension's target is its own scope.
    source = ("import subprocess\ndef f():\n"
              "    values = [subprocess for subprocess in range(3)]\n"
              "    subprocess.run(['x'])\n")
    assert call_sites_in(source, "x.py") == {("x.py", "f"): 1}


def test_a_call_inside_a_comprehension_counts_for_the_enclosing_function():
    source = "import subprocess\ndef f():\n    [subprocess.run([x]) for x in 'ab']\n"
    assert call_sites_in(source, "x.py") == {("x.py", "f"): 1}


@pytest.mark.parametrize("source", [
    # #218 r3 objection 2: a subscript target executes its expression, and an
    # attribute target binds nothing.
    ("import subprocess\ndef f():\n    values = {}\n"
     "    return [x for values[subprocess.run(['true']).returncode] in [1] for x in [1]]\n"),
    ("import subprocess\ndef f():\n"
     "    return [subprocess.run(['true']) for subprocess.result in [1]]\n"),
    # r4 objection 1: a comprehension nested in a subscript target binds only
    # in its own scope.
    ("import subprocess\ndef f():\n    values = {}\n"
     "    return [subprocess.run(['true'])\n"
     "            for values[tuple(subprocess for subprocess in [0])] in [1]]\n"),
    # a tuple/starred target still binds its names: without that binding the
    # element ``run`` would be an unexpected ``<reference> f`` key (r5 obj 1).
    ("from subprocess import run\ndef f():\n"
     "    [run for (a, *run) in [(1, 2)]]\n"
     "    run(['true'])\n"),
    # objection 3: a walrus inside a lambda binds in the lambda only.
    ("import subprocess\ndef f():\n"
     "    values = [(lambda: (subprocess := 1))() for _ in range(1)]\n"
     "    subprocess.run(['true'])\n"),
])
def test_comprehension_targets_and_lambdas_do_not_hide_a_call(source):
    assert call_sites_in(source, "x.py") == {("x.py", "f"): 1}


@pytest.mark.parametrize("body", [
    "    run = print\n    from subprocess import run\n    run(['x'])\n",
    "    from subprocess import run\n    run = print\n    run(['x'])\n",
])
def test_a_name_bound_to_a_spawner_and_to_something_else_is_a_conflict(body):
    # #218 r2 objection 7: either order is reported, never resolved by guess.
    assert call_sites_in("def f():\n" + body, "x.py") == {("x.py", "<conflict> f:run"): 1}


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
