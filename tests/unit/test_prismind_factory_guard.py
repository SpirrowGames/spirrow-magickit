"""AST guard: every Prismind adapter in src/ comes from the factory (Q-1).

T-magickit-asserts-prismind-principal r1 §3-2, r2 Obj-1-11. Outside
``adapters/prismind.py`` (the definition) and ``adapters/prismind_factory.py``:

- ``PrismindAdapter`` may be imported only under ``if TYPE_CHECKING:``, and
  named only inside annotations. Any other reference -- a call, an alias, a
  tuple entry, ``getattr(module, "PrismindAdapter")`` -- fails. Without a
  runtime binding of the name the class cannot be constructed, so this
  covers the generic-tuple construction F1 found at ``api/routes.py:460``.
- ``prismind_url`` may be read only in ``config.py`` (and resolved only in
  ``adapters/prismind_transport.py``, where it is a plain parameter).
- A call whose callee mentions ``PrismindAdapter`` is a violation wherever it
  stands, annotations and ``TYPE_CHECKING`` blocks included.
- ``adapters/__init__.py`` keeps the public, deprecated package export: it may
  hold exactly ``from magickit.adapters.prismind import PrismindAdapter`` and
  the name in ``__all__``. Importing it from the package elsewhere in ``src/``
  is still a violation.
- ``prismind_adapter`` is imported without an alias (from the factory module
  or ``magickit.adapters``) and only ever called by that plain name, so
  ``factory_call_sites`` finds every call; each passes ``settings`` /
  ``_settings`` and ``request_call_auth`` of them, or ``None`` at a listed
  principal-free site (``site_ok``, #203 gate round 2 Obj-2-1/2-2).
- Only the process ``Settings`` reaches a site: no ``Settings(...)`` (but one
  read at once for a non-Prismind field), no ``model_copy`` /
  ``model_construct``, no ``prismind*`` field set, outside ``config.py``; and
  a module that calls the factory binds ``settings`` / ``_settings`` only as
  a parameter, from ``get_settings()``, to ``None``, or from its setter.

What this guard is: a syntactic check that catches ordinary imports, aliases,
references and calls. It does not resolve names, so it is not a proof that no
runtime construction is possible (code built from strings, for example, is out
of its reach).
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "magickit"
CLASS = "PrismindAdapter"
CLASS_ALLOWED = {"adapters/prismind.py", "adapters/prismind_factory.py"}
URL_ALLOWED = {"config.py", "adapters/prismind_transport.py"}
PACKAGE_INIT = "adapters/__init__.py"
FACTORY = "prismind_adapter"
FACTORY_MODULES = {"magickit.adapters.prismind_factory", "magickit.adapters"}
#: The names a site passes the process ``Settings`` under (see ``site_ok``).
_SETTINGS_NAMES = {"settings", "_settings"}


def _annotation_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()

    def mark(node: ast.AST | None) -> None:
        if node is not None:
            ids.update(id(n) for n in ast.walk(node))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            mark(node.returns)
            a = node.args
            for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                if arg is not None:
                    mark(arg.annotation)
        elif isinstance(node, ast.AnnAssign):
            mark(node.annotation)
    return ids


def _type_checking_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            t = node.test
            # Only ``TYPE_CHECKING`` and ``typing.TYPE_CHECKING``; any other
            # attribute of that name may be true at runtime.
            static = (isinstance(t, ast.Name) and t.id == "TYPE_CHECKING") or (
                isinstance(t, ast.Attribute)
                and t.attr == "TYPE_CHECKING"
                and isinstance(t.value, ast.Name)
                and t.value.id == "typing"
            )
            if static:
                for stmt in node.body:
                    ids.update(id(n) for n in ast.walk(stmt))
    return ids


def _package_export_nodes(tree: ast.AST) -> set[int]:
    """The two nodes ``adapters/__init__.py`` may hold for the re-export."""
    ids: set[int] = set()
    for node in getattr(tree, "body", []):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "magickit.adapters.prismind"
            and [(a.name, a.asname) for a in node.names] == [(CLASS, None)]
        ):
            ids.add(id(node))
        elif (
            isinstance(node, ast.Assign)
            and [getattr(t, "id", None) for t in node.targets] == ["__all__"]
            and isinstance(node.value, (ast.List, ast.Tuple))
        ):
            ids.update(
                id(e)
                for e in node.value.elts
                if isinstance(e, ast.Constant) and e.value in (CLASS, FACTORY)
            )
    return ids


def _mentions_class(node: ast.AST) -> bool:
    return any(
        (isinstance(n, ast.Name) and n.id == CLASS)
        or (isinstance(n, ast.Attribute) and n.attr == CLASS)
        or (isinstance(n, ast.Constant) and n.value == CLASS)
        for n in ast.walk(node)
    )


def violations(source: str, rel: str) -> list[str]:
    tree = ast.parse(source)
    found: list[str] = []
    if rel not in CLASS_ALLOWED:
        ann = _annotation_nodes(tree)
        tc = _type_checking_nodes(tree)
        export = _package_export_nodes(tree) if rel == PACKAGE_INIT else set()
        for node in ast.walk(tree):
            line = getattr(node, "lineno", 0)
            if id(node) in export:
                continue
            if isinstance(node, ast.Call) and _mentions_class(node.func):
                found.append(f"{rel}:{line}: call naming {CLASS}")
            if isinstance(node, ast.ImportFrom) and any(
                a.name == CLASS for a in node.names
            ):
                if id(node) not in tc:
                    found.append(f"{rel}:{line}: runtime import of {CLASS}")
            elif isinstance(node, ast.Name) and node.id == CLASS:
                if id(node) not in ann and id(node) not in tc:
                    found.append(f"{rel}:{line}: reference to {CLASS}")
            elif isinstance(node, ast.Attribute) and node.attr == CLASS:
                if id(node) not in ann and id(node) not in tc:
                    found.append(f"{rel}:{line}: reference to .{CLASS}")
            elif isinstance(node, ast.Constant) and node.value == CLASS:
                if id(node) not in ann:  # a quoted forward annotation is fine
                    found.append(f"{rel}:{line}: string reference to {CLASS}")
    if rel not in URL_ALLOWED:
        for node in ast.walk(tree):
            line = getattr(node, "lineno", 0)
            if isinstance(node, ast.Attribute) and node.attr == "prismind_url":
                found.append(f"{rel}:{line}: read of prismind_url")
            elif isinstance(node, ast.Constant) and node.value == "prismind_url":
                found.append(f"{rel}:{line}: string reference to prismind_url")
            elif isinstance(node, ast.keyword) and node.arg == "prismind_url":
                found.append(f"{rel}:{line}: prismind_url= keyword")
    if rel != "adapters/prismind_factory.py":
        found += _factory_violations(tree, rel)
    if rel != "config.py":
        found += _settings_violations(tree, rel)
    return found


def _factory_violations(tree: ast.AST, rel: str) -> list[str]:
    """``prismind_adapter`` is imported plainly and only ever called by name,
    so ``factory_call_sites`` finds every call: no alias, no qualified call,
    no shadowing definition, no string lookup."""
    found: list[str] = []
    funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    export = _package_export_nodes(tree) if rel == PACKAGE_INIT else set()
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        bad = (
            (isinstance(node, ast.Name) and node.id == FACTORY and id(node) not in funcs)
            or (isinstance(node, ast.Attribute) and node.attr == FACTORY)
            or (isinstance(node, ast.Constant) and node.value == FACTORY and id(node) not in export)
            or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == FACTORY)
            or (isinstance(node, ast.arg) and node.arg == FACTORY)
            or (
                isinstance(node, ast.ImportFrom)
                and any(a.name == FACTORY or a.asname == FACTORY for a in node.names)
                and (node.module not in FACTORY_MODULES or any(a.asname for a in node.names if a.name == FACTORY))
            )
        )
        if bad:
            found.append(f"{rel}:{line}: {FACTORY} used other than as a plain call")
    return found


def _settings_violations(tree: ast.AST, rel: str) -> list[str]:
    """No ``Settings`` but the process one reaches a site: ``src/`` builds or
    copies none (a ``Settings()`` read at once for a non-Prismind field is
    the one exception) and sets no ``prismind*`` field; and a module that
    calls the factory binds ``settings`` / ``_settings`` only as a parameter,
    from ``get_settings()``, to ``None``, or (``_settings = settings``) from
    the parameter of its setter."""
    found: list[str] = []
    parent = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    ok_targets: set[int] = set()
    sites = any(
        isinstance(n, ast.Call) and getattr(n.func, "id", None) == FACTORY for n in ast.walk(tree)
    )
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            v = node.value
            if len(targets) == 1 and (
                v is None
                or (isinstance(v, ast.Constant) and v.value is None)
                or (isinstance(v, ast.Name) and v.id == "settings")
                or (isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "get_settings" and not v.args)
            ):
                ok_targets.add(id(targets[0]))
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
            up = parent.get(id(node))
            if name == "Settings" and not (
                isinstance(up, ast.Attribute) and not up.attr.startswith("prismind")
            ):
                found.append(f"{rel}:{line}: Settings built outside config.py")
            elif name in ("model_copy", "model_construct"):
                found.append(f"{rel}:{line}: {name}() outside config.py")
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            if node.attr.startswith("prismind"):
                found.append(f"{rel}:{line}: {node.attr} set outside config.py")
        elif not sites:
            continue
        elif isinstance(node, ast.Name) and node.id in _SETTINGS_NAMES:
            if isinstance(node.ctx, ast.Store) and id(node) not in ok_targets:
                found.append(f"{rel}:{line}: {node.id} bound to something else")
        elif isinstance(node, ast.alias) and (node.asname or node.name) in _SETTINGS_NAMES:
            found.append(f"{rel}:{line}: {node.asname or node.name} imported")
        elif isinstance(node, ast.ExceptHandler) and node.name in _SETTINGS_NAMES:
            found.append(f"{rel}:{line}: {node.name} bound by except")
    return found


def test_src_builds_prismind_adapters_only_through_the_factory():
    found: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        found += violations(path.read_text(encoding="utf-8"), rel)
    assert found == []


# --- an explicit endpoint reaches every migrated site -----------------------

#: The only keyword a site may add; it does not touch the endpoint.
_SITE_KEYWORDS = {"opt_in_categories"}
#: The sites that build with ``auth=None`` on purpose (factory docstring):
#: identity gate, health probes, web dashboard. ``(module, enclosing def)``.
PRINCIPAL_FREE = {
    ("api/routes.py", "health_check"),
    ("main.py", "lifespan"),
    ("mcp/tools/chatroom.py", "_prismind_adapter"),
    ("mcp/tools/health.py", "_check_prismind"),
    ("web/ledger.py", "read_registered"),
    ("web/ops.py", "ops_health_fragment"),
}


def site_ok(call: ast.Call, rel: str, func: str) -> bool:
    """Passes the process settings, and the request's auth built from them
    (or ``None`` at a principal-free site), and overrides nothing."""
    if len(call.args) != 2 or not isinstance(call.args[0], ast.Name):
        return False
    name, auth = call.args[0].id, call.args[1]
    request_auth = (
        isinstance(auth, ast.Call)
        and getattr(auth.func, "id", None) == "request_call_auth"
        and [getattr(x, "id", None) for x in auth.args] == [name]
        and not auth.keywords
    )
    none_ok = isinstance(auth, ast.Constant) and auth.value is None and (rel, func) in PRINCIPAL_FREE
    return (
        name in _SETTINGS_NAMES
        and (request_auth or none_ok)
        and all(k.arg in _SITE_KEYWORDS for k in call.keywords)
    )


def calls_in(tree: ast.AST) -> list[tuple[ast.Call, str]]:
    """Every ``prismind_adapter(...)`` call, with its innermost enclosing def."""
    out: list[tuple[ast.Call, str]] = []

    def visit(node: ast.AST, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == FACTORY:
            out.append((node, func))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, "<module>")
    return out


def factory_call_sites() -> list[tuple[str, ast.Call, str]]:
    # Complete because the guard above admits no other way to reach the factory.
    return [
        (rel, call, func)
        for path in sorted(SRC.rglob("*.py"))
        if (rel := path.relative_to(SRC).as_posix()) != "adapters/prismind_factory.py"
        for call, func in calls_in(ast.parse(path.read_text(encoding="utf-8")))
    ]


def test_explicit_tcp_endpoint_reaches_every_migrated_site(monkeypatch):
    """#204 gate round 1 Obj-1-1 fix_min: an explicit endpoint that differs
    from the legacy default is the one every migrated call site uses.

    The guard above leaves the plain factory call as the only way to build an
    adapter, and the process ``Settings`` as the only one a site can hold.
    This test adds the other half: every factory call in ``src/`` passes those
    settings and nothing that overrides the endpoint, and the factory builds
    from the explicit endpoint. Representative sites are also driven for real.
    """
    sites = factory_call_sites()
    assert sites
    bad = [f"{rel}:{call.lineno}" for rel, call, func in sites if not site_ok(call, rel, func)]
    assert bad == []
    # Every principal-free entry is still a real site (no stale exemptions).
    assert {(rel, func) for rel, call, func in sites} >= PRINCIPAL_FREE

    from magickit.adapters.prismind_factory import check_startup_settings, prismind_adapter
    from magickit.config import Settings

    default = Settings()
    explicit = Settings(prismind_endpoint="tcp:http://prismind-explicit:9123")
    assert explicit.prismind_endpoint_resolved().target != default.prismind_endpoint_resolved().target
    check_startup_settings(explicit)  # accepted at startup
    assert prismind_adapter(explicit, None).sse_url == "http://prismind-explicit:9123/sse"

    from magickit.mcp.tools import chatroom, knowledge

    monkeypatch.setattr(chatroom, "_settings", explicit)
    assert chatroom._prismind_adapter().sse_url == "http://prismind-explicit:9123/sse"
    assert knowledge._adapter(explicit).sse_url == "http://prismind-explicit:9123/sse"


def test_site_check_catches_an_endpoint_override_or_a_dropped_principal():
    """The site check is not vacuous."""
    src = (
        "def tool():\n"
        "    prismind_adapter(other, request_call_auth(other))\n"
        "    prismind_adapter(settings, request_call_auth(settings), endpoint=x)\n"
        "    prismind_adapter(settings, None)\n"
        "    prismind_adapter(settings, request_call_auth(_settings))\n"
        "    prismind_adapter(settings, request_call_auth(settings), opt_in_categories=c)\n"
        "def lifespan():\n"
        "    prismind_adapter(settings, None)\n"
    )
    found = calls_in(ast.parse(src))
    assert [c.lineno for c, f in found if not site_ok(c, "main.py", f)] == [2, 3, 4, 5]


def test_guard_catches_a_rebound_or_fresh_settings():
    """#203 gate round 2 Obj-2-1: a site cannot hold other settings."""
    site = "def f():\n    prismind_adapter(settings, request_call_auth(settings))\n"
    for bad in (
        "settings = Settings()\n",
        "def g(settings=Settings()): ...\n",
        "s = get_settings().model_copy(update={})\n",
        "def g(settings):\n    settings.prismind_endpoint = 'tcp:x'\n",
        "def g():\n    settings = load()\n",
        "def g():\n    for settings in xs: ...\n",
        "from x import other as settings\n",
    ):
        assert _bad(bad + site), bad
    # Allowed: the process settings, a parameter, the setter, a field read.
    ok = (
        "_settings = None\n"
        "def register_tools(mcp, settings):\n    global _settings\n    _settings = settings\n"
        "def h():\n    settings = get_settings()\n"
        "authors = Settings().role_embodiment_required_authors\n"
    )
    assert _bad(ok + site) == []
    assert _bad("x = Settings().prismind_endpoint\n")
    # A module without sites may bind ``settings`` freely; it still cannot
    # build one.
    assert _bad("def g(settings=None):\n    settings = settings or get_settings()\n") == []


