"""``get_stored_decision_material`` and the SELECT-only read paths.

thread: spirrow-magickit ``T-decision-material-readonly-tool`` (filed msg-2495,
design rev.6 msg-11720 in spirrow-mindwire
``T-proposer-reads-magickit-decision-material``).

What these pin:

- the five-key contract and the three fixed errors, for cases (a), (c)-(h);
- no logical writes, three ways, around every tool call and every error case:
  ``sqlite_master`` + per-table row counts, a digest of every table's full
  content, and a ``set_authorizer`` hook on every connection the store opens;
- the same three checks around the label page's store reads;
- ``ensure_schema()`` is the only DDL, it brings an empty or old DB current,
  and a second run changes nothing;
- schema / read errors never become ``stored=false``, and a missing DB file
  is never created.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from magickit.core.decision_material_read import (
    ERR_READ_FAILED,
    ERR_SCHEMA_UNSUPPORTED,
    ERR_VALUE_OUT_OF_SHAPE,
    RESULT_KEYS,
    read_stored_decision_material,
)
from magickit.core.decision_materials import (
    LEGACY_RULE_TAGS,
    RULES_CATALOG,
    RULES_LEGACY,
    DecisionMaterialStore,
    derive_rule_choices,
)
from magickit.core.escalation_labels import EscalationLabelStore

H1 = "1" * 64
H2 = "2" * 64
H3 = "3" * 64  # stored on a material, never sent with a catalog
RULES1 = [{"id": f"rule_{n}", "text": f"第{n}条の本文。"} for n in range(1, 7)]
RULES2 = [{"id": "rule_2", "text": "二"}, {"id": "rule_7", "text": "七"}]
LEGACY_IDS = [v for v, _ in LEGACY_RULE_TAGS]

#: Every authorizer action that changes rows or schema. ``SQLITE_PRAGMA`` is
#: checked separately: only an assigning PRAGMA (arg2 not None) counts.
WRITE_ACTIONS: frozenset[int] = frozenset(
    {
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_TRANSACTION,
        *(getattr(sqlite3, n) for n in dir(sqlite3) if n.startswith("SQLITE_CREATE_")),
        *(getattr(sqlite3, n) for n in dir(sqlite3) if n.startswith("SQLITE_DROP_")),
    }
)

#: Stores that share the Magickit DB and create their own tables. The fixture
#: builds every one of them so a write into an unexpected table is caught too.
_OTHER_STORES = (
    ("magickit.core.board_lanes", "BoardLaneStore"),
    ("magickit.core.decision_next_hints", None),
    ("magickit.core.decision_summaries", None),
    ("magickit.core.discretion_precedents", None),
    ("magickit.core.knowledge_deletions", None),
    ("magickit.core.parked_index", "ParkedIndexStore"),
    ("magickit.core.project_archive", None),
    ("magickit.core.remediation_ledger", None),
    ("magickit.core.stop_ledger", "StopLedgerStore"),
    ("magickit.executor_pool.store", "ExecutorPoolStore"),
    ("magickit.identity_claim.store", "IdentityClaimStore"),
)


def _store_classes() -> list[type]:
    out = []
    for module_name, cls_name in _OTHER_STORES:
        module = importlib.import_module(module_name)
        if cls_name is None:
            found = [
                obj for obj in vars(module).values()
                if isinstance(obj, type)
                and obj.__module__ == module_name
                and hasattr(obj, "_create_tables")
            ]
            assert found, module_name
            out.extend(found)
        else:
            out.append(getattr(module, cls_name))
    return out


def _dummy(col_type: str, name: str) -> Any:
    t = (col_type or "").upper()
    if "INT" in t:
        return 1
    if "REAL" in t or "FLOA" in t or "DOUB" in t:
        return 1.0
    return f"x-{name}"


def _populate_every_table(db_path: str) -> None:
    """One generic row in every table that has none yet."""
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in tables:
            if conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]:
                continue
            cols = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()[0] or ""
            # CHECK (<col> IN ('a', 'b', ...)): try each allowed value in turn.
            allowed = {
                m.group(1): re.findall(r"'([^']*)'", m.group(2))
                for m in re.finditer(r"(\w+)\s+IN\s*\(([^)]*)\)", sql)
            }
            cols = [
                c for c in cols
                # rowid alias: let SQLite assign it
                if not (c[5] == 1 and "INT" in (c[2] or "").upper()
                        and sum(x[5] > 0 for x in cols) == 1)
            ]
            names = [f'"{c[1]}"' for c in cols]
            insert = (
                f'INSERT INTO "{table}" ({", ".join(names)}) '
                f'VALUES ({", ".join("?" for _ in names)})'
            )
            rounds = max([len(v) for v in allowed.values()] + [1])
            last: Exception | None = None
            for attempt in range(rounds * 2):
                pick, sparse = attempt // 2, attempt % 2 == 1
                values = []
                for _cid, name, col_type, notnull, _default, pk in cols:
                    if name in allowed and allowed[name]:
                        values.append(allowed[name][pick % len(allowed[name])])
                    elif sparse and not notnull and not pk:
                        values.append(None)  # cross-column CHECKs
                    else:
                        values.append(_dummy(col_type, name))
                try:
                    conn.execute(insert, values)
                    break
                except sqlite3.IntegrityError as e:
                    last = e
            else:
                raise AssertionError(f"could not populate {table}: {last}")
        conn.commit()
        empty = [
            t for t in tables
            if not conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        ]
        assert not empty, empty
    finally:
        conn.close()


def _snapshot_db(db: Path) -> dict[str, Any]:
    """``sqlite_master``, and per table the row count and a digest of the full
    content (all columns, all rows, sorted). Opened ``mode=ro``."""
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        master = sorted(
            conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall(),
            key=repr,
        )
        tables = {}
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall():
            rows = conn.execute(f'SELECT * FROM "{name}"').fetchall()
            digest = hashlib.sha256(
                json.dumps(sorted(repr(r) for r in rows)).encode()
            ).hexdigest()
            tables[name] = (len(rows), digest)
    finally:
        conn.close()
    return {"master": master, "tables": tables}


def snapshot(data_dir: Path) -> dict[str, Any]:
    """:func:`_snapshot_db` for every DB file under ``data_dir``."""
    return {db.name: _snapshot_db(db) for db in sorted(data_dir.glob("*.db"))}


class AuthorizerSpy:
    """Installs a ``set_authorizer`` hook on every connection a store opens."""

    def __init__(self) -> None:
        self.connections = 0
        self.writes: list[tuple[int, Any, Any]] = []

    def _cb(self, action: int, arg1: Any, arg2: Any, _db: Any, _src: Any) -> int:
        if action in WRITE_ACTIONS or (action == sqlite3.SQLITE_PRAGMA and arg2 is not None):
            self.writes.append((action, arg1, arg2))
        return sqlite3.SQLITE_OK

    def install(self, monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
        orig = store._connect
        spy = self

        @asynccontextmanager
        async def wrapped(*, create: bool = False):
            async with orig(create=create) as conn:
                spy.connections += 1
                await conn.set_authorizer(spy._cb)
                yield conn

        monkeypatch.setattr(store, "_connect", wrapped)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    d.mkdir()
    return d


@pytest.fixture
async def full_db(data_dir: Path) -> str:
    """A Magickit data dir whose shared DB has every store's tables, each with rows."""
    from magickit.core.migrations import MigrationManager
    from magickit.core.state_manager import StateManager

    db = str(data_dir / "magickit.db")
    sm = StateManager(db_path=db)
    await sm.initialize()
    await sm.close()
    await MigrationManager(db_path=db).migrate()
    DecisionMaterialStore(db).ensure_schema()
    EscalationLabelStore(db).ensure_schema()
    for cls in _store_classes():
        async with aiosqlite.connect(db) as conn:
            conn.row_factory = aiosqlite.Row
            await cls(db)._create_tables(conn)
            await conn.commit()

    store = DecisionMaterialStore(db)
    common = dict(
        signature=None, question=None, options=None, recommendation=None,
        recommendation_reason=None, unknowns=None,
    )
    await store.put_material(project="p", thread_id="T-a", head_msg_id="msg-10",
                             rules_hash=H1, rules=RULES1, **common)
    await store.put_material(project="p", thread_id="T-d", head_msg_id="msg-11",
                             rules_hash=H3, **common)
    await store.put_material(project="p", thread_id="T-e", head_msg_id="msg-12", **common)
    await store.put_material(project="p", thread_id="T-f", head_msg_id="msg-13",
                             rules_hash=H2, rules=RULES2, **common)
    await store.put_material(project="p", thread_id="T-h-head", head_msg_id="msg-x1",
                             rules_hash=H1, **common)
    await store.put_material(project="p", thread_id="T-h-hash", head_msg_id="msg-14",
                             rules_hash="sha256:" + H1, **common)
    await EscalationLabelStore(db).append({
        "project": "p", "thread_id": "T-a", "target_msg_id": "msg-9",
        "label": "should_ask", "reason_tags": ["rule_1"],
        "snapshot_source": "material_fresh",
    })
    _populate_every_table(db)
    return db


