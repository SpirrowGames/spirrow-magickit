"""``decision_material_facts`` and the SELECT-only read paths.

spirrow-magickit T-decision-material-readonly-tool (filed msg-2495), design
spirrow-mindwire T-proposer-reads-magickit-decision-material rev.6
(msg-11720) with rev.3 D-2'' / D-6'' (msg-11693), rev.5 D-6⁗ / D-7‴
(msg-11717) and the human's ruling msg-11697.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from magickit.config import Settings
from magickit.core.decision_materials import DecisionMaterialStore
from magickit.core.escalation_labels import EscalationLabelStore
from magickit.core.rule_choices import derive_rule_choices
from magickit.core.state_manager import StateManager
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.mcp.tools.decision_material import (
    FACT_KEYS,
    FactsError,
    check_facts_shape,
    read_facts,
)
from magickit.web import decisions as decisions_module
from magickit.web import escalation_labels as el
from tests.unit.test_escalation_labels import (
    AUTHORS,
    PROJECT,
    THREAD,
    esc,
    fake_adapter,
    label_get,
    m,
    page_get,
)

H1 = "1" * 64
H2 = "2" * 64
SIX = [{"id": f"rule_{n}", "text": f"第 {n} 条の本文。"} for n in range(1, 7)]
TWO = [{"id": "rule_1", "text": "一。"}, {"id": "rule_7", "text": "七。"}]
LEGACY = [f"rule_{n}" for n in range(1, 6)]

# ---------------------------------------------------------------------------
# write-SQL detection: a sqlite3.Connection subclass passed as the stores'
# connection_factory, so every connection they open carries the hook.
# ---------------------------------------------------------------------------

_WRITE_ACTIONS = {
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_ALTER_TABLE,
} | {
    getattr(sqlite3, n)
    for n in dir(sqlite3)
    if n.startswith(("SQLITE_CREATE_", "SQLITE_DROP_"))
}
#: PRAGMAs that take an argument but only read. The authorizer cannot tell
#: ``PRAGMA x = v`` from ``PRAGMA x(v)``, so any other PRAGMA with an
#: argument counts as an assignment.
_READ_PRAGMAS = {"table_info", "table_xinfo", "index_list", "index_info"}


class AuthzConnection(sqlite3.Connection):
    writes: list[tuple[Any, ...]] = []
    opened: int = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        type(self).opened += 1
        self.set_authorizer(self._authorize)

    def _authorize(self, action, arg1, arg2, db, source):  # noqa: ANN001
        if action in _WRITE_ACTIONS or (
            action == sqlite3.SQLITE_PRAGMA
            and arg2 is not None
            and str(arg1).lower() not in _READ_PRAGMAS
        ):
            type(self).writes.append((action, arg1, arg2))
        return sqlite3.SQLITE_OK


def _snapshot(path: Path) -> dict[str, Any]:
    """sqlite_master, every table's row count and a digest of all its rows."""
    conn = sqlite3.connect(path)
    try:
        master = sorted(conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"))
        tables = [r[1] for r in master if r[0] == "table"]
        out: dict[str, Any] = {"master": master}
        for t in tables:
            rows = conn.execute(f'SELECT rowid, * FROM "{t}" ORDER BY rowid').fetchall()
            out[t] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        return out
    finally:
        conn.close()


def _fill_every_table(path: Path) -> None:
    """One row in every table of the DB (labels, read state, audit included)."""
    conn = sqlite3.connect(path)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for t in tables:
            cols = conn.execute(f'PRAGMA table_info("{t}")').fetchall()
            names, values = [], []
            for _cid, name, ctype, _notnull, _default, pk in cols:
                if pk and "INT" in (ctype or "").upper():
                    continue
                names.append(f'"{name}"')
                ctype = (ctype or "").upper()
                values.append(
                    1 if "INT" in ctype else 1.5 if ("REAL" in ctype or "FLOA" in ctype)
                    else f"fill-{t}-{name}"
                )
            conn.execute(
                f'INSERT OR IGNORE INTO "{t}" ({", ".join(names)}) '
                f'VALUES ({", ".join("?" for _ in names)})',
                values,
            )
        conn.commit()
        for t in tables:
            assert conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] >= 1, t
    finally:
        conn.close()


