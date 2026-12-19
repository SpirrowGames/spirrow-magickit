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
                if isinstance(e, ast.Constant) and e.value == CLASS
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
    return found


def test_src_builds_prismind_adapters_only_through_the_factory():
    found: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        found += violations(path.read_text(encoding="utf-8"), rel)
    assert found == []


# --- an explicit endpoint reaches every migrated site -----------------------

#: The names every site passes the process ``Settings`` under: a module's
#: ``_settings`` (set by ``register_tools``/``configure``/``set_dependencies``
#: from the process settings) or a ``settings`` local/parameter (from
#: ``get_settings()`` or a caller passing it on).
_SETTINGS_NAMES = {"settings", "_settings"}
#: The only keyword a site may add; it does not touch the endpoint.
_SITE_KEYWORDS = {"opt_in_categories"}


def site_ok(call: ast.Call) -> bool:
    """Passes the process settings and a principal, and overrides nothing."""
    return (
        len(call.args) == 2
        and isinstance(call.args[0], ast.Name)
        and call.args[0].id in _SETTINGS_NAMES
        and all(k.arg in _SITE_KEYWORDS for k in call.keywords)
    )


def factory_call_sites() -> list[tuple[str, int, ast.Call]]:
    sites: list[tuple[str, int, ast.Call]] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel == "adapters/prismind_factory.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "prismind_adapter"
            ):
                sites.append((rel, node.lineno, node))
    return sites


def test_explicit_tcp_endpoint_reaches_every_migrated_site(monkeypatch):
    """#204 gate round 1 Obj-1-1 fix_min: an explicit endpoint that differs
    from the legacy default is the one every migrated call site uses.

    The guard above leaves the factory as the only way to build an adapter.
    This test adds the other half: every factory call in ``src/`` passes the
    process settings and nothing that overrides the endpoint, and the factory
    builds from the explicit endpoint. Representative sites are also driven
    for real.
    """
    sites = factory_call_sites()
    assert len(sites) >= 60  # the 63 migrated sites, minus shared helpers
    bad = [f"{rel}:{line}" for rel, line, call in sites if not site_ok(call)]
    assert bad == []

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


def test_site_check_catches_an_endpoint_override():
    """The site check above is not vacuous: a site that builds from other
    settings, or overrides anything but ``opt_in_categories``, is reported."""
    src = (
        "prismind_adapter(other, None)\n"
        "prismind_adapter(settings, None, endpoint=x)\n"
        "prismind_adapter(settings, None, opt_in_categories=c)\n"
    )
    calls = [
        n
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "prismind_adapter"
    ]
    assert [c.lineno for c in calls if not site_ok(c)] == [1, 2]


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