async def _call(store: DecisionMaterialStore, thread_id: str) -> dict[str, Any]:
    return await read_stored_decision_material(store, project="p", thread_id=thread_id)


async def _call_watched(monkeypatch, data_dir: Path, store, thread_id: str) -> dict[str, Any]:
    """The tool call, with all three no-logical-write checks around it."""
    spy = AuthorizerSpy()
    spy.install(monkeypatch, store)
    before = snapshot(data_dir)
    result = await _call(store, thread_id)
    assert snapshot(data_dir) == before
    assert spy.writes == []
    monkeypatch.undo()
    return result


# --- pure derivation -----------------------------------------------------------


def test_derive_rule_choices():
    assert derive_rule_choices(None) == (RULES_LEGACY, None, tuple(LEGACY_IDS))
    assert derive_rule_choices([]) == (RULES_LEGACY, None, tuple(LEGACY_IDS))
    got = derive_rule_choices(RULES2)
    assert got.kind == RULES_CATALOG and got.rules == RULES2
    assert got.ids == ("rule_2", "rule_7")


# --- the contract, cases (a) (c)-(h), with the no-write checks ------------------

CASES = {
    # (a) everything present
    "T-a": {"stored": True, "head_msg_id": "msg-10", "rules_hash": H1,
            "rules_catalog_ids": [f"rule_{n}" for n in range(1, 7)],
            "stored_rule_choices": [f"rule_{n}" for n in range(1, 7)]},
    # (c) no material
    "T-none": {"stored": False, "head_msg_id": None, "rules_hash": None,
               "rules_catalog_ids": None, "stored_rule_choices": []},
    # (d) no catalog under the hash: legacy
    "T-d": {"stored": True, "head_msg_id": "msg-11", "rules_hash": H3,
            "rules_catalog_ids": None, "stored_rule_choices": LEGACY_IDS},
    # (e) no rules_hash: legacy
    "T-e": {"stored": True, "head_msg_id": "msg-12", "rules_hash": None,
            "rules_catalog_ids": None, "stored_rule_choices": LEGACY_IDS},
    # (f) a second catalog under another hash: each thread gets its own
    "T-f": {"stored": True, "head_msg_id": "msg-13", "rules_hash": H2,
            "rules_catalog_ids": ["rule_2", "rule_7"],
            "stored_rule_choices": ["rule_2", "rule_7"]},
    # (h) head / hash outside the patterns: fixed error, value never shown
    "T-h-head": {"error": ERR_VALUE_OUT_OF_SHAPE},
    "T-h-hash": {"error": ERR_VALUE_OUT_OF_SHAPE},
}