@pytest.fixture
async def env(tmp_path, monkeypatch):
    """A data dir whose one DB carries every table, filled, plus the stores."""
    db = tmp_path / "data" / "magickit.db"
    AuthzConnection.writes = []
    material = DecisionMaterialStore(str(db), connection_factory=AuthzConnection)
    labels = EscalationLabelStore(str(db), connection_factory=AuthzConnection)
    material.ensure_schema()
    labels.ensure_schema()
    state = StateManager(db_path=str(db))
    await state.initialize()
    await state.close() if hasattr(state, "close") else None
    _fill_every_table(db)
    monkeypatch.setattr(decisions_module, "_get_material_store", lambda: material)
    monkeypatch.setattr(el, "_get_label_store", lambda: labels)
    return {"db": db, "material": material, "labels": labels}


async def _put(store: DecisionMaterialStore, thread: str, head: str, **kw: Any) -> None:
    await store.put_material(
        project=PROJECT, thread_id=thread, head_msg_id=head, signature=None,
        question="q?", options=None, recommendation=None,
        recommendation_reason=None, unknowns=None, **kw,
    )


async def _call_unchanged(env: dict[str, Any], thread: str) -> dict[str, Any] | str:
    """Call the tool; assert no logical write happened. Returns facts or code."""
    before = _snapshot(env["db"])
    AuthzConnection.writes = []
    opened = AuthzConnection.opened
    try:
        result: dict[str, Any] | str = await read_facts(env["material"], PROJECT, thread)
    except FactsError as e:
        result = e.code
    assert AuthzConnection.writes == []
    assert _snapshot(env["db"]) == before
    if isinstance(result, dict):
        assert AuthzConnection.opened > opened  # the hook was on the connection used
    return result


# ===========================================================================
# Cases (a)-(h): contract, parity with the pure function, no logical writes
# ===========================================================================


async def _expected_choices(store: DecisionMaterialStore, rules_hash: str | None) -> list[str]:
    catalog = await store.get_rule_catalog(rules_hash) if rules_hash else None
    return list(derive_rule_choices(catalog).ids)


async def test_a_everything_present(env):
    await _put(env["material"], THREAD, "msg-10", rules_hash=H1, rules=SIX)
    facts = await _call_unchanged(env, THREAD)
    assert facts == {
        "stored": True,
        "head_msg_id": "msg-10",
        "rules_hash": H1,
        "rules_catalog_ids": [f"rule_{n}" for n in range(1, 7)],
        "stored_rule_choices": [f"rule_{n}" for n in range(1, 7)],
    }
    assert facts["stored_rule_choices"] == await _expected_choices(env["material"], H1)


async def test_c_no_material(env):
    facts = await _call_unchanged(env, "T-none")
    # rev.3 D-6'': stored=false gives stored_rule_choices=[] (nothing is
    # derived when nothing is stored), and every other value null.
    assert facts == {
        "stored": False, "head_msg_id": None, "rules_hash": None,
        "rules_catalog_ids": None, "stored_rule_choices": [],
    }


async def test_d_no_catalog_is_legacy(env):
    await _put(env["material"], THREAD, "msg-10", rules_hash=H2)
    facts = await _call_unchanged(env, THREAD)
    assert facts["rules_hash"] == H2
    assert facts["rules_catalog_ids"] is None
    assert facts["stored_rule_choices"] == LEGACY == await _expected_choices(env["material"], H2)


async def test_e_no_rules_hash_is_legacy(env):
    await _put(env["material"], THREAD, "msg-10")
    facts = await _call_unchanged(env, THREAD)
    assert facts["rules_hash"] is None and facts["rules_catalog_ids"] is None
    assert facts["stored_rule_choices"] == LEGACY == await _expected_choices(env["material"], None)


async def test_f_two_catalogs_each_thread_gets_its_own(env):
    await _put(env["material"], THREAD, "msg-10", rules_hash=H1, rules=SIX)
    await _put(env["material"], "T-other", "msg-11", rules_hash=H2, rules=TWO)
    a = await _call_unchanged(env, THREAD)
    b = await _call_unchanged(env, "T-other")
    assert a["stored_rule_choices"] == [f"rule_{n}" for n in range(1, 7)]
    assert b["rules_catalog_ids"] == b["stored_rule_choices"] == ["rule_1", "rule_7"]


async def test_g_stale_material_still_reports_stored_facts(env):
    # The thread has moved past msg-10; the tool never reads the thread, so
    # it reports what is stored, whatever the page would say about freshness.
    await _put(env["material"], THREAD, "msg-10", rules_hash=H1, rules=SIX)
    facts = await _call_unchanged(env, THREAD)
    assert facts["head_msg_id"] == "msg-10"
    assert facts["stored_rule_choices"] == await _expected_choices(env["material"], H1)


