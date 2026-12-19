"""AST guard: every Prismind adapter in src/ comes from the factory (Q-1).

T-magickit-asserts-prismind-principal r1 §3-2, r2 Obj-1-11. Outside
``adapters/prismind.py`` and ``adapters/prismind_factory.py``:

- ``PrismindAdapter`` is imported only under ``if TYPE_CHECKING:`` and named
  only bare in type-expression annotations (no call or ``p.PrismindAdapter``;
  a string only as the whole annotation); any call, alias or ``getattr`` string
  fails (so the class cannot be constructed; F1's ``api/routes.py:460``).
  ``adapters/__init__.py`` may keep exactly the deprecated re-export.
- ``prismind_url`` is read only in ``config.py`` and
  ``adapters/prismind_transport.py``.
- ``prismind_adapter`` is only imported plainly and called by name, so every
  call is checked by ``site_ok``; only the process ``Settings`` can reach one
  (``_settings_violations``); a ``prismind*`` field is named only in
  ``config.py`` (bar a log field), and a ``model_copy`` update is a literal.

A syntactic check: it does not resolve names, so code built from strings,
for example, is out of its reach.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "magickit"
CLASS = "PrismindAdapter"
CLASS_ALLOWED = {"adapters/prismind.py", "adapters/prismind_factory.py"}
URL_ALLOWED = {"config.py", "adapters/prismind_transport.py"}
PACKAGE_INIT = "adapters/__init__.py"
FACTORY = "prismind_adapter"
FACTORY_MODULES = {"magickit.adapters.prismind_factory", "magickit.adapters"}
#: The names a site passes the process ``Settings`` under (see ``site_ok``).
_SETTINGS_NAMES = {"settings", "_settings"}
PRISMIND_FIELDS = {"prismind_url", "prismind_timeout", "prismind_endpoint", "prismind_peer_uid",
                   "prismind_principal_users"}  # pinned to ``Settings`` below
_LOG_CALLS = {"debug", "info", "warning", "error", "exception"}


#: An annotation is exempt only if built from these (no call, walrus, ...).
_TYPE_EXPR = (ast.Name, ast.Attribute, ast.Subscript, ast.Constant, ast.BinOp, ast.BitOr,
              ast.Tuple, ast.List, ast.expr_context)


def _annotation_nodes(tree: ast.AST) -> set[int]:
    """Nodes of type-expression annotations; a string only as the whole one."""
    ids: set[int] = set()

    def mark(node: ast.AST | None) -> None:
        if node is not None and all(isinstance(n, _TYPE_EXPR) for n in ast.walk(node)):
            ids.update(id(n) for n in ast.walk(node) if (n is node or not isinstance(n, ast.Constant))
                       and getattr(n, "attr", 0) != CLASS)  # ``p.PrismindAdapter`` is runtime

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
        # Not ``flags.TYPE_CHECKING``: that may be true at runtime.
        if isinstance(node, ast.If) and ast.unparse(node.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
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
    return any(CLASS in (getattr(n, "id", 0), getattr(n, "attr", 0), getattr(n, "value", 0)) for n in ast.walk(node))


def violations(source: str, rel: str) -> list[str]:
    tree = ast.parse(source)
    found: list[str] = []
    tc = _type_checking_nodes(tree)
    typed = _annotation_nodes(tree) | tc
    if rel not in CLASS_ALLOWED:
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
            elif CLASS in (getattr(node, "id", 0), getattr(node, "attr", 0), getattr(node, "value", 0)):
                if id(node) not in typed:  # name, attribute or string
                    found.append(f"{rel}:{line}: reference to {CLASS}")
    if rel not in URL_ALLOWED:
        for node in ast.walk(tree):
            if "prismind_url" in (getattr(node, "attr", 0), getattr(node, "value", 0), getattr(node, "arg", 0)):
                found.append(f"{rel}:{getattr(node, 'lineno', 0)}: prismind_url used")
    if rel != "adapters/prismind_factory.py":
        found += _factory_violations(tree, rel)
    if rel != "config.py":
        found += _settings_violations(tree, rel, typed)
    return found


def _factory_violations(tree: ast.AST, rel: str) -> list[str]:
    """No alias, qualified call, shadowing def or string lookup."""
    found: list[str] = []
    funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    export = _package_export_nodes(tree) if rel == PACKAGE_INIT else set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            bad = any(
                FACTORY in (a.name, a.asname) and (a.asname or node.module not in FACTORY_MODULES)
                for a in node.names
            )
        elif isinstance(node, ast.Name):
            bad = node.id == FACTORY and id(node) not in funcs
        elif isinstance(node, ast.Constant):
            bad = node.value == FACTORY and id(node) not in export
        else:  # attribute, def/class name, parameter, keyword
            bad = not isinstance(node, ast.alias) and FACTORY in (
                getattr(node, "attr", 0), getattr(node, "name", 0), getattr(node, "arg", 0)
            )
        if bad:
            found.append(f"{rel}:{getattr(node, 'lineno', 0)}: {FACTORY} not a plain call")
    return found


def _settings_violations(tree: ast.AST, rel: str, typing_only: set[int]) -> list[str]:
    """No ``Settings`` built (bar one read at once for a non-Prismind field),
    aliased, passed or copied, no ``prismind*`` field set; with sites,
    ``settings``/``_settings`` only a parameter (default ``None``) or bound
    to ``get_settings()``, ``None`` or ``settings``."""
    found: list[str] = []
    parent = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    sites = any(
        isinstance(n, ast.Call) and getattr(n.func, "id", None) == FACTORY for n in ast.walk(tree)
    )
    ok_targets = {  # single-target bindings to an allowed value
        id(getattr(n, "target", None) or n.targets[0]) for n in ast.walk(tree)
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and len(getattr(n, "targets", "1")) == 1
        and (n.value and ast.unparse(n.value) or "None") in ("None", "settings", "get_settings()")
    }
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
            up = parent.get(id(node))
            if name == "Settings" and not (
                isinstance(up, ast.Attribute) and not up.attr.startswith("prismind")
            ):
                found.append(f"{rel}:{line}: Settings built")
            elif name in ("model_copy", "model_construct") and any(
                k.arg is None or k.arg == "update" and not isinstance(k.value, ast.Dict) for k in node.keywords
            ):
                found.append(f"{rel}:{line}: {name}() with an opaque update")
            for k in node.keywords:  # bar a log field, as in ``mcp_server.py``
                if k.arg in PRISMIND_FIELDS and name not in _LOG_CALLS:
                    found.append(f"{rel}:{line}: {k.arg}= passed")
        elif isinstance(node, ast.Constant) and node.value in PRISMIND_FIELDS:
            found.append(f"{rel}:{line}: {node.value!r} named")  # an update key, setattr, ...
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            if node.attr.startswith("prismind"):
                found.append(f"{rel}:{line}: {node.attr} set")
        if (isinstance(node, ast.alias) and node.name == "Settings" and node.asname) or (
            "Settings" in (getattr(node, "id", 0), getattr(node, "attr", 0), getattr(node, "value", 0))
            and id(node) not in funcs and id(node) not in typing_only
        ):
            found.append(f"{rel}:{line}: Settings aliased or passed around")
        if not sites:
            continue
        if isinstance(node, ast.arguments):
            pos = [*node.posonlyargs, *node.args][::-1]
            for arg, d in [*zip(pos, node.defaults[::-1]), *zip(node.kwonlyargs, node.kw_defaults)]:
                if arg.arg in _SETTINGS_NAMES and d and ast.unparse(d) != "None":
                    found.append(f"{rel}:{parent[id(node)].lineno}: {arg.arg} default")
        elif isinstance(node, ast.Name) and node.id in _SETTINGS_NAMES:
            if isinstance(node.ctx, ast.Store) and id(node) not in ok_targets:
                found.append(f"{rel}:{line}: {node.id} rebound")
        elif isinstance(node, ast.alias) and (node.asname or node.name) in _SETTINGS_NAMES:
            found.append(f"{rel}:{line}: settings imported")
    return found


def _src_files() -> dict[str, str]:
    return {p.relative_to(SRC).as_posix(): p.read_text(encoding="utf-8") for p in sorted(SRC.rglob("*.py"))}


def test_src_builds_prismind_adapters_only_through_the_factory():
    from magickit.config import Settings

    assert PRISMIND_FIELDS == {f for f in Settings.model_fields if f.startswith("prismind")}
    assert [v for rel, text in _src_files().items() for v in violations(text, rel)] == []


# --- an explicit endpoint reaches every migrated site -----------------------

#: ``(module, def)`` building with ``auth=None`` on purpose (factory docstring).
PRINCIPAL_FREE = {
    ("api/routes.py", "health_check"), ("main.py", "lifespan"),
    ("mcp/tools/chatroom.py", "_prismind_adapter"), ("mcp/tools/health.py", "_check_prismind"),
    ("web/ledger.py", "read_registered"), ("web/ops.py", "ops_health_fragment"),
}


def site_ok(call: ast.Call, rel: str, func: str) -> bool:
    if len(call.args) != 2 or getattr(call.args[0], "id", None) not in _SETTINGS_NAMES:
        return False
    auth = ast.unparse(call.args[1])
    return (
        auth == f"request_call_auth({call.args[0].id})"
        or (auth == "None" and (rel, func) in PRINCIPAL_FREE)
    ) and all(k.arg == "opt_in_categories" for k in call.keywords)


def factory_call_sites(files: dict[str, str] | None = None) -> list[tuple[str, ast.Call, str]]:
    """Every ``prismind_adapter(...)`` call, with its innermost enclosing def."""
    out: list[tuple[str, ast.Call, str]] = []

    def visit(node: ast.AST, rel: str, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == FACTORY:
            out.append((rel, node, func))
        for child in ast.iter_child_nodes(node):
            visit(child, rel, func)

    for rel, text in (_src_files() if files is None else files).items():
        if rel != "adapters/prismind_factory.py":
            visit(ast.parse(text), rel, "<module>")
    return out


def test_explicit_tcp_endpoint_reaches_every_migrated_site(monkeypatch):
    """#204 gate r1 Obj-1-1: every site uses an explicit, non-default endpoint."""
    sites = factory_call_sites()
    assert sites
    bad = [f"{rel}:{call.lineno}" for rel, call, func in sites if not site_ok(call, rel, func)]
    assert bad == []
    assert {(rel, func) for rel, call, func in sites} >= PRINCIPAL_FREE

    from magickit.adapters.prismind_factory import check_startup_settings, prismind_adapter
    from magickit.config import Settings

    url = "http://prismind-explicit:9123"
    explicit = Settings(prismind_endpoint=f"tcp:{url}")
    assert Settings().prismind_endpoint_resolved().target != url
    check_startup_settings(explicit)  # accepted at startup
    from magickit.mcp.tools import chatroom, knowledge

    monkeypatch.setattr(chatroom, "_settings", explicit)
    for adapter in (prismind_adapter(explicit, None), chatroom._prismind_adapter(), knowledge._adapter(explicit)):
        assert adapter.sse_url == f"{url}/sse"