@pytest.mark.parametrize("thread_id", sorted(CASES))
async def test_tool_makes_no_logical_writes(monkeypatch, data_dir, full_db, thread_id):
    store = DecisionMaterialStore(full_db)
    result = await _call_watched(monkeypatch, data_dir, store, thread_id)
    assert result == CASES[thread_id]
    if "error" not in result:
        assert tuple(result) == RESULT_KEYS


async def test_stale_material_is_answered_from_storage(monkeypatch, data_dir, full_db):
    """(g): freshness is never read. A later PUT for another head of the same
    thread is what "stale" means to the page; the tool answers from the row."""
    store = DecisionMaterialStore(full_db)
    await store.put_material(
        project="p", thread_id="T-a", head_msg_id="msg-99", rules_hash=H1,
        signature=None, question=None, options=None, recommendation=None,
        recommendation_reason=None, unknowns=None,
    )
    result = await _call_watched(monkeypatch, data_dir, store, "T-a")
    assert result["head_msg_id"] == "msg-99"
    assert result["stored_rule_choices"] == [f"rule_{n}" for n in range(1, 7)]


async def test_choices_equal_the_page_derivation(full_db, monkeypatch):
    """Parity: the tool and the label page's ``_rule_catalog_for`` give the same
    ids for every stored case."""
    from magickit.web import decisions as decisions_module
    from magickit.web import escalation_labels as labels

    store = DecisionMaterialStore(full_db)
    monkeypatch.setattr(decisions_module, "_get_material_store", lambda: store)
    for thread_id in ("T-a", "T-d", "T-e", "T-f"):
        material = await store.get_material(project="p", thread_id=thread_id)
        kind, rules = await labels._rule_catalog_for(material)
        page_ids = [v for v, _, _ in labels._rule_choices(kind, rules)]
        assert (await _call(store, thread_id))["stored_rule_choices"] == page_ids