@pytest.mark.parametrize(
    "head, rules_hash",
    [
        ("abc", H1),
        ("msg-1234567890123", H1),
        ("msg-10", "sha256:" + H1),
        ("msg-10", "A" * 64),
        ("msg-10", "h1"),
    ],
)
async def test_h_head_or_hash_out_of_shape(env, head, rules_hash):
    await _put(env["material"], THREAD, head, rules_hash=rules_hash)
    assert await _call_unchanged(env, THREAD) == "value_out_of_shape"


@pytest.mark.parametrize("stored_hash", ["", b"", b"\x00" * 32])
async def test_h_empty_or_blob_hash_is_out_of_shape_not_legacy(env, stored_hash):
    """A non-NULL hash outside the pattern is never folded into NULL (legacy)."""
    await _put(env["material"], THREAD, "msg-10", rules_hash=H1, rules=SIX)
    with sqlite3.connect(env["db"]) as conn:
        conn.execute(
            "UPDATE decision_materials SET rules_hash = ? WHERE thread_id = ?",
            (stored_hash, THREAD),
        )
    assert await _call_unchanged(env, THREAD) == "value_out_of_shape"


async def test_catalog_id_beyond_narrowing_is_out_of_shape(env):
    wide = [{"id": "rule_1234567890", "text": "十桁。"}]
    await _put(env["material"], THREAD, "msg-10", rules_hash=H1, rules=wide)
    assert await _call_unchanged(env, THREAD) == "value_out_of_shape"


@pytest.mark.parametrize(
    "bad",
    [
        {"stored": True},
        {"stored": 1, "head_msg_id": None, "rules_hash": None,
         "rules_catalog_ids": None, "stored_rule_choices": []},
        {"stored": True, "head_msg_id": None, "rules_hash": None,
         "rules_catalog_ids": [], "stored_rule_choices": []},
        {"stored": True, "head_msg_id": None, "rules_hash": None,
         "rules_catalog_ids": None, "stored_rule_choices": ["rule_1", "rule_1"]},
        {"stored": True, "head_msg_id": None, "rules_hash": None,
         "rules_catalog_ids": None, "stored_rule_choices": [f"rule_{n}" for n in range(1, 52)]},
        {"stored": True, "head_msg_id": None, "rules_hash": None,
         "rules_catalog_ids": None, "stored_rule_choices": [], "extra": 1},
    ],
)
def test_shape_check_rejects_missing_extra_and_bad_values(bad):
    with pytest.raises(FactsError) as ei:
        check_facts_shape(bad)
    assert ei.value.code == "value_out_of_shape"
    assert str(ei.value) == "value_out_of_shape"


def test_fact_keys_are_exactly_five():
    assert FACT_KEYS == {
        "stored", "head_msg_id", "rules_hash", "rules_catalog_ids", "stored_rule_choices",
    }


# ===========================================================================
# Schema and read errors
# ===========================================================================


def _master(path: Path) -> list[Any]:
    conn = sqlite3.connect(path)
    try:
        return sorted(conn.execute("SELECT type, name, sql FROM sqlite_master"))
    finally:
        conn.close()


async def _facts_on(path: Path) -> dict[str, Any] | str:
    AuthzConnection.writes = []
    store = DecisionMaterialStore(str(path), connection_factory=AuthzConnection)
    try:
        result: dict[str, Any] | str = await read_facts(store, PROJECT, THREAD)
    except FactsError as e:
        result = e.code
    assert AuthzConnection.writes == []
    return result


async def test_unmigrated_db_is_schema_unsupported_and_untouched(tmp_path):
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    before = _master(empty)
    assert await _facts_on(empty) == "schema_unsupported"
    assert _master(empty) == before == []


@pytest.mark.parametrize("missing", ["rules_hash", "rules_commit", "rules_verified"])
async def test_old_schema_missing_late_column_is_schema_unsupported(tmp_path, missing):
    db = tmp_path / "old.db"
    DecisionMaterialStore(str(db)).ensure_schema()
    conn = sqlite3.connect(db)
    conn.execute(f"ALTER TABLE decision_materials DROP COLUMN {missing}")
    conn.commit()
    conn.close()
    before = _snapshot(db)
    assert await _facts_on(db) == "schema_unsupported"
    assert _snapshot(db) == before


async def test_missing_catalog_table_is_schema_unsupported(tmp_path):
    db = tmp_path / "nocat.db"
    store = DecisionMaterialStore(str(db))
    store.ensure_schema()
    await _put(store, THREAD, "msg-10", rules_hash=H1, rules=SIX)
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE tierc_rule_catalogs")
    conn.commit()
    conn.close()
    assert await _facts_on(db) == "schema_unsupported"