def test_guard_catches_aliased_or_qualified_factory_calls():
    """#203 gate round 2 Obj-2-1: every factory call is found by name."""
    for bad in (
        "from magickit.adapters.prismind_factory import prismind_adapter as build\n",
        "import magickit.adapters.prismind_factory as f\nf.prismind_adapter(settings, None)\n",
        "from magickit.adapters.prismind_factory import prismind_adapter\nbuild = prismind_adapter\n",
        "def prismind_adapter(*a): ...\n",
        "getattr(f, 'prismind_adapter')(settings, None)\n",
        "from elsewhere import prismind_adapter\n",
    ):
        assert _bad(bad), bad
    assert _bad("from magickit.adapters import prismind_adapter\nprismind_adapter(settings, None)\n") == []
    assert _bad("__all__ = ['prismind_adapter']\n", rel=PACKAGE_INIT) == []


async def test_authenticated_tool_binds_the_mapped_principal(monkeypatch):
    """#203 gate round 2 Obj-2-2: a migrated tool builds its adapter with the
    mapped principal of the current request."""
    from magickit.adapters.prismind import PrismindAdapter
    from magickit.adapters.prismind_factory import call_auth_for_principal
    from magickit.config import Settings
    from magickit.mcp.tools import task

    users = {"google:alice@example.com": "alice"}
    seen = []

    async def call(self, *args, **kwargs):
        seen.append(self.auth)
        raise RuntimeError("stop here")

    monkeypatch.setattr(PrismindAdapter, "call", call)
    monkeypatch.setattr(
        "magickit.mcp.tools.chatroom_relay.current_principal", lambda: "google:alice@example.com"
    )
    out = await task.get_task_impl(Settings(prismind_principal_users=users), "T01")
    assert out["success"] is False
    assert seen == [call_auth_for_principal("google:alice@example.com", users)]
    assert seen[0].user == "alice"