def test_site_check_catches_overrides_and_dropped_principals():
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
    found = factory_call_sites({"main.py": src})
    assert [c.lineno for r, c, f in found if not site_ok(c, r, f)] == [2, 3, 4, 5]


async def test_authenticated_tool_binds_the_mapped_principal(monkeypatch):
    """#203 gate r2 Obj-2-2."""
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

IMP = "from magickit.adapters.prismind import PrismindAdapter\n"
TC = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    " + IMP
SITE = "def f():\n    prismind_adapter(settings, request_call_auth(settings))\n"


def _bad(src: str, rel: str = "mcp/tools/x.py") -> list[str]:
    return violations(src, rel)


@pytest.mark.parametrize(
    "src",
    [
        IMP + "PrismindAdapter('u')\n",
        "import magickit.adapters.prismind as p\ngetattr(p, 'PrismindAdapter')('u')\n",
        TC + "x: PrismindAdapter('u') = 1\n",  # a call inside an annotation
        "if flags.TYPE_CHECKING:\n    " + IMP + "    PrismindAdapter('u')\n",
        "from magickit.adapters import PrismindAdapter\n",  # the package export, elsewhere
        "def f(s):\n    return s.prismind_url\n",
        "def f(s):\n    return getattr(s, 'prismind_url')\n",
        "log(prismind_url=1)\n",
        # #203 gate r2 Obj-2-1: every factory call is found by name...
        "from magickit.adapters import prismind_adapter as build\n",
        "f.prismind_adapter(settings, None)\n",
        "build = prismind_adapter\n",
        "def prismind_adapter(*a): ...\n",
        "getattr(f, 'prismind_adapter')(settings, None)\n",
        "from elsewhere import prismind_adapter\n",
        # ...and a site cannot hold other settings.
        "settings = Settings()\n" + SITE,
        "def g(settings=Settings()): ...\n" + SITE,
        "s = get_settings().model_copy(**kw)\n" + SITE,
        "def g(settings):\n    settings.prismind_endpoint = 'tcp:x'\n" + SITE,
        "def g():\n    settings = load()\n" + SITE,
        "from x import other as settings\n" + SITE,
        "x = Settings().prismind_endpoint\n",
        # #203 gate r3 Obj-3-1, Obj-3-2.
        "from magickit.config import Settings as AppSettings\n"
        "def tool(settings=AppSettings()):\n    return prismind_adapter(settings, request_call_auth(settings))\n",
        "def g(settings=other): ...\n" + SITE,
        "S = Settings\n",
        "import magickit.adapters.prismind as p\nx: capture(getattr(p, 'PrismindAdapter'))\n",
        TC + "x: capture(PrismindAdapter)\n",
        # #203 gate r4 Obj-4-1, Obj-4-2.
        "from magickit.config import get_settings\n" + SITE.replace("f()", "f(settings)")
        + "def run():\n    cfg = get_settings()\n    return f(cfg.model_copy(update={'prismind_endpoint': ''}))\n",
        "def run(cfg, u):\n    return cfg.model_copy(update=u)\n",
        "type(cfg)(prismind_endpoint='')\n",
        "setattr(cfg, 'prismind_url', '')\n",
        "import magickit.adapters.prismind as p\nx: p.PrismindAdapter\n"
        "adapter = __annotations__['x']('http://legacy:8112')\n",
    ],
)
def test_guard_catches(src):
    assert _bad(src)