async def test_corrupt_db_is_read_failed_not_stored_false(tmp_path):
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"this is not a sqlite database" * 200)
    before = db.read_bytes()
    assert await _facts_on(db) == "read_failed"
    assert db.read_bytes() == before


async def test_missing_db_file_is_read_failed_and_not_created(tmp_path):
    db = tmp_path / "nodir" / "missing.db"
    assert await _facts_on(db) == "read_failed"
    assert not db.exists()
    assert not db.parent.exists()


@pytest.mark.skipif(os.name == "nt", reason="read permission cannot be removed on Windows")
async def test_unreadable_db_is_read_failed(tmp_path):
    db = tmp_path / "noperm.db"
    DecisionMaterialStore(str(db)).ensure_schema()
    os.chmod(db, 0)
    try:
        if os.access(db, os.R_OK):
            pytest.skip("running with privileges that ignore file modes")
        assert await _facts_on(db) == "read_failed"
    finally:
        os.chmod(db, 0o600)


async def test_error_never_carries_a_value(env):
    """The MCP function returns ``{"error": code}`` and nothing else."""
    from fastmcp import FastMCP

    from magickit.mcp.tools import decision_material

    mcp = FastMCP(name="t")
    decision_material.register_tools(mcp, Settings(db_path=str(env["db"])))
    tool = await mcp.get_tool("decision_material_facts")
    await _put(env["material"], THREAD, "abc", rules_hash="sha256:secret-ish")
    out = await tool.fn(project=PROJECT, thread_id=THREAD)
    assert out == {"error": "value_out_of_shape"}


# ===========================================================================
# ensure_schema()
# ===========================================================================


def test_ensure_schema_upgrades_old_db_and_is_idempotent(tmp_path):
    fresh = tmp_path / "fresh.db"
    DecisionMaterialStore(str(fresh)).ensure_schema()
    target = _master(fresh)

    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.execute(
        "CREATE TABLE decision_materials (project TEXT NOT NULL, thread_id TEXT NOT NULL, "
        "head_msg_id TEXT NOT NULL, signature TEXT, question TEXT, options_json TEXT, "
        "recommendation TEXT, recommendation_reason TEXT, unknowns_json TEXT, "
        "stored_at TEXT NOT NULL, UNIQUE(project, thread_id))"
    )
    conn.commit()
    conn.close()
    store = DecisionMaterialStore(str(old))
    store.ensure_schema()
    cols = {r[1] for r in sqlite3.connect(old).execute("PRAGMA table_info(decision_materials)")}
    fresh_cols = {
        r[1] for r in sqlite3.connect(fresh).execute("PRAGMA table_info(decision_materials)")
    }
    assert cols == fresh_cols
    assert {"rules_commit", "rules_verified", "rules_hash"} <= cols
    once = _snapshot(old)
    store.ensure_schema()
    assert _snapshot(old) == once
    assert {r[1] for r in _master(old)} == {r[1] for r in target}

    empty = tmp_path / "sub" / "empty.db"
    DecisionMaterialStore(str(empty)).ensure_schema()
    assert _master(empty) == target


def test_label_store_ensure_schema_is_idempotent(tmp_path):
    db = tmp_path / "labels.db"
    store = EscalationLabelStore(str(db))
    store.ensure_schema()
    once = _snapshot(db)
    store.ensure_schema()
    assert _snapshot(db) == once
    assert "escalation_labels" in once


def test_constructors_do_no_io(tmp_path):
    db = tmp_path / "x" / "y.db"
    DecisionMaterialStore(str(db))
    EscalationLabelStore(str(db))
    assert not db.parent.exists()


# ===========================================================================
# Label page: parity with the rendered checkboxes, and no logical writes
# ===========================================================================


@pytest.fixture
def _page(monkeypatch):
    chatroom_tools.configure(Settings())
    monkeypatch.setattr(el, "_label_authors", lambda: AUTHORS)
    yield
    chatroom_tools._settings = None


def _rule_checkboxes(html: str) -> list[str]:
    return re.findall(r'name="_esc_tags" value="(rule_\d+)"', html)


async def _page_unchanged(env: dict[str, Any], coro) -> Any:
    before = _snapshot(env["db"])
    AuthzConnection.writes = []
    r = await coro
    assert AuthzConnection.writes == []
    assert _snapshot(env["db"]) == before
    return r