# --- the guard catches what it exists to catch -----------------------------


def _bad(src: str, rel: str = "mcp/tools/x.py") -> list[str]:
    return violations(src, rel)


def test_guard_catches_direct_construction():
    assert _bad("from magickit.adapters.prismind import PrismindAdapter\nPrismindAdapter('u')\n")


def test_guard_catches_generic_tuple_and_alias():
    src = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from magickit.adapters.prismind import PrismindAdapter\n"
        "import magickit.adapters.prismind as p\n"
        "cfg = [('prismind', 1, p.PrismindAdapter)]\n"
        "Alias = p.PrismindAdapter\n"
    )
    assert len(_bad(src)) == 2


def test_guard_catches_getattr_string():
    assert _bad("import magickit.adapters.prismind as p\ngetattr(p, 'PrismindAdapter')('u')\n")


def test_guard_allows_type_checking_import_and_annotations():
    src = (
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from magickit.adapters.prismind import PrismindAdapter\n"
        "def f(a: PrismindAdapter | None = None) -> PrismindAdapter: ...\n"
        "x: PrismindAdapter\n"
        "def g() -> 'PrismindAdapter': ...\n"
    )
    assert _bad(src) == []


def test_guard_catches_prismind_url_reads():
    assert _bad("def f(s):\n    return s.prismind_url\n")
    assert _bad("def f(s):\n    return getattr(s, 'prismind_url')\n")
    assert _bad("log(prismind_url=1)\n")
    assert _bad("def f(s):\n    return s.prismind_url\n", rel="config.py") == []


def test_guard_catches_construction_inside_annotation_or_fake_type_checking():
    assert _bad(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from magickit.adapters.prismind import PrismindAdapter\n"
        "x: PrismindAdapter('u') = 1\n"
    )
    assert _bad(
        "if flags.TYPE_CHECKING:\n"
        "    from magickit.adapters.prismind import PrismindAdapter\n"
        "    PrismindAdapter('u')\n"
    )


def test_guard_package_init_keeps_only_the_deprecated_export():
    ok = (
        "from magickit.adapters.prismind import PrismindAdapter\n"
        "__all__ = ['PrismindAdapter']\n"
    )
    assert _bad(ok, rel=PACKAGE_INIT) == []
    assert _bad(ok + "PrismindAdapter('u')\n", rel=PACKAGE_INIT)
    assert _bad(
        "from magickit.adapters.prismind import PrismindAdapter as P\n", rel=PACKAGE_INIT
    )
    # Elsewhere, importing it from the package is still a violation.
    assert _bad("from magickit.adapters import PrismindAdapter\n")
