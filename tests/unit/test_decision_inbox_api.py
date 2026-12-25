"""T-duet-secretary-decision-api PR-1: the read-only decision inbox for Duet.

Design: Bohr v2–v8 (msg-2915 / 2917 / 3069 / 3073 / 3081 / 3083 / 3085), ruling A
(msg-3047), Einstein's go. Every infrastructure-looking value here is fake
(``.invalid`` names, 192.0.2.0/24).
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest

from magickit.core.decision_materials import DecisionMaterialStore
from magickit.core.decision_next_hints import DecisionNextHintStore
from magickit.core.decision_summaries import DecisionSummaryStore
from magickit.core.parked_index import ParkedIndexStore
from magickit.web import decision_inbox_api as api
from magickit.web import decision_next, decisions

P = "spirrow-magickit"
NOW = datetime.now(UTC).isoformat().replace("+00:00", "Z")
STALE_MARK = "STALE-MARKER-7f3a"


class FakeAdapter:
    """Conclair stand-in. Records every call; ``mark_read`` must never be one."""

    def __init__(self, threads: dict[str, dict[str, Any]], messages: dict[str, list[dict]]):
        self.threads = threads
        self.messages = messages
        self.calls: list[str] = []

    async def list_project_summaries(self) -> dict[str, Any]:
        self.calls.append("list_project_summaries")
        return {"items": [{"project": P}]}

    async def list_threads(self, *, project: str, limit: int = 500) -> dict[str, Any]:
        self.calls.append("list_threads")
        return {"items": list(self.threads.values()) if project == P else []}

    async def get_thread(self, *, project: str, thread_id: str, **_kw: Any) -> dict[str, Any]:
        self.calls.append("get_thread")
        if thread_id not in self.threads:
            return {"error_type": "NotFound", "error": "no"}
        return {"thread": self.threads[thread_id], "messages": self.messages[thread_id]}

    async def mark_read(self, *_a: Any, **_kw: Any) -> Any:  # pragma: no cover - must not run
        self.calls.append("mark_read")
        raise AssertionError("mark_read called")

    async def close(self) -> None:
        pass


def _thread(tid: str, head: str, title: str = "", status: str = "active") -> dict[str, Any]:
    return {
        "thread_id": tid,
        "title": title or tid,
        "status": status,
        "last_msg_id": head,
        "last_activity_at": "2026-12-18T10:00:00Z",
    }


def _parked_msg(head: str, body: str = "please decide\nNEXT: human") -> list[dict[str, Any]]:
    return [{"msg_id": head, "author": "Bohr", "type": "message", "body": body}]


async def _put_material(db: str, tid: str, head: str, **kw: Any) -> None:
    await DecisionMaterialStore(db_path=db).put_material(
        project=P,
        thread_id=tid,
        head_msg_id=head,
        signature=None,
        question=kw.get("question", "Which one?"),
        parked_lane=kw.get("parked_lane"),
        operator_task=kw.get("operator_task"),
        jev={"should_ask_human": 0.9, "rule": "rule_1", "model_version": "v1"},
        options=kw.get(
            "options",
            [
                {"id": "A", "label": "Do A", "gain": "g", "loss": "l"},
                {"id": "B", "label": "Do B", "gain": "", "loss": ""},
            ],
        ),
        recommendation="A",
        recommendation_reason="because",
        unknowns=kw.get("unknowns", ["u1"]),
    )


async def _put_parked(db: str, rows: list[tuple[str, str, str]]) -> None:
    store = ParkedIndexStore(db_path=db)
    async with aiosqlite.connect(db) as conn:
        await store._create_tables(conn)
        await conn.execute(
            "INSERT OR REPLACE INTO parked_index_sync VALUES (?, 1, 'all', ?, 86400, ?, ?)",
            (P, NOW, NOW, len(rows)),
        )
        for tid, head, lane in rows:
            await conn.execute(
                "INSERT OR REPLACE INTO parked_index_rows VALUES (?, ?, ?, ?, ?, 0)",
                (P, tid, head, lane, "2026-12-18T09:00:00Z"),
            )
        await conn.commit()


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_registered(messages: Any, parked_author: Any) -> Any:
        return ["Bohr", "Heisenberg"], set(), False

    monkeypatch.setattr(decisions, "_participant_choices_registered", fake_registered)


@pytest.fixture
def db(tmp_path: Any) -> str:
    return str(tmp_path / "state.db")


def _settings(db: str) -> Any:
    return SimpleNamespace(db_path=db)


# --- registration -----------------------------------------------------------


def test_tools_only_on_oauth_instance() -> None:
    from fastmcp import FastMCP

    from magickit.mcp.tools import decision_inbox

    async def names(mcp: Any) -> set[str]:
        return {t.name for t in await mcp.list_tools()} if hasattr(mcp, "list_tools") else set(
            (await mcp.get_tools()).keys()
        )

    import asyncio

    loop = FastMCP(name="loop")
    decision_inbox.register_tools(loop, SimpleNamespace(), allow_read=False)
    oauth = FastMCP(name="oauth")
    decision_inbox.register_tools(oauth, SimpleNamespace(), allow_read=True)
    assert not ({"decision_inbox_list", "decision_card_get"} & asyncio.run(names(loop)))
    assert {"decision_inbox_list", "decision_card_get"} <= asyncio.run(names(oauth))


# --- list -------------------------------------------------------------------


async def test_list_fresh_card_without_dashboard_only_fields(db: str) -> None:
    await _put_material(db, "T-a", "msg-10")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    out = await api.inbox_list(_settings(db), adapter)
    assert out["ok"] and not out["partial"]
    (item,) = out["items"]
    assert item["key"] == f"decision:{P}:T-a"
    assert item["head_msg_id"] == "msg-10"
    assert item["card_ref"] == f"/dashboard/decisions/{P}/T-a"
    assert item["material_state"] == "fresh"
    # v8: no material saved-at time, no fingerprint, no lane / changed.
    assert item["since"] is None and item["since_meaning"] is None
    for gone in ("lane", "changed", "fingerprint", "moved_at"):
        assert gone not in item
    assert item["note"] == "Which one?"


async def test_parked_card_since_is_the_threads_last_msg_time(db: str) -> None:
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    adapter = FakeAdapter({"T-p": _thread("T-p", "msg-5")}, {"T-p": _parked_msg("msg-5")})
    (item,) = (await api.inbox_list(_settings(db), adapter))["items"]
    assert item["material_state"] == "absent"
    # The same value chatroom_get_thread / list_threads return for the thread.
    assert item["since"] == adapter.threads["T-p"]["last_activity_at"]
    assert item["since_meaning"] == api.SINCE_THREAD_LAST_MSG_AT


async def test_human_task_line_is_returned(db: str) -> None:
    await _put_parked(db, [("T-h", "msg-3", "operator_work")])
    body = "need hands\nHUMAN-TASK: restart the box\nTIER-C-CHECK: none\nNEXT: human"
    adapter = FakeAdapter({"T-h": _thread("T-h", "msg-3")}, {"T-h": _parked_msg("msg-3", body)})
    (item,) = (await api.inbox_list(_settings(db), adapter, type_="human_task"))["items"]
    assert item["inbox_type"] == "human_task"
    assert item["human_task"] == "restart the box"


async def test_stale_material_never_leaks_into_list_or_detail(db: str, registered: None) -> None:
    await _put_material(
        db, "T-s", "msg-1", question=f"old {STALE_MARK}", unknowns=[STALE_MARK],
        options=[{"id": "A", "label": STALE_MARK}],
    )  # fmt: skip
    await _put_parked(db, [("T-s", "msg-2", "decision")])
    adapter = FakeAdapter({"T-s": _thread("T-s", "msg-2")}, {"T-s": _parked_msg("msg-2")})
    listed = await api.inbox_list(_settings(db), adapter)
    (item,) = listed["items"]
    assert item["material_state"] == "stale"
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-s")
    assert detail["material_state"] == "stale"
    assert "choices_display" not in detail and "unknowns" not in detail
    assert STALE_MARK not in json.dumps(listed, ensure_ascii=False)
    assert STALE_MARK not in json.dumps(detail, ensure_ascii=False)


# --- detail -----------------------------------------------------------------


async def test_card_get_refuses_a_thread_not_in_the_inbox(db: str) -> None:
    adapter = FakeAdapter({"T-x": _thread("T-x", "msg-1")}, {"T-x": _parked_msg("msg-1")})
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-x")
    assert out == {
        "ok": False,
        "error_type": "not_in_inbox",
        "message": "this thread is not a card in the current inbox",
    }


async def test_card_get_fresh_fields_and_no_summary(db: str, registered: None) -> None:
    await _put_material(db, "T-a", "msg-10")
    await DecisionSummaryStore(db_path=db).put(
        project=P, thread_id="T-a", head_msg_id="msg-10", payload={"x": "y"}, tier="light",
        model=None,
    )  # fmt: skip
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] and out["material_state"] == "fresh"
    assert out["choices_display"] == [
        {"id": "A", "label": "Do A", "gain": "g", "loss": "l"},
        {"id": "B", "label": "Do B", "gain": "", "loss": ""},
    ]
    assert out["unknowns"] == ["u1"]
    assert out["jev"] == {"should_ask_human": 0.9, "rule": "rule_1", "model_version": "v1"}
    assert [c["name"] for c in out["next_participant_choices"]] == ["Bohr", "Heisenberg"]
    assert out["thread_write_state"] == "open" and out["label_form_possible"] is True
    # v8: a stored summary for the very same head is still not returned.
    assert out["decision_summary"] is None


async def test_card_get_matches_the_dashboard_choices(db: str, registered: None) -> None:
    """Same parts as the dashboard's build_judgement_context: compare on a fresh card."""
    await _put_material(db, "T-a", "msg-10")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    material = await DecisionMaterialStore(db_path=db).get_material(project=P, thread_id="T-a")
    dash = decisions._choice_options_from_material(material)
    assert out["choices_display"] == [
        {k: c[k] for k in ("id", "label", "gain", "loss")} for c in dash
    ]
    assert out["thread_write_state"] == decisions._thread_write_state(adapter.threads["T-a"])