@pytest.mark.parametrize(
    "case",
    ["a_catalog", "d_no_catalog", "e_no_hash", "f_other_catalog", "g_stale"],
)
async def test_parity_with_page_checkboxes(env, _page, case):
    store = env["material"]
    await _put(store, "T-other", "msg-1", rules_hash=H2, rules=TWO)
    if case == "a_catalog":
        await _put(store, THREAD, "msg-2", rules_hash=H1, rules=SIX)
    elif case == "d_no_catalog":
        await _put(store, THREAD, "msg-2", rules_hash="3" * 64)
    elif case == "e_no_hash":
        await _put(store, THREAD, "msg-2")
    elif case == "f_other_catalog":
        await _put(store, THREAD, "msg-2", rules_hash=H2)
    elif case == "g_stale":
        await _put(store, THREAD, "msg-1", rules_hash=H1, rules=SIX)
    msgs = (
        [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
        if case == "g_stale"
        else [esc("msg-2")]
    )
    facts = await _call_unchanged(env, THREAD)
    r = await _page_unchanged(env, page_get(fake_adapter(msgs)))
    assert r.status_code == 200
    shown = _rule_checkboxes(r.text)
    assert shown, "the page shows its rule boxes in every case here"
    assert facts["stored_rule_choices"] == shown
    kind, rules = await el._rule_catalog_for(await store.get_material(
        project=PROJECT, thread_id=THREAD))
    assert facts["stored_rule_choices"] == list(derive_rule_choices(rules).ids)


async def test_label_page_get_paths_write_nothing(env, _page, monkeypatch):
    """``label`` GET runs ``_anchor_candidates`` / ``latest_target`` / ``history``."""
    await _put(env["material"], THREAD, "msg-2", rules_hash=H1, rules=SIX)
    await env["labels"].append({
        "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-2",
        "label": "should_ask", "reason_tags": ["rule_1"], "snapshot_source": "material",
    })
    adapter = fake_adapter([esc("msg-2")])
    # Wrapping spies: the real SQLite reads still run under the write hook,
    # and the test proves each intended lookup was awaited to completion.
    awaited: list[str] = []
    store_cls = type(env["labels"])
    for name in ("latest_target", "history"):
        real = getattr(store_cls, name)

        async def spy(self, *a, _real=real, _name=name, **kw):
            result = await _real(self, *a, **kw)
            awaited.append(_name)  # recorded only after the real read completed
            return result

        monkeypatch.setattr(store_cls, name, spy)
    real_anchor = el._anchor_candidates

    async def anchor_spy(*a, **kw):
        result = await real_anchor(*a, **kw)
        awaited.append("_anchor_candidates")
        return result

    monkeypatch.setattr(el, "_anchor_candidates", anchor_spy)
    for query, expect in (("", {"_anchor_candidates", "latest_target", "history"}),
                          ("?msg=msg-2", {"_anchor_candidates", "history"})):
        awaited.clear()
        r = await _page_unchanged(env, label_get(adapter, query))
        assert r.status_code == 200, (query, r.status_code)
        assert expect <= set(awaited), (query, awaited)
    r = await _page_unchanged(env, page_get(adapter))
    assert r.status_code == 200
    assert _rule_checkboxes(r.text) == [f"rule_{n}" for n in range(1, 7)]


async def test_label_store_reads_do_not_create_a_missing_file(tmp_path):
    db = tmp_path / "gone" / "labels.db"
    store = EscalationLabelStore(str(db))
    with pytest.raises(FileNotFoundError):
        await store.history(project=PROJECT, thread_id=THREAD, target_msg_id="msg-1")
    with pytest.raises(FileNotFoundError):
        await store.latest_target(project=PROJECT, thread_id=THREAD)
    assert not db.parent.exists()


async def test_write_hook_sees_writes_positive_control(env):
    """The hook is live: a write through the same factory is recorded."""
    AuthzConnection.writes = []
    await _put(env["material"], THREAD, "msg-10", rules_hash=H1, rules=SIX)
    actions = {w[0] for w in AuthzConnection.writes}
    assert sqlite3.SQLITE_INSERT in actions


@pytest.mark.parametrize("store_cls", [DecisionMaterialStore, EscalationLabelStore])
async def test_read_connection_never_creates_file_removed_after_check(tmp_path, store_cls):
    """The file vanishes between the is_file() check and the deferred open."""
    db = tmp_path / "d" / "m.db"
    store = store_cls(str(db))
    store.ensure_schema()
    pending = store._connect_read()  # check passes; the open is deferred
    db.unlink()
    with pytest.raises(sqlite3.OperationalError):
        async with pending:
            pass
    assert not db.exists()