# --- schema and read errors -------------------------------------------------------


async def test_never_migrated_db_is_schema_unsupported(monkeypatch, data_dir):
    db = data_dir / "magickit.db"
    sqlite3.connect(db).close()  # an empty DB file, no tables
    store = DecisionMaterialStore(str(db))
    assert await _call_watched(monkeypatch, data_dir, store, "T-a") == {
        "error": ERR_SCHEMA_UNSUPPORTED
    }


@pytest.mark.parametrize("missing", ["rules_hash", "rules_commit", "rules_verified"])
async def test_old_schema_is_schema_unsupported(monkeypatch, data_dir, missing):
    db = data_dir / "magickit.db"
    store = DecisionMaterialStore(str(db))
    store.ensure_schema()
    conn = sqlite3.connect(db)
    conn.execute(f"ALTER TABLE decision_materials DROP COLUMN {missing}")
    conn.commit()
    conn.close()
    fresh = DecisionMaterialStore(str(db))
    assert await _call_watched(monkeypatch, data_dir, fresh, "T-a") == {
        "error": ERR_SCHEMA_UNSUPPORTED
    }


async def test_ensure_schema_brings_old_db_current_and_is_idempotent(data_dir):
    db = data_dir / "magickit.db"
    conn = sqlite3.connect(db)
    conn.execute("""
        CREATE TABLE decision_materials (
            project TEXT NOT NULL, thread_id TEXT NOT NULL,
            head_msg_id TEXT NOT NULL, signature TEXT, question TEXT,
            options_json TEXT, recommendation TEXT,
            recommendation_reason TEXT, unknowns_json TEXT,
            stored_at TEXT NOT NULL, UNIQUE(project, thread_id)
        )
    """)
    conn.commit()
    conn.close()
    store = DecisionMaterialStore(str(db))
    assert await store.schema_missing()
    store.ensure_schema()
    assert not await store.schema_missing()
    once = snapshot(data_dir)
    store.ensure_schema()
    assert snapshot(data_dir) == once
    # An empty directory too: ensure_schema creates dir, file and schema.
    other = data_dir / "sub" / "new.db"
    DecisionMaterialStore(str(other)).ensure_schema()
    assert not await DecisionMaterialStore(str(other)).schema_missing()


async def test_corrupt_db_is_read_failed(monkeypatch, data_dir):
    db = data_dir / "magickit.db"
    db.write_bytes(b"this is not a sqlite database" * 200)
    store = DecisionMaterialStore(str(db))
    before = db.read_bytes()
    assert await _call(store, "T-a") == {"error": ERR_READ_FAILED}
    assert db.read_bytes() == before


async def test_missing_db_file_is_read_failed_and_not_created(data_dir):
    db = data_dir / "magickit.db"
    store = DecisionMaterialStore(str(db))
    assert await _call(store, "T-a") == {"error": ERR_READ_FAILED}
    assert not db.exists()
    assert list(data_dir.iterdir()) == []


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="file read permission cannot be withdrawn here",
)
async def test_unreadable_db_is_read_failed(data_dir):
    db = data_dir / "magickit.db"
    store = DecisionMaterialStore(str(db))
    store.ensure_schema()
    os.chmod(db, 0)
    try:
        assert await _call(store, "T-a") == {"error": ERR_READ_FAILED}
    finally:
        os.chmod(db, 0o600)


def test_read_constructors_touch_nothing(tmp_path):
    missing = tmp_path / "no" / "such" / "dir" / "x.db"
    DecisionMaterialStore(str(missing))
    EscalationLabelStore(str(missing))
    assert not (tmp_path / "no").exists()


# --- the label page's store reads ---------------------------------------------------


async def test_label_page_store_reads_make_no_logical_writes(monkeypatch, data_dir, full_db):
    """``latest_target`` / ``history`` / ``list_labels`` (label store) and
    ``get_material`` / ``list_heads`` / ``get_rule_catalog`` (the reads behind
    ``_anchor_candidates`` and ``_rule_catalog_for``) run SELECT only."""
    labels_store = EscalationLabelStore(full_db)
    material_store = DecisionMaterialStore(full_db)
    spy = AuthorizerSpy()
    spy.install(monkeypatch, labels_store)
    spy.install(monkeypatch, material_store)
    before = snapshot(data_dir)

    assert await labels_store.latest_target(project="p", thread_id="T-a") == ("msg-9", "msg-9")
    assert len(await labels_store.history(project="p", thread_id="T-a", target_msg_id="msg-9")) == 1
    assert await labels_store.list_labels(project="p")
    assert await material_store.get_material(project="p", thread_id="T-a")
    assert await material_store.list_heads(project="p", thread_id="T-a")
    assert await material_store.get_rule_catalog(H1) == RULES1
    assert await material_store.list_materials()

    assert snapshot(data_dir) == before
    assert spy.writes == []
    assert spy.connections == 7