async def _put_hints(db: str, head: str, fp: str) -> None:
    await DecisionNextHintStore(db_path=db).put(
        project=P, thread_id="T-a", head_msg_id=head, material_fp=fp,
        hints={"A": "Heisenberg"}, error=None, tier="light",
    )  # fmt: skip


@pytest.mark.parametrize("which", ["current", "old_head", "other_fp"])
async def test_stored_next_hints_only_for_this_head_and_material(
    db: str, registered: None, which: str
) -> None:
    await _put_material(db, "T-a", "msg-101")
    material = await DecisionMaterialStore(db_path=db).get_material(project=P, thread_id="T-a")
    fp = decision_next.material_fingerprint(material)
    head = "msg-100" if which == "old_head" else "msg-101"
    await _put_hints(db, head, fp if which != "other_fp" else "0" * 32)
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-101")}, {"T-a": _parked_msg("msg-101")})
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    if which == "current":
        assert out["next_by_choice"] == {"A": "Heisenberg"}
        assert out["next_participant_default"] == "Heisenberg"  # recommendation A's hint
    else:
        assert out["next_by_choice"] == {}


# --- read-only --------------------------------------------------------------


def _trace_every_connection(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Trace every SQLite connection opened in this process, not only the module's own.

    ``sqlite3.connect`` itself is wrapped, so a connection opened by an existing store
    (aiosqlite calls ``sqlite3.connect`` too) is traced as well (PR #197 gate Obj-1-11).
    """
    traced: list[str] = []
    real_connect = sqlite3.connect

    def connect(*a: Any, **kw: Any) -> sqlite3.Connection:
        conn = real_connect(*a, **kw)
        conn.set_trace_callback(traced.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return traced


@pytest.fixture
def prismind_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace only the Prismind lookup; ``_participant_choices_registered`` runs for real."""

    async def verdict(name: str, deadline: float) -> str:
        return decisions._LookupVerdict.REGISTERED

    monkeypatch.setattr(decisions, "_lookup_one_with_budget", verdict)


@pytest.mark.parametrize("state", ["rows", "no_tables", "no_file"])
async def test_no_sql_but_select_on_any_path(
    db: str, prismind_registered: None, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    if state == "rows":
        await _put_material(db, "T-a", "msg-10")
        await _put_parked(db, [("T-p", "msg-5", "decision"), ("T-h", "msg-6", "operator_work")])
        material = await DecisionMaterialStore(db_path=db).get_material(project=P, thread_id="T-a")
        await _put_hints(db, "msg-10", decision_next.material_fingerprint(material))
    elif state == "no_tables":
        sqlite3.connect(db).close()
    traced = _trace_every_connection(monkeypatch)
    before = os.path.exists(db) and open(db, "rb").read()
    adapter = FakeAdapter(
        {
            "T-a": _thread("T-a", "msg-10"),
            "T-p": _thread("T-p", "msg-5"),
            "T-h": _thread("T-h", "msg-6"),
        },
        {
            "T-a": _parked_msg("msg-10"),
            "T-p": _parked_msg("msg-5"),
            "T-h": _parked_msg("msg-6", "x\nHUMAN-TASK: y\nTIER-C-CHECK: none\nNEXT: human"),
        },
    )
    await api.inbox_list(_settings(db), adapter)
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
    assert all(s.lstrip().upper().startswith("SELECT") for s in traced), traced
    if state == "rows":
        assert traced
        # The fresh-detail path ran for real, including the hint read.
        assert detail["material_state"] == "fresh"
        assert detail["next_by_choice"] == {"A": "Heisenberg"}
        assert [c["name"] for c in detail["next_participant_choices"]]
    assert (os.path.exists(db) and open(db, "rb").read()) == before
    assert "mark_read" not in adapter.calls


async def test_sql_trace_catches_ddl_on_an_independent_connection(
    db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: the trace sees DDL from a connection this module never opened,
    including an existing store getter's ``CREATE TABLE IF NOT EXISTS`` on an initialised DB."""
    await _put_material(db, "T-a", "msg-10")
    traced = _trace_every_connection(monkeypatch)
    before = open(db, "rb").read()
    await DecisionMaterialStore(db_path=db).get_material(project=P, thread_id="T-a")
    assert open(db, "rb").read() == before  # the bytes do not show it ...
    assert any(not s.lstrip().upper().startswith("SELECT") for s in traced)  # ... the trace does
    traced.clear()
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE IF NOT EXISTS decision_materials (x)")
    conn.close()
    assert any(s.lstrip().upper().startswith("CREATE") for s in traced)


async def test_tools_never_mark_read(db: str, registered: None) -> None:
    await _put_material(db, "T-a", "msg-10")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    await api.inbox_list(_settings(db), adapter)
    await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert "mark_read" not in adapter.calls


async def test_missing_db_file_is_absent_not_partial(db: str) -> None:
    assert api._probe(db) == api.STORE_ABSENT
    assert await api.read_materials(db) == []


@pytest.mark.parametrize("fault", ["permission", "parent_unreadable", "corrupt"])
async def test_unreadable_store_is_null_state_and_partial(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    adapter = FakeAdapter({"T-p": _thread("T-p", "msg-5")}, {"T-p": _parked_msg("msg-5")})
    real_stat = os.stat
    if fault == "corrupt":
        # Parked rows read first from a good copy; then the file turns to garbage.
        snapshot = await api.read_parked_snapshot(db)
        monkeypatch.setattr(api, "read_parked_snapshot", lambda _db: _async(snapshot))
        with open(db, "wb") as f:
            f.write(b"this is not a database" * 100)
    elif fault == "permission":

        def deny(path: Any, *a: Any, **kw: Any) -> Any:
            if str(path) == db:
                raise PermissionError(13, "denied")
            return real_stat(path, *a, **kw)

        monkeypatch.setattr(api.os, "stat", deny)
    else:

        def gone(path: Any, *a: Any, **kw: Any) -> Any:
            if str(path) == db:
                raise FileNotFoundError(2, "no")
            return real_stat(path, *a, **kw)

        def no_list(_p: Any) -> Any:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(api.os, "stat", gone)
        monkeypatch.setattr(api.os, "listdir", no_list)
    out = await api.inbox_list(_settings(db), adapter)
    assert out["partial"] is True
    assert any(n.startswith(api.NOTICE_MATERIALS) for n in out["notices"])
    if fault == "corrupt":
        (item,) = out["items"]  # the card is kept, its material state is unknown
        assert item["material_state"] is None
        detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
        assert detail["material_state"] is None and detail["partial"] is True
    assert db not in json.dumps(out)


async def _async(value: Any) -> Any:
    return value


# --- redaction ----------------------------------------------------------------


async def test_identifier_changed_by_redaction_excludes_the_card(db: str, registered: None) -> None:
    bad = "svc.example.invalid"
    await _put_parked(db, [(bad, "msg-1", "decision"), ("T-ok", "msg-2", "decision")])
    adapter = FakeAdapter(
        {bad: _thread(bad, "msg-1"), "T-ok": _thread("T-ok", "msg-2")},
        {bad: _parked_msg("msg-1"), "T-ok": _parked_msg("msg-2")},
    )
    out = await api.inbox_list(_settings(db), adapter)
    assert [i["thread_id"] for i in out["items"]] == ["T-ok"]
    assert out["partial"] is True
    assert api._notice_ids_excluded(1) in out["notices"]
    assert bad not in json.dumps(out) and "<HOST_" not in json.dumps(out)
    refused = await api.card_get(_settings(db), adapter, project=P, thread_id=bad)
    assert refused["error_type"] == "not_in_inbox"


async def test_identifier_redaction_error_excludes_the_card(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _put_parked(db, [("T-boom", "msg-1", "decision"), ("T-ok", "msg-2", "decision")])
    adapter = FakeAdapter(
        {"T-boom": _thread("T-boom", "msg-1"), "T-ok": _thread("T-ok", "msg-2")},
        {"T-boom": _parked_msg("msg-1"), "T-ok": _parked_msg("msg-2")},
    )
    real = api.redact_result

    def boom(value: Any, **kw: Any) -> Any:
        if isinstance(value, str) and "T-boom" in value:
            raise api.RedactionError("x")
        return real(value, **kw)

    monkeypatch.setattr(api, "redact_result", boom)
    out = await api.inbox_list(_settings(db), adapter)
    assert [i["thread_id"] for i in out["items"]] == ["T-ok"]
    assert out["partial"] is True and out["notices"] == [api._notice_ids_excluded(1)]
    assert "T-boom" not in json.dumps(out)
    refused = await api.card_get(_settings(db), adapter, project=P, thread_id="T-boom")
    assert refused["error_type"] == "not_in_inbox" and "T-boom" not in json.dumps(refused)


async def test_display_redaction_error_drops_only_display_fields(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _put_material(db, "T-a", "msg-10")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    real = api.redact_result

    def boom(value: Any, **kw: Any) -> Any:
        if isinstance(value, dict):
            raise api.RedactionError("x")
        return real(value, **kw)

    monkeypatch.setattr(api, "redact_result", boom)
    out = await api.inbox_list(_settings(db), adapter)
    (item,) = out["items"]
    assert item["title"] is None and item["note"] is None
    assert item["thread_id"] == "T-a" and out["partial"] is True
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert "choices_display" not in detail and detail["partial"] is True
    assert "Which one?" not in json.dumps(detail)


async def test_display_strings_are_redacted(db: str, registered: None) -> None:
    await _put_material(db, "T-a", "msg-10", question="look at 192.0.2.10 and svc.example.invalid")
    adapter = FakeAdapter(
        {"T-a": _thread("T-a", "msg-10", title="deploy to box.corp.internal")},
        {"T-a": _parked_msg("msg-10")},
    )
    (item,) = (await api.inbox_list(_settings(db), adapter))["items"]
    # Numbered per card: the title is walked first.
    assert item["note"] == "look at <IP_1> and <HOST_2>"
    assert item["title"] == "deploy to <HOST_1>"
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert detail["title"] == "deploy to <HOST_1>"


def test_tld_snapshot_resolves_through_importlib_resources() -> None:
    """The copied module reads data/tlds.txt as package data, not as a file path."""
    from importlib import resources

    from magickit.redact import readonly_redact

    text = (resources.files("magickit.redact") / "data" / "tlds.txt").read_text("utf-8")
    assert "com" in text.split()
    assert readonly_redact.redact_result("on svc.example.com now") == "on <HOST_1> now"


# --- PR #197 gate round 1 -------------------------------------------------------


class MovedAdapter(FakeAdapter):
    """The thread lists at one head, then ``get_thread`` answers a newer one."""

    def __init__(self, *a: Any, moved: dict[str, tuple[dict, list[dict]]], **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.moved = moved

    async def get_thread(self, *, project: str, thread_id: str, **kw: Any) -> dict[str, Any]:
        if thread_id in self.moved:
            self.calls.append("get_thread")
            thread, messages = self.moved[thread_id]
            return {"thread": thread, "messages": messages}
        return await super().get_thread(project=project, thread_id=thread_id, **kw)


async def test_card_get_refuses_when_the_head_moved_after_collection(
    db: str, registered: None
) -> None:
    """Obj-1-1: collected at msg-10, fresh material for msg-11 by the time detail reads."""
    await _put_material(db, "T-a", "msg-11", question="NEW-QUESTION")
    await _put_parked(db, [("T-a", "msg-10", "decision")])
    adapter = MovedAdapter(
        {"T-a": _thread("T-a", "msg-10")},
        {"T-a": _parked_msg("msg-10")},
        moved={"T-a": (_thread("T-a", "msg-11"), _parked_msg("msg-11"))},
    )
    # The list sees msg-10 (stale material), detail sees msg-11 (fresh material).
    (item,) = (await api.inbox_list(_settings(db), adapter))["items"]
    assert item["head_msg_id"] == "msg-10"
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] is False and out["error_type"] == "head_moved"
    assert "NEW-QUESTION" not in json.dumps(out) and "msg-11" not in json.dumps(out)


async def test_list_does_not_attach_a_newer_human_task(db: str) -> None:
    """Obj-1-2: a task collected at msg-3 never shows msg-4's HUMAN-TASK line."""
    await _put_parked(db, [("T-h", "msg-3", "operator_work")])
    newer = [
        *_parked_msg("msg-3", "old\nHUMAN-TASK: old task\nTIER-C-CHECK: none\nNEXT: human"),
        {"msg_id": "msg-4", "author": "Bohr", "body": "HUMAN-TASK: NEWER-TASK\nNEXT: human"},
    ]
    adapter = MovedAdapter(
        {"T-h": _thread("T-h", "msg-3")},
        {"T-h": _parked_msg("msg-3")},
        moved={"T-h": (_thread("T-h", "msg-4"), newer)},
    )
    out = await api.inbox_list(_settings(db), adapter, type_="human_task")
    (item,) = out["items"]
    assert item["human_task"] is None
    assert out["partial"] is True
    assert api._notice_human_task_unverified(1) in out["notices"]
    assert "NEWER-TASK" not in json.dumps(out, ensure_ascii=False)


class FailingAdapter(FakeAdapter):
    def __init__(self, *a: Any, how: str, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.how = how

    async def get_thread(self, *, project: str, thread_id: str, **kw: Any) -> dict[str, Any]:
        self.calls.append("get_thread")
        if self.how == "raise":
            raise RuntimeError("boom svc.example.invalid")
        if self.how == "no_messages":
            return {"thread": self.threads[thread_id]}
        return {"error_type": "Unreachable", "error": "down"}


@pytest.mark.parametrize("how", ["raise", "error_envelope", "no_messages"])
async def test_unreadable_human_task_is_partial_not_silent(db: str, how: str) -> None:
    """Obj-1-3: a failed read is counted and marks the list partial; it never aborts it."""
    await _put_parked(db, [("T-h", "msg-3", "operator_work"), ("T-d", "msg-4", "decision")])
    adapter = FailingAdapter(
        {"T-h": _thread("T-h", "msg-3"), "T-d": _thread("T-d", "msg-4")},
        {"T-h": _parked_msg("msg-3"), "T-d": _parked_msg("msg-4")},
        how=how,
    )
    out = await api.inbox_list(_settings(db), adapter)
    assert out["ok"] is True
    assert sorted(i["thread_id"] for i in out["items"]) == ["T-d", "T-h"]
    assert out["partial"] is True
    assert out["notices"] == [api._notice_human_task_unverified(1)]
    assert "svc.example.invalid" not in json.dumps(out)


async def test_human_task_reads_run_concurrently(db: str) -> None:
    """Obj-1-15: the per-card reads overlap (bounded), instead of one round trip each."""
    import asyncio

    tids = [f"T-h{i}" for i in range(6)]
    await _put_parked(db, [(t, "msg-1", "operator_work") for t in tids])
    adapter = FakeAdapter(
        {t: _thread(t, "msg-1") for t in tids}, {t: _parked_msg("msg-1") for t in tids}
    )
    active = 0
    peak = 0
    real = adapter.get_thread

    async def slow(**kw: Any) -> dict[str, Any]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return await real(**kw)

    adapter.get_thread = slow  # type: ignore[method-assign]
    out = await api.inbox_list(_settings(db), adapter, type_="human_task")
    assert len(out["items"]) == 6 and out["partial"] is False
    assert 1 < peak <= api._HUMAN_TASK_READS


async def test_unreadable_hint_store_keeps_the_card(db: str, registered: None) -> None:
    """Obj-1-4: a malformed hints table does not abort an otherwise readable detail."""
    await _put_material(db, "T-a", "msg-10")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE decision_next_hints (project TEXT, head_msg_id TEXT)")
    conn.commit()
    conn.close()
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] is True and out["material_state"] == "fresh"
    assert out["choices_display"] and out["next_by_choice"] == {}
    assert "next_participant_default" in out
    assert out["partial"] is True
    assert any(n.startswith(api.NOTICE_HINTS + ":") for n in out["notices"])


async def test_incomplete_inbox_does_not_claim_non_membership(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Obj-1-5: a card known only to an unreadable material store is not 'not in inbox'."""
    await _put_material(db, "T-a", "msg-10")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})

    async def unreadable(_db: str) -> Any:
        raise api.StoreUnreadable("database_error")

    monkeypatch.setattr(api, "_read_materials_with_state", unreadable)
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] is False and out["error_type"] == "membership_unavailable"
    assert "choices_display" not in out


async def test_parked_snapshot_is_one_select_and_matches_the_store(
    db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Obj-1-6: sync metadata and rows come from ONE statement (one SQLite snapshot)."""
    await _put_parked(db, [("T-p", "msg-5", "decision"), ("T-q", "msg-6", "operator_work")])
    async with aiosqlite.connect(db) as conn:  # a project synced with an empty set
        await conn.execute(
            "INSERT INTO parked_index_sync VALUES ('other', 1, 'all', ?, 86400, ?, 0)", (NOW, NOW)
        )
        await conn.execute(  # rows without a sync row are dropped, as the store does
            "INSERT INTO parked_index_rows VALUES ('nosync', 'T-z', 'msg-1', 'decision', ?, 0)",
            (NOW,),
        )
        await conn.commit()
    expected = await ParkedIndexStore(db_path=db).read_snapshot()
    traced = _trace_every_connection(monkeypatch)
    got = await api.read_parked_snapshot(db)
    data = [s for s in traced if "parked_index_rows" in s and "sqlite_master" not in s
            and "LIMIT 0" not in s]  # fmt: skip
    assert len(data) == 1 and "parked_index_sync" in data[0]
    assert set(got) == set(expected) == {P, "other"}
    for project in got:
        assert got[project]["rows"] == expected[project]["rows"]
        for k in ("generated_at", "stale_after_seconds", "received_at", "row_count"):
            assert got[project][k] == expected[project][k]


_DEEP = "[" * 100_000 + "]" * 100_000


@pytest.mark.parametrize(
    "raw", [b'"\xff\xfe"', _DEEP, "{not json"], ids=["bad-utf8", "too-deep", "not-json"]
)
def test_malformed_stored_json_degrades_to_none(raw: Any) -> None:
    """Obj-1-10: invalid UTF-8 BLOBs and over-deep nesting are an unavailable field."""
    from magickit.core.decision_next_hints import parse_hints_json

    assert api._json_or_none(raw) is None
    assert parse_hints_json(raw) is None


async def test_malformed_material_row_does_not_abort_detail(db: str, registered: None) -> None:
    await _put_material(db, "T-a", "msg-10")
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE decision_materials SET unknowns_json = ?, jev_json = ?",
        (b'"\xff\xfe"', "[" * 100_000 + "]" * 100_000),
    )
    conn.commit()
    conn.close()
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] is True
    assert out["unknowns"] == [] and out["jev"] is None


def test_built_wheel_ships_the_tld_snapshot_and_imports(tmp_path: Any) -> None:
    """Obj-1-12: build the wheel, install it alone into a target dir, and import from there.

    ``magickit.redact.readonly_redact`` loads ``data/tlds.txt`` at import, and
    ``magickit.mcp_server`` imports it; a wheel missing the file would break both.
    """
    import shutil
    import subprocess
    import sys
    import zipfile
    from pathlib import Path

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH (the gate runs under uv, so it is there)")
    root = Path(__file__).resolve().parents[2]
    dist = tmp_path / "dist"
    subprocess.run([uv, "build", "--wheel", "-o", str(dist), str(root)], check=True,
                   capture_output=True)  # fmt: skip
    (wheel,) = dist.glob("*.whl")
    with zipfile.ZipFile(wheel) as z:
        assert "magickit/redact/data/tlds.txt" in z.namelist()
    target = tmp_path / "site"
    subprocess.run(
        [uv, "pip", "install", "--no-deps", "--python", sys.executable, "--target", str(target),
         str(wheel)],
        check=True, capture_output=True,
    )  # fmt: skip
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import magickit.redact.readonly_redact as r, magickit.mcp_server as m;"
        "import magickit.mcp.tools.decision_inbox as t, magickit.web.decision_inbox_api as a;"
        "from pathlib import Path;"
        "assert all(Path(x.__file__).is_relative_to(sys.argv[1]) for x in (r, m, t, a));"
        "print(r.redact_result('on svc.example.com now'))"
    )
    # The module-level server needs OAuth env to build its provider; the import itself
    # is what is checked here, so boot it the unauthenticated way.
    env = {**os.environ, "MAGICKIT_AUTH_DISABLED": "1"}
    out = subprocess.run(
        [sys.executable, "-c", probe, str(target)], check=True, capture_output=True, text=True,
        cwd=tmp_path, env=env,
    )  # fmt: skip
    assert out.stdout.strip().splitlines()[-1] == "on <HOST_1> now"  # logs also go to stdout


# --- PR #197 gate round 2 -------------------------------------------------------


async def test_card_get_refuses_when_material_changed_after_collection(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Obj-2-1: a parked card collected without material; material saved for the SAME
    head before detail reads it. Detail never pairs the old classification and a
    thread-time ``since`` with the new material."""
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    adapter = FakeAdapter({"T-p": _thread("T-p", "msg-5")}, {"T-p": _parked_msg("msg-5")})
    real_read = api.read_material

    async def saved_meanwhile(db_path: str, project: str, thread_id: str) -> Any:
        await _put_material(db, "T-p", "msg-5", question="SAVED-LATER")
        return await real_read(db_path, project, thread_id)

    monkeypatch.setattr(api, "read_material", saved_meanwhile)
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
    assert out["ok"] is False and out["error_type"] == "material_changed"
    assert "SAVED-LATER" not in json.dumps(out) and "since" not in out


async def test_card_get_refuses_when_material_resaved_under_the_same_head(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Obj-2-1: material re-saved (A → B) under an unchanged head between collect and detail."""
    await _put_material(db, "T-a", "msg-10", question="OLD")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    real_read = api.read_material

    async def resaved(db_path: str, project: str, thread_id: str) -> Any:
        await _put_material(db, "T-a", "msg-10", question="NEW")
        return await real_read(db_path, project, thread_id)

    monkeypatch.setattr(api, "read_material", resaved)
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] is False and out["error_type"] == "material_changed"


async def test_no_since_when_material_is_unknown(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Obj-2-2: material store unreadable → neither timestamp field, list or detail,
    and detail does not read material the collection could not see."""
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    await _put_material(db, "T-p", "msg-5", question="UNSEEN")
    adapter = FakeAdapter({"T-p": _thread("T-p", "msg-5")}, {"T-p": _parked_msg("msg-5")})

    async def unreadable(_db: str) -> Any:
        raise api.StoreUnreadable("database_error")

    monkeypatch.setattr(api, "_read_materials_with_state", unreadable)
    out = await api.inbox_list(_settings(db), adapter)
    (item,) = out["items"]
    assert item["material_state"] is None
    assert item["since"] is None and item["since_meaning"] is None
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
    assert detail["ok"] is True and detail["material_state"] is None
    assert detail["since"] is None and detail["since_meaning"] is None
    assert "UNSEEN" not in json.dumps(detail) and "choices_display" not in detail


class ParkedLookupFails(FakeAdapter):
    """No material project; the parked-only project's thread list fails."""

    async def list_threads(self, *, project: str, limit: int = 500) -> dict[str, Any]:
        self.calls.append("list_threads")
        return {"error_type": "Unreachable", "error": "down"}


async def test_parked_only_project_lookup_failure_is_partial(db: str) -> None:
    """Obj-2-3: the parked-thread lookup failing marks the inbox partial, so detail
    answers ``membership_unavailable`` instead of a definite ``not_in_inbox``."""
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    adapter = ParkedLookupFails({"T-p": _thread("T-p", "msg-5")}, {"T-p": _parked_msg("msg-5")})
    out = await api.inbox_list(_settings(db), adapter)
    assert out["partial"] is True
    assert api.NOTICE_CONCLAIR_PARKED in out["notices"]
    other = await api.card_get(_settings(db), adapter, project=P, thread_id="T-other")
    assert other["error_type"] == "membership_unavailable"


class EnvelopeAdapter(FakeAdapter):
    def __init__(self, *a: Any, envelope: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.envelope = envelope

    async def get_thread(self, *, project: str, thread_id: str, **_kw: Any) -> Any:
        self.calls.append("get_thread")
        return self.envelope


@pytest.mark.parametrize(
    "envelope",
    [
        {"thread": {"last_msg_id": "msg-3"}, "messages": {"items": []}},
        {"thread": {"last_msg_id": "msg-3"}, "messages": 7},
        {"thread": "msg-3", "messages": [{"msg_id": "msg-3"}]},
        {"thread": {"last_msg_id": "msg-3"}, "messages": ["msg-3"]},
        {"thread": {"last_msg_id": "msg-3"}, "messages": [{}]},
        {"thread": {"last_msg_id": "msg-3"}, "messages": [{"msg_id": ""}]},
        {"thread": {"last_msg_id": "msg-3"}, "messages": [{"msg_id": 3}]},
        {"thread": {}, "messages": [{"msg_id": "msg-3"}]},
        {"thread": {"last_msg_id": None}, "messages": [{"msg_id": "msg-3"}]},
        {"thread": {"last_msg_id": ""}, "messages": [{"msg_id": "msg-3"}]},
        {"thread": {"last_msg_id": 3}, "messages": [{"msg_id": "msg-3"}]},
        {"thread": {"last_msg_id": "msg-3"}, "messages": [None, {"msg_id": "msg-3"}]},
        {"thread": {"last_msg_id": "msg-3"}, "messages": [{"msg_id": "msg-2"}]},
        {"thread": {"last_msg_id": "msg-4"}, "messages": [{"msg_id": "msg-3"}]},
    ],
    ids=[
        "messages-mapping",
        "messages-int",
        "thread-str",
        "last-not-mapping",
        "last-msg-id-missing",
        "last-msg-id-empty",
        "last-msg-id-not-str",
        "thread-head-missing",
        "thread-head-null",
        "thread-head-empty",
        "thread-head-not-str",
        "nonterminal-not-mapping",
        "terminal-behind-thread-head",
        "thread-head-ahead-of-terminal",
    ],
)
async def test_malformed_thread_envelope_is_unreadable(db: str, envelope: Any) -> None:
    """Obj-2-4: one validator for list and detail; a malformed envelope never aborts.

    Obj-3-1: a head that cannot be established (missing / empty / non-string
    ``last_msg_id`` or terminal ``msg_id``) is ``thread_unreadable``, never
    ``head_moved``."""
    await _put_parked(db, [("T-h", "msg-3", "operator_work")])
    adapter = EnvelopeAdapter(
        {"T-h": _thread("T-h", "msg-3")}, {"T-h": _parked_msg("msg-3")}, envelope=envelope
    )
    out = await api.inbox_list(_settings(db), adapter)
    assert out["ok"] is True and out["partial"] is True
    assert out["notices"] == [api._notice_human_task_unverified(1)]
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-h")
    assert detail == {
        "ok": False,
        "error_type": "thread_unreadable",
        "message": "the thread could not be read",
    }


@pytest.mark.parametrize("missing", ["project", "thread_id"])
async def test_parked_snapshot_that_cannot_be_rebuilt_is_unreadable(
    db: str, missing: str
) -> None:
    """Obj-2-5: a sync row declaring 2 rows with a rows table lacking an identity
    column is unreadable (and the inbox partial), not an empty snapshot."""
    async with aiosqlite.connect(db) as conn:
        await ParkedIndexStore(db_path=db)._create_tables(conn)
        await conn.execute("DROP TABLE parked_index_rows")
        cols = [c for c in ("project", "thread_id", "head_msg_id", "lane") if c != missing]
        await conn.execute(f"CREATE TABLE parked_index_rows ({', '.join(cols)})")
        await conn.execute(
            "INSERT INTO parked_index_sync VALUES (?, 1, 'all', ?, 86400, ?, 2)", (P, NOW, NOW)
        )
        await conn.commit()
    with pytest.raises(api.StoreUnreadable):
        await api.read_parked_snapshot(db)
    adapter = FakeAdapter({}, {})
    out = await api.inbox_list(_settings(db), adapter)
    assert out["partial"] is True
    assert any(n.startswith(api.NOTICE_PARKED) for n in out["notices"])
    got = await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
    assert got["error_type"] == "membership_unavailable"


async def test_parked_row_count_mismatch_is_unreadable(db: str) -> None:
    """Obj-2-5: declared row_count must equal the rows rebuilt from the same SELECT."""
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    async with aiosqlite.connect(db) as conn:
        await conn.execute("UPDATE parked_index_sync SET row_count = 2")
        await conn.commit()
    with pytest.raises(api.StoreUnreadable) as e:
        await api.read_parked_snapshot(db)
    assert e.value.kind == "row_count_mismatch"


def test_production_unauthenticated_server_has_no_decision_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Obj-2-6: the production ``create_mcp_server()`` decides registration itself.

    Built with auth disabled (the loop instance) neither tool exists; built with
    auth on, both do. The test does not pass ``allow_read`` itself.
    """
    import asyncio
    import importlib
    import sys
    from unittest.mock import patch

    from magickit import config

    monkeypatch.setenv("MAGICKIT_AUTH_DISABLED", "1")
    monkeypatch.delenv("GITHUB_MCP_PAT", raising=False)
    config.get_settings.cache_clear()
    # Obj-3-2: reimport under this env, then put back the original module object
    # (sys.modules entry and the ``magickit`` package attribute) so later tests see
    # the same module whatever the order.
    import magickit

    _absent = object()
    saved_module = sys.modules.get("magickit.mcp_server", _absent)
    saved_attr = getattr(magickit, "mcp_server", _absent)
    sys.modules.pop("magickit.mcp_server", None)
    tools = {"decision_inbox_list", "decision_card_get"}
    try:
        mcp_server = importlib.import_module("magickit.mcp_server")
        for disabled in (True, False):
            with patch.object(mcp_server, "auth_disabled", return_value=disabled), \
                    patch.object(mcp_server, "_build_auth_provider", return_value=None):
                server = mcp_server.create_mcp_server()
                names = set(asyncio.run(server.get_tools()).keys())
            assert (tools & names) == (set() if disabled else tools), (disabled, names & tools)
    finally:
        if saved_module is _absent:
            sys.modules.pop("magickit.mcp_server", None)
        else:
            sys.modules["magickit.mcp_server"] = saved_module  # type: ignore[assignment]
        if saved_attr is _absent:
            if hasattr(magickit, "mcp_server"):
                delattr(magickit, "mcp_server")
        else:
            magickit.mcp_server = saved_attr  # type: ignore[attr-defined]
        config.get_settings.cache_clear()


# --- PR #197 gate round 6 -------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["svc.example.invalid", "192.0.2.10", "2026-12-18 svc.example.invalid", "2026-13-45T99:99:99Z"],
    ids=["hostname", "address", "timestamp-prefix", "not-a-date"],
)
async def test_since_withheld_unless_timestamp(db: str, registered: None, value: str) -> None:
    """Obj-6-1: ``since`` is returned only for a well-formed timestamp, on both paths."""
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    thread = _thread("T-p", "msg-5")
    thread["last_activity_at"] = value
    adapter = FakeAdapter({"T-p": thread}, {"T-p": _parked_msg("msg-5")})
    out = await api.inbox_list(_settings(db), adapter)
    (item,) = out["items"]
    assert item["since"] is None and item["since_meaning"] is None
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
    assert detail["ok"] is True
    assert detail["since"] is None and detail["since_meaning"] is None
    assert value not in json.dumps(out) and value not in json.dumps(detail)


async def test_since_kept_for_a_timestamp(db: str, registered: None) -> None:
    """Obj-6-1 control: a well-formed timestamp still comes through on both paths."""
    await _put_parked(db, [("T-p", "msg-5", "decision")])
    adapter = FakeAdapter({"T-p": _thread("T-p", "msg-5")}, {"T-p": _parked_msg("msg-5")})
    out = await api.inbox_list(_settings(db), adapter)
    (item,) = out["items"]
    assert item["since"] == "2026-12-18T10:00:00Z"
    detail = await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
    assert detail["since"] == "2026-12-18T10:00:00Z"


async def test_card_get_refuses_when_only_detail_columns_changed(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Obj-6-3: only ``options_json`` changes under the same head, every list column
    (``stored_at`` included) kept; detail refuses instead of returning the new choices."""
    await _put_material(db, "T-a", "msg-10")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    real_read = api.read_material
    replaced = json.dumps([{"id": "opt-x", "label": "REPLACED-CHOICE"}])

    async def options_only(db_path: str, project: str, thread_id: str) -> Any:
        conn = sqlite3.connect(db)
        conn.execute("UPDATE decision_materials SET options_json = ?", (replaced,))
        conn.commit()
        conn.close()
        return await real_read(db_path, project, thread_id)

    monkeypatch.setattr(api, "read_material", options_only)
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] is False and out["error_type"] == "material_changed"
    assert "REPLACED-CHOICE" not in json.dumps(out)


async def test_card_get_unchanged_material_is_served(db: str, registered: None) -> None:
    """Obj-6-3 control: an unchanged material (detail columns included) is not refused."""
    await _put_material(db, "T-a", "msg-10")
    adapter = FakeAdapter({"T-a": _thread("T-a", "msg-10")}, {"T-a": _parked_msg("msg-10")})
    out = await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    assert out["ok"] is True and out["material_state"] == "fresh"