@pytest.mark.parametrize(
    "src, rel",
    [
        (TC + "def f(a: PrismindAdapter) -> 'PrismindAdapter': ...\nx: PrismindAdapter\n", "x.py"),
        ("def f(s):\n    return s.prismind_url\n", "config.py"),
        (IMP + "__all__ = ['PrismindAdapter', 'prismind_adapter']\n", PACKAGE_INIT),
        (
            "_settings = None\ndef register_tools(mcp, settings):\n    global _settings\n"
            "    _settings = settings\ndef h():\n    settings = get_settings()\n"
            "authors = Settings().role_embodiment_required_authors\n" + SITE,
            "x.py",
        ),
        ("def g(settings=None):\n    settings = settings or get_settings()\n", "x.py"),  # no site
        ("r = response.model_copy(update={})\n" + SITE, "x.py"),
    ],
)
def test_guard_allows(src, rel):
    assert violations(src, rel) == []


def test_guard_counts_each_reference_and_keeps_package_init_to_the_export():
    src = TC + "import magickit.adapters.prismind as p\ncfg = [(1, p.PrismindAdapter)]\nA = p.PrismindAdapter\n"
    assert len(_bad(src)) == 2
    assert _bad(IMP + "PrismindAdapter('u')\n", rel=PACKAGE_INIT)
    assert _bad("from magickit.adapters.prismind import PrismindAdapter as P\n", rel=PACKAGE_INIT)