# --- MCP registration ------------------------------------------------------------------


async def test_registered_tool_returns_the_contract(full_db, data_dir):
    from fastmcp import Client, FastMCP

    from magickit.mcp.tools import decision_material

    class _S:
        db_path = full_db

    mcp = FastMCP(name="t")
    decision_material.register_tools(mcp, _S())  # type: ignore[arg-type]
    before = snapshot(data_dir)
    async with Client(mcp) as client:
        res = await client.call_tool(
            "get_stored_decision_material", {"project": "p", "thread_id": "T-a"}
        )
    assert res.structured_content == CASES["T-a"]
    assert snapshot(data_dir) == before


# --- parity with the rendered label page, and the page's GET path -------------------

from tests.unit.test_escalation_labels import (  # noqa: E402
    AUTHORS,
    PROJECT,
    THREAD,
    esc,
    fake_adapter,
    label_get,
    m,
    put_material,
)


@pytest.fixture
def _page_env(monkeypatch):
    from magickit.config import Settings
    from magickit.mcp.tools import chatroom as chatroom_tools
    from magickit.web import escalation_labels as el

    chatroom_tools.configure(Settings())
    monkeypatch.setattr(el, "_label_authors", lambda: AUTHORS)
    yield
    chatroom_tools._settings = None


def _rule_checkboxes(html: str) -> list[str]:
    return re.findall(r'name="_esc_tags" value="(rule_\d+)"', html)


def _snapshot_file(db: str) -> dict[str, Any]:
    return _snapshot_db(Path(db))


PAGE_CASES = {
    # (a) catalog under the material's hash
    "a": dict(rules_hash=H1, rules=RULES1),
    # (d) a hash with no catalog: legacy
    "d": dict(rules_hash=H3),
    # (e) no hash: legacy
    "e": dict(),
}


@pytest.mark.parametrize("case", sorted(PAGE_CASES))
async def test_choices_equal_rendered_checkboxes(
    case, _page_env, isolated_material_store, isolated_label_store, monkeypatch
):
    """Parity with the HTML: when the page shows rule boxes, their ``value``s are
    ``stored_rule_choices``. The page GET itself makes no logical writes."""
    store = isolated_material_store()
    # (f): another catalog under another hash is present in every case.
    await store.put_material(
        project=PROJECT, thread_id="T-other", head_msg_id="msg-x", signature=None,
        question=None, rules_hash=H2, rules=RULES2, options=None, recommendation=None,
        recommendation_reason=None, unknowns=None,
    )
    await put_material(isolated_material_store, "msg-2", **PAGE_CASES[case])

    spy = AuthorizerSpy()
    spy.install(monkeypatch, store)
    spy.install(monkeypatch, isolated_label_store())
    before = _snapshot_file(store.db_path)
    r = await label_get(fake_adapter([esc("msg-2")]), "?msg=msg-2")
    assert r.status_code == 200
    assert _snapshot_file(store.db_path) == before
    assert spy.writes == [] and spy.connections > 0

    tool = await read_stored_decision_material(store, project=PROJECT, thread_id=THREAD)
    assert _rule_checkboxes(r.text) == tool["stored_rule_choices"]


async def test_stale_material_page_parity(
    _page_env, isolated_material_store, isolated_label_store, monkeypatch
):
    """(g): the material's head is behind the thread; the page still shows the
    stored catalog's boxes and the tool gives the same ids."""
    store = isolated_material_store()
    await put_material(isolated_material_store, "msg-1", rules_hash=H1, rules=RULES1)
    spy = AuthorizerSpy()
    spy.install(monkeypatch, store)
    spy.install(monkeypatch, isolated_label_store())
    before = _snapshot_file(store.db_path)
    r = await label_get(
        fake_adapter([m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]), "?msg=msg-2"
    )
    assert r.status_code == 200
    assert _snapshot_file(store.db_path) == before
    assert spy.writes == []
    tool = await read_stored_decision_material(store, project=PROJECT, thread_id=THREAD)
    assert tool["head_msg_id"] == "msg-1"
    assert _rule_checkboxes(r.text) == tool["stored_rule_choices"]
