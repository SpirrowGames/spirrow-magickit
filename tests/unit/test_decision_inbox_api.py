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


@pytest.mark.parametrize("state", ["rows", "no_tables", "no_file"])
async def test_no_sql_but_select_on_any_path(
    db: str, registered: None, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    if state == "rows":
        await _put_material(db, "T-a", "msg-10")
        await _put_parked(db, [("T-p", "msg-5", "decision")])
        await _put_hints(db, "msg-10", "x")
    elif state == "no_tables":
        sqlite3.connect(db).close()
    traced: list[str] = []
    monkeypatch.setattr(api, "_ON_CONNECT", lambda c: c.set_trace_callback(traced.append))
    before = os.path.exists(db) and open(db, "rb").read()
    adapter = FakeAdapter(
        {"T-a": _thread("T-a", "msg-10"), "T-p": _thread("T-p", "msg-5")},
        {"T-a": _parked_msg("msg-10"), "T-p": _parked_msg("msg-5")},
    )
    await api.inbox_list(_settings(db), adapter)
    await api.card_get(_settings(db), adapter, project=P, thread_id="T-a")
    await api.card_get(_settings(db), adapter, project=P, thread_id="T-p")
    assert all(s.lstrip().upper().startswith("SELECT") for s in traced), traced
    if state == "rows":
        assert traced
    assert (os.path.exists(db) and open(db, "rb").read()) == before
    assert "mark_read" not in adapter.calls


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
