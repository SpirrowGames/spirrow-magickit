"""Stage C1: the ownership record store and its HTTP intake.

Thread spirrow-magickit/T-pr-page-ownership-command-not-wired (design (c⁶)
msg-3483, go msg-3484; the C1 test list is msg-3439 / msg-3441 / msg-3443 /
msg-3479).

What is pinned here:

- a newer ``read_at`` replaces a record for the same key (``unread`` →
  ``none`` / ``evidence``); an equal or older one is kept out;
- a complete snapshot restores records that were lost, never overwrites a
  record whose ``read_at`` is newer, and is refused whole when its
  generation is not newer or when it carries a record read before the scan;
- applying a snapshot and moving the success time happen in one
  transaction;
- the material PUT and the ownership records do not erase each other;
- the shared send/receive examples survive the HTTP intake and the store;
- the diagnostic counts missing and ``unread`` separately, and refuses to
  count at all when the open-thread set could not be read whole;
- ``GET /v1/ownership/projects`` counts projects with the same reader as
  C1, refuses a listing with any bad element (503, no list), answers an
  empty listing with 200, and never touches the store (thread
  spirrow-magickit/T-ownership-projects-route msg-4044).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from magickit.config import Settings
from magickit.core import ownership_records as core
from magickit.core.decision_materials import DecisionMaterialStore
from magickit.core.ownership_records import OwnershipRecordStore, SnapshotRejected
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import ownership_records as web

EXAMPLES = json.loads(
    (Path(__file__).parents[1] / "data" / "ownership_records" / "examples.json").read_text(
        encoding="utf-8"
    )
)["examples"]

P = "spirrow-magickit"
T = "T-x"


def _at(minute: int, second: int = 0) -> str:
    value = datetime(2026, 12, 21, 12, minute, second, tzinfo=timezone.utc)
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _rec(msg_id: str, state: str, read_at: str, *, thread_id: str = T, evidence=None) -> dict[str, Any]:
    if evidence is None:
        evidence = (
            [{"pr": "SpirrowGames/spirrow-magickit#1", "route": "confirmed", "evidence_head": None}]
            if state == "evidence"
            else []
        )
    return {"thread_id": thread_id, "msg_id": msg_id, "state": state, "read_at": read_at, "evidence": evidence}


def _snap_rec(project: str, msg_id: str, state: str, read_at: str, *, thread_id: str = T) -> dict[str, Any]:
    return {"project": project, **_rec(msg_id, state, read_at, thread_id=thread_id)}


async def _one(store: OwnershipRecordStore, msg_id: str, *, project: str = P, thread_id: str = T):
    found = await store.get_records([(project, thread_id, msg_id)])
    return found.get((project, thread_id, msg_id))


@pytest.fixture
def store(temp_db_path, monkeypatch) -> OwnershipRecordStore:
    s = OwnershipRecordStore(db_path=temp_db_path)
    monkeypatch.setattr(web, "_get_ownership_store", lambda: s)
    return s


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


async def _request(method: str, path: str, body: Any = None) -> httpx.Response:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        if method == "GET":
            return await client.get(path)
        return await client.put(path, json=body)


# --- per-record read_at rule -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("later_state", ["none", "evidence"])
async def test_a_newer_read_replaces_an_unread_record(store, later_state):
    assert await store.put_record(P, _rec("msg-100", "unread", _at(0))) == "stored"
    assert await store.put_record(P, _rec("msg-100", later_state, _at(1))) == "replaced"
    assert (await _one(store, "msg-100"))["state"] == later_state


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [0, -1], ids=["same-read_at", "older-read_at"])
async def test_an_older_or_equal_read_is_kept_out(store, offset):
    await store.put_record(P, _rec("msg-100", "evidence", _at(5)))
    assert await store.put_record(P, _rec("msg-100", "unread", _at(5 + offset))) == "kept"
    rec = await _one(store, "msg-100")
    assert rec["state"] == "evidence"
    assert rec["read_at"] == _at(5)


@pytest.mark.asyncio
async def test_records_of_different_messages_arriving_out_of_order_are_both_found(store):
    """msg-3439: 101 arriving before 100 does not hide 101 from a last_msg_id=101 lookup."""
    await store.put_record(P, _rec("msg-101", "none", _at(2)))
    await store.put_record(P, _rec("msg-100", "evidence", _at(1)))
    assert (await _one(store, "msg-101"))["state"] == "none"
    assert (await _one(store, "msg-100"))["state"] == "evidence"


# --- snapshot -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_snapshot_restores_records_that_were_lost(temp_db_path, tmp_path):
    """A fresh database (the restored-from-backup case) is filled by the next complete scan."""
    fresh = OwnershipRecordStore(db_path=str(tmp_path / "restored.db"))
    assert await _one(fresh, "msg-100") is None
    result = await fresh.apply_snapshot(
        _at(10), [_snap_rec(P, "msg-100", "evidence", _at(10, 1))]
    )
    assert result["stored"] == 1
    assert (await _one(fresh, "msg-100"))["state"] == "evidence"
    assert (await fresh.last_scan())["scan_started_at"] == _at(10)


@pytest.mark.asyncio
async def test_a_snapshot_does_not_overwrite_a_record_read_after_it(store):
    """Obj-7-2: the routing PUT read msg-100 at 12:01; the scan read it at 12:00:30."""
    await store.put_record(P, _rec("msg-100", "evidence", _at(1)))
    result = await store.apply_snapshot(_at(0), [_snap_rec(P, "msg-100", "none", _at(0, 30))])
    assert result["kept"] == 1
    rec = await _one(store, "msg-100")
    assert rec["state"] == "evidence"
    assert rec["read_at"] == _at(1)
    # The generation still moves: the scan was complete, only that one record was older.
    assert (await store.last_scan())["scan_started_at"] == _at(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("second_scan", [-1, 0], ids=["older-generation", "same-generation"])
async def test_a_stale_snapshot_is_refused_whole(store, second_scan):
    await store.apply_snapshot(_at(15), [_snap_rec(P, "msg-100", "evidence", _at(15, 1))])
    with pytest.raises(SnapshotRejected) as exc:
        await store.apply_snapshot(
            _at(15 + second_scan),
            [
                _snap_rec(P, "msg-100", "none", _at(16)),
                _snap_rec(P, "msg-200", "none", _at(16), thread_id="T-new"),
            ],
        )
    assert exc.value.reason == "stale_generation"
    assert (await store.last_scan())["scan_started_at"] == _at(15)
    assert (await _one(store, "msg-100"))["state"] == "evidence"
    assert await _one(store, "msg-200", thread_id="T-new") is None


@pytest.mark.asyncio
async def test_a_snapshot_with_a_record_read_before_the_scan_is_refused_whole(store):
    """msg-3479 Obj-8-1: a reused (older) judgement cannot move the success time."""
    with pytest.raises(SnapshotRejected) as exc:
        await store.apply_snapshot(
            _at(15),
            [
                _snap_rec(P, "msg-100", "none", _at(15, 5)),
                _snap_rec(P, "msg-200", "none", _at(14, 59), thread_id="T-old"),
            ],
        )
    assert exc.value.reason == "record_read_before_scan"
    assert await store.last_scan() is None
    assert await _one(store, "msg-100") is None


@pytest.mark.asyncio
async def test_records_and_success_time_roll_back_together(store, monkeypatch):
    """A failure in the middle of a snapshot leaves neither its records nor its generation."""
    await store.apply_snapshot(_at(0), [_snap_rec(P, "msg-1", "none", _at(0, 1))])
    real = OwnershipRecordStore._upsert_newer
    calls = {"n": 0}

    async def flaky(self, conn, project, record, stored_at):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk went away")
        return await real(self, conn, project, record, stored_at)

    monkeypatch.setattr(OwnershipRecordStore, "_upsert_newer", flaky)
    with pytest.raises(RuntimeError):
        await store.apply_snapshot(
            _at(15),
            [
                _snap_rec(P, "msg-100", "evidence", _at(15, 1)),
                _snap_rec(P, "msg-200", "none", _at(15, 1), thread_id="T-2"),
            ],
        )
    monkeypatch.setattr(OwnershipRecordStore, "_upsert_newer", real)
    assert (await store.last_scan())["scan_started_at"] == _at(0)
    assert await _one(store, "msg-100") is None


# --- coexistence with decision materials --------------------------------------


@pytest.mark.asyncio
async def test_material_put_and_ownership_records_do_not_erase_each_other(temp_db_path):
    materials = DecisionMaterialStore(db_path=temp_db_path)
    records = OwnershipRecordStore(db_path=temp_db_path)

    async def put_material(head: str) -> None:
        await materials.put_material(
            project=P, thread_id=T, head_msg_id=head, signature=None, question="q?",
            options=None, recommendation=None, recommendation_reason=None, unknowns=None,
        )

    await put_material("msg-100")
    await records.put_record(P, _rec("msg-100", "evidence", _at(1)))
    await put_material("msg-101")
    await records.apply_snapshot(_at(2), [_snap_rec(P, "msg-101", "none", _at(2, 1))])

    assert (await materials.get_material(project=P, thread_id=T))["head_msg_id"] == "msg-101"
    assert (await _one(records, "msg-100"))["state"] == "evidence"
    assert (await _one(records, "msg-101"))["state"] == "none"


# --- HTTP intake --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("example", EXAMPLES, ids=[e["name"] for e in EXAMPLES])
async def test_shared_examples_round_trip_through_the_intake(store, example):
    path = f"/v1/ownership/{example['project']}/{example['thread_id']}/{example['msg_id']}"
    response = await _request("PUT", path, example["body"])
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "stored"
    rec = await _one(store, example["msg_id"], project=example["project"], thread_id=example["thread_id"])
    assert rec["state"] == example["body"]["state"]
    assert rec["read_at"] == example["body"]["read_at"]
    assert rec["evidence"] == example["body"]["evidence"]


@pytest.mark.asyncio
async def test_shared_examples_round_trip_as_one_snapshot(store):
    scan = min(e["body"]["read_at"] for e in EXAMPLES)
    body = {
        "schema": 1,
        "scan_started_at": scan,
        "records": [
            {"project": e["project"], "thread_id": e["thread_id"], "msg_id": e["msg_id"], **e["body"]}
            for e in EXAMPLES
        ],
    }
    response = await _request("PUT", "/v1/ownership/snapshot", body)
    assert response.status_code == 200, response.text
    assert response.json()["stored"] == len(EXAMPLES)
    for e in EXAMPLES:
        rec = await _one(store, e["msg_id"], project=e["project"], thread_id=e["thread_id"])
        assert rec["evidence"] == e["body"]["evidence"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"state": "maybe", "read_at": _at(1), "evidence": []},
        {"state": "none", "read_at": "2026-12-21T12:00:00", "evidence": []},
        {"state": "none", "read_at": _at(1)},
        {"state": "evidence", "read_at": _at(1), "evidence": []},
        {"state": "none", "read_at": _at(1),
         "evidence": [{"pr": "o/r#1", "route": "confirmed", "evidence_head": None}]},
        {"state": "evidence", "read_at": _at(1),
         "evidence": [{"pr": "o/r#1", "route": "owned", "evidence_head": None}]},
        {"state": "evidence", "read_at": _at(1),
         "evidence": [{"pr": "o/r#1", "route": [], "evidence_head": None}]},
        {"state": "evidence", "read_at": _at(1),
         "evidence": [{"pr": "o/r#1", "route": {}, "evidence_head": None}]},
        {"state": "none", "read_at": "2026-12-21X12:00:00Z", "evidence": []},
        {"state": "none", "read_at": "2026-12-21T12:00:00.1234567Z", "evidence": []},
        {"state": "evidence", "read_at": _at(1),
         "evidence": [{"pr": "o/r", "route": "confirmed", "evidence_head": None}]},
        {"state": "evidence", "read_at": _at(1),
         "evidence": [{"pr": "o/r#1", "route": "confirmed"}]},
        {"state": "evidence", "read_at": _at(1),
         "evidence": [{"pr": "o/r#1", "route": "confirmed", "evidence_head": "xyz"}]},
    ],
    ids=["bad-state", "no-Z", "no-evidence", "evidence-empty", "none-with-evidence",
         "bad-route", "route-array", "route-object", "separator-X", "seven-fraction-digits",
         "bad-slug", "head-missing", "head-not-hex"],
)
async def test_a_malformed_record_is_400_and_stores_nothing(store, body):
    response = await _request("PUT", f"/v1/ownership/{P}/{T}/msg-1", body)
    assert response.status_code == 400, response.text
    assert await _one(store, "msg-1") is None


@pytest.mark.asyncio
async def test_an_older_record_put_is_200_kept(store):
    await store.put_record(P, _rec("msg-1", "evidence", _at(5)))
    response = await _request(
        "PUT", f"/v1/ownership/{P}/{T}/msg-1", {"state": "none", "read_at": _at(4), "evidence": []}
    )
    assert response.status_code == 200
    assert response.json()["outcome"] == "kept"


@pytest.mark.asyncio
async def test_snapshot_refusals_are_409_and_store_nothing(store):
    stale = {
        "schema": 1,
        "scan_started_at": _at(15),
        "records": [{"project": P, **_rec("msg-1", "none", _at(14))}],
    }
    response = await _request("PUT", "/v1/ownership/snapshot", stale)
    assert response.status_code == 409
    assert response.json()["error"] == "record_read_before_scan"
    assert await store.last_scan() is None
    assert await _one(store, "msg-1") is None


@pytest.mark.asyncio
async def test_a_snapshot_with_a_duplicate_key_is_400(store):
    rec = {"project": P, **_rec("msg-1", "none", _at(15, 1))}
    response = await _request(
        "PUT", "/v1/ownership/snapshot",
        {"schema": 1, "scan_started_at": _at(15), "records": [rec, dict(rec)]},
    )
    assert response.status_code == 400
    assert await store.last_scan() is None


def _snapshot(scan_started_at: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schema": 1, "scan_started_at": scan_started_at, "records": records}


@pytest.mark.asyncio
async def test_an_empty_snapshot_over_http_advances_the_generation(store):
    """``records: []`` is a complete scan of zero open threads, not a no-op."""
    response = await _request("PUT", "/v1/ownership/snapshot", _snapshot(_at(10), []))
    assert response.status_code == 200, response.text
    assert response.json()["record_count"] == 0
    assert (await store.last_scan())["scan_started_at"] == _at(10)
    response = await _request("PUT", "/v1/ownership/snapshot", _snapshot(_at(11), []))
    assert response.status_code == 200, response.text
    assert response.json()["previous_scan_started_at"] == _at(10)
    assert (await store.last_scan())["scan_started_at"] == _at(11)


@pytest.mark.asyncio
async def test_a_stale_generation_over_http_is_409_and_changes_nothing(store):
    await store.apply_snapshot(_at(10), [_snap_rec(P, "msg-1", "none", _at(10, 1))])
    response = await _request(
        "PUT", "/v1/ownership/snapshot",
        _snapshot(_at(10), [{"project": P, **_rec("msg-1", "unread", _at(12))}]),
    )
    assert response.status_code == 409
    assert response.json()["error"] == "stale_generation"
    assert (await store.last_scan())["scan_started_at"] == _at(10)
    assert (await _one(store, "msg-1"))["state"] == "none"


@pytest.mark.asyncio
async def test_too_many_records_or_evidence_entries_are_400(store, monkeypatch):
    monkeypatch.setattr(web, "SNAPSHOT_MAX_RECORDS", 2)
    monkeypatch.setattr(web, "EVIDENCE_MAX", 1)
    three = [{"project": P, **_rec(f"msg-{i}", "none", _at(10, 1))} for i in range(3)]
    response = await _request("PUT", "/v1/ownership/snapshot", _snapshot(_at(10), three))
    assert response.status_code == 400
    two_prs = [
        {"pr": "o/r#1", "route": "confirmed", "evidence_head": None},
        {"pr": "o/r#2", "route": "confirmed", "evidence_head": None},
    ]
    rec = {"project": P, **_rec("msg-1", "evidence", _at(10, 1), evidence=two_prs)}
    response = await _request("PUT", "/v1/ownership/snapshot", _snapshot(_at(10), [rec]))
    assert response.status_code == 400
    response = await _request(
        "PUT", f"/v1/ownership/{P}/{T}/msg-1",
        {"state": "evidence", "read_at": _at(10, 1), "evidence": two_prs},
    )
    assert response.status_code == 400
    assert await store.last_scan() is None
    assert await _one(store, "msg-1") is None


@pytest.mark.asyncio
async def test_a_malformed_later_row_leaves_records_and_generation_unchanged(store):
    await store.apply_snapshot(_at(10), [_snap_rec(P, "msg-1", "none", _at(10, 1))])
    good = {"project": P, **_rec("msg-1", "unread", _at(20, 1))}
    bad = {"project": P, **_rec("msg-2", "none", _at(20, 1)), "state": "maybe"}
    response = await _request("PUT", "/v1/ownership/snapshot", _snapshot(_at(20), [good, bad]))
    assert response.status_code == 400
    assert (await store.last_scan())["scan_started_at"] == _at(10)
    assert (await _one(store, "msg-1"))["state"] == "none"
    assert await _one(store, "msg-2") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scan_started_at", ["2026-12-21T12:10:00X", "2026-12-21X12:10:00Z",
                                             "2026-12-21T12:10:00.1234569Z"])
async def test_a_malformed_scan_started_at_is_400(store, scan_started_at):
    response = await _request(
        "PUT", "/v1/ownership/snapshot",
        _snapshot(scan_started_at, [{"project": P, **_rec("msg-1", "none", _at(11))}]),
    )
    assert response.status_code == 400
    assert await store.last_scan() is None


# --- diagnostic -----------------------------------------------------------------


class _FakeAdapter:
    def __init__(self, projects: Any, threads: dict[str, Any]) -> None:
        self._projects = projects
        self._threads = threads
        self.closed = False

    async def list_project_summaries(self) -> Any:
        if isinstance(self._projects, Exception):
            raise self._projects
        return self._projects

    async def list_threads(self, *, project: str, status_filter=None, limit: int = 100, **_: Any) -> Any:
        # Written out, not read from ``web``: narrowing OPEN_STATUSES (e.g.
        # dropping "parked") must fail here, not move the expectation with it.
        assert status_filter == ["active", "awaiting_reply", "parked"]
        assert limit == 1000
        value = self._threads[project]
        if isinstance(value, Exception):
            raise value
        return value

    async def close(self) -> None:
        self.closed = True


def _projects(*names: str) -> dict[str, Any]:
    return {"items": [{"project": n} for n in names]}


def _threads(*pairs: tuple[str, str]) -> dict[str, Any]:
    return {"items": [{"thread_id": t, "last_msg_id": m} for t, m in pairs]}


@pytest.mark.asyncio
async def test_diagnose_counts_missing_and_unread_separately(store):
    await store.put_record(P, _rec("msg-10", "evidence", _at(1), thread_id="T-a"))
    await store.put_record(P, _rec("msg-20", "unread", _at(1), thread_id="T-b"))
    # T-c has a record, but for an older message than its last one.
    await store.put_record(P, _rec("msg-29", "none", _at(1), thread_id="T-c"))
    report = await store.diagnose([(P, "T-a", "msg-10"), (P, "T-b", "msg-20"), (P, "T-c", "msg-30")])
    assert report["open_threads"] == 3
    assert report["missing"] == [f"{P}/T-c"]
    assert report["missing_count"] == 1
    assert report["unread"] == [f"{P}/T-b"]
    assert report["unread_count"] == 1
    assert report["stored_record_count"] == 3


@pytest.mark.asyncio
async def test_diagnostics_endpoint_reads_every_project(store, monkeypatch):
    fake = _FakeAdapter(
        _projects("spirrow-magickit", "spirrow-mindwire"),
        {
            "spirrow-magickit": _threads(("T-a", "msg-10")),
            "spirrow-mindwire": _threads(("T-b", "msg-20")),
        },
    )
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    await store.put_record("spirrow-magickit", _rec("msg-10", "none", _at(1), thread_id="T-a"))
    response = await _request("GET", "/v1/ownership/diagnostics")
    assert response.status_code == 200, response.text
    assert response.json()["missing"] == ["spirrow-mindwire/T-b"]
    assert fake.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "projects,threads",
    [
        ({"error_type": "Unavailable", "error": "down"}, {}),
        (RuntimeError("connect failed"), {}),
        (_projects("a", "b"), {"a": _threads(("T-1", "msg-1")), "b": {"error_type": "X", "error": "y"}}),
        (_projects("a", "b"), {"a": _threads(("T-1", "msg-1")), "b": RuntimeError("timeout")}),
        (_projects("a"), {"a": {"items": [{"thread_id": f"T-{i}", "last_msg_id": "m"} for i in range(1000)]}}),
        (_projects("a"), {"a": {"items": [{"thread_id": "T-1"}]}}),
    ],
    ids=["listing-envelope", "listing-raises", "one-project-envelope", "one-project-raises",
         "limit-reached", "row-without-last_msg_id"],
)
async def test_diagnostics_refuses_to_count_an_incomplete_scope(store, monkeypatch, projects, threads):
    """Counting over part of the projects could report "0 missing" and open C2 too early."""
    fake = _FakeAdapter(projects, threads)
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    response = await _request("GET", "/v1/ownership/diagnostics")
    assert response.status_code == 503
    assert response.json()["error_type"] == "OwnershipScopeIncomplete"
    assert fake.closed


def test_parse_iso_z_compares_as_time_not_text():
    """'...00.5Z' and '...00.500000Z' are the same instant; text order would disagree."""
    assert core.parse_iso_z("2026-12-21T12:00:00.5Z") == core.parse_iso_z("2026-12-21T12:00:00.500000Z")
    assert core.parse_iso_z("2026-12-21T12:00:00+00:00") is None
    assert core.parse_iso_z(None) is None
    assert core.parse_iso_z("2026-12-21T12:00:00Z") - core.parse_iso_z(_at(0)) == timedelta(0)


def test_parse_iso_z_refuses_other_shapes():
    """Only ``YYYY-MM-DDTHH:MM:SS[.f{1,6}]Z``: ``fromisoformat`` alone would take any
    separator, and digits past the sixth would be truncated, so two instants
    (``.1234569`` / ``.1234561``) would compare equal and defeat the strict
    ``read_at`` / generation ordering."""
    for bad in (
        "2026-12-21X12:00:00Z",
        "2026-12-21 12:00:00Z",
        "2026-12-21T12:00:00.1234569Z",
        "2026-12-21T12:00:00.1234561Z",
        "2026-12-21T12:00Z",
        "2026-12-21T12:00:00.Z",
        "2026-12-21T12:00:00z",
        "20261221T120000Z",
    ):
        assert core.parse_iso_z(bad) is None, bad
    assert core.parse_iso_z("2026-12-21T12:00:00.123456Z") is not None
    assert core.parse_iso_z("2026-12-21T12:00:00.1Z") is not None


@pytest.mark.asyncio
async def test_six_digit_ordering_is_strict_for_all_three_decisions(store):
    """One microsecond apart is enough for each ordering decision."""
    early = "2026-12-21T12:00:00.123456Z"
    late = "2026-12-21T12:00:00.123457Z"
    # per-record replacement
    await store.put_record(P, _rec("msg-1", "unread", early))
    assert await store.put_record(P, _rec("msg-1", "none", late)) == "replaced"
    # read before scan
    with pytest.raises(SnapshotRejected) as exc:
        await store.apply_snapshot(late, [_snap_rec(P, "msg-2", "none", early)])
    assert exc.value.reason == "record_read_before_scan"
    # generation
    await store.apply_snapshot(early, [])
    await store.apply_snapshot(late, [])
    assert (await store.last_scan())["scan_started_at"] == late


@pytest.mark.asyncio
async def test_diagnose_reads_everything_through_one_connection(store, monkeypatch):
    """Records, total and last_scan come from one read transaction, so a
    generation committed mid-report cannot be paired with older records."""
    await store.apply_snapshot(_at(10), [_snap_rec(P, "msg-1", "none", _at(10, 1))])
    opened = []
    real = store._connect

    def counting():
        opened.append(1)
        return real()

    monkeypatch.setattr(store, "_connect", counting)
    report = await store.diagnose([(P, T, "msg-1")])
    assert len(opened) == 1
    assert report["last_scan"]["scan_started_at"] == _at(10)
    assert report["stored_record_count"] == 1
    assert report["missing_count"] == 0


@pytest.mark.asyncio
async def test_diagnose_keeps_one_generation_when_a_snapshot_commits_mid_report(
    store, monkeypatch
):
    """A newer snapshot committed by another connection after the records
    are read must not leak into the same report's total or last_scan
    (PR #216 gate round 2 Obj-1). WAL lets the writer commit while the
    reader's transaction is open, so without BEGIN/COMMIT in diagnose()
    the later reads would see the new generation and this test fails."""
    import aiosqlite

    async with aiosqlite.connect(store.db_path) as conn:
        mode = await (await conn.execute("PRAGMA journal_mode=WAL")).fetchone()
    assert mode[0].lower() == "wal"

    await store.apply_snapshot(_at(10), [_snap_rec(P, "msg-1", "none", _at(10, 1))])

    real_read = OwnershipRecordStore._read_records
    fired = []

    async def read_then_commit_newer(conn, wanted):
        found = await real_read(conn, wanted)
        if not fired:
            fired.append(1)
            # A separate store object opens its own connection.
            other = OwnershipRecordStore(db_path=store.db_path)
            await other.apply_snapshot(
                _at(20),
                [
                    _snap_rec(P, "msg-1", "unread", _at(20, 1)),
                    _snap_rec(P, "msg-2", "none", _at(20, 1)),
                ],
            )
        return found

    # Scoped patch: leaving the context restores only _read_records, not
    # the fixture's web._get_ownership_store patch (round 3 advisory).
    with monkeypatch.context() as m:
        m.setattr(store, "_read_records", read_then_commit_newer)
        report = await store.diagnose([(P, T, "msg-1")])
    assert fired == [1]
    assert report["last_scan"]["scan_started_at"] == _at(10)
    assert report["stored_record_count"] == 1
    assert report["unread_count"] == 0
    assert report["missing_count"] == 0

    later = await store.diagnose([(P, T, "msg-1")])
    assert later["last_scan"]["scan_started_at"] == _at(20)
    assert later["stored_record_count"] == 2
    assert later["unread_count"] == 1


# --- GET /v1/ownership/projects ---------------------------------------------
# Thread spirrow-magickit/T-ownership-projects-route (design msg-4044,
# Einstein's round-1 advisories folded in).

PROJECTS_EXAMPLE = json.loads(
    (Path(__file__).parents[1] / "data" / "ownership_records" / "projects_example.json").read_text(
        encoding="utf-8"
    )
)


class _TickingClock:
    """A stand-in for ``datetime`` in the route module: each ``now()`` is 1 s later.

    The route's ``read_at`` stamp and the fake adapter's ``called_at`` both read
    this clock, so their order is the order of the two calls, with no sleep and
    no dependence on the wall clock (gate round-1 advisory 2).
    """

    def __init__(self) -> None:
        self._t = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def now(self, tz: Any = None) -> datetime:
        self._t += timedelta(seconds=1)
        return self._t


class _TimedAdapter(_FakeAdapter):
    """Records, on an optional controlled clock, when the upstream listing was called."""

    def __init__(self, projects: Any, *, close_raises: bool = False, clock: _TickingClock | None = None) -> None:
        super().__init__(projects, {})
        self.called_at: datetime | None = None
        self._close_raises = close_raises
        self._clock = clock

    async def list_project_summaries(self) -> Any:
        if self._clock is not None:
            self.called_at = self._clock.now(timezone.utc)
        return await super().list_project_summaries()

    async def close(self) -> None:
        self.closed = True
        if self._close_raises:
            raise RuntimeError("close failed http://secret-host/")


def _forbid_store(monkeypatch) -> list[str]:
    """Record every store lookup; the caller asserts the list is empty.

    A recording guard: it appends to ``calls`` and then raises. The raise
    alone proves nothing, because the route catches ``Exception`` and would
    turn the ``AssertionError`` into the expected 503 (gate round-1 blocking
    finding 1); the caller's ``assert calls == []`` outside the handler is
    what detects a store access, independent of exception handling.
    """
    calls: list[str] = []

    def record():
        calls.append("store")
        raise AssertionError("GET /v1/ownership/projects must not touch the store")

    monkeypatch.setattr(web, "_get_ownership_store", record)
    return calls


@pytest.mark.asyncio
async def test_projects_route_and_c1_share_one_project_reader(monkeypatch):
    """(a) Both C1 and the route count projects through ``read_project_ids``."""
    calls: list[str] = []

    async def sentinel(adapter: Any) -> list[str]:
        calls.append("called")
        return ["sentinel-project"]

    fake = _FakeAdapter(RuntimeError("the reader was bypassed"), {"sentinel-project": _threads(("T-1", "msg-1"))})
    monkeypatch.setattr(web, "read_project_ids", sentinel)
    assert await web.enumerate_open_threads(fake) == [("sentinel-project", "T-1", "msg-1")]
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == 200, response.text
    assert response.json()["projects"] == ["sentinel-project"]
    assert calls == ["called", "called"]


@pytest.mark.asyncio
async def test_projects_route_returns_projects_in_order_with_read_at_before_the_read(monkeypatch):
    """(b) 200 keeps ``items`` order (duplicates too); ``read_at`` precedes the upstream call."""
    clock = _TickingClock()
    fake = _TimedAdapter(_projects("spirrow-mindwire", "spirrow-magickit", "spirrow-mindwire"), clock=clock)
    monkeypatch.setattr(web, "datetime", clock)
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"projects", "read_at"}
    assert body["projects"] == ["spirrow-mindwire", "spirrow-magickit", "spirrow-mindwire"]
    read_at = core.parse_iso_z(body["read_at"])
    assert read_at is not None
    assert fake.called_at is not None and read_at < fake.called_at
    assert fake.closed


@pytest.mark.asyncio
async def test_projects_route_answers_an_empty_listing_with_200(monkeypatch):
    """(c) ``items: []`` means "no projects", not a failure."""
    fake = _TimedAdapter({"items": []})
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["projects"] == []
    assert core.parse_iso_z(body["read_at"]) is not None
    assert fake.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [{}, {"project": ""}, {"project": 3}, "x"],
    ids=["empty-object", "empty-project", "non-str-project", "non-object"],
)
async def test_projects_route_refuses_a_listing_with_one_bad_element(monkeypatch, bad):
    """(d) Regression: a valid JSON array with one bad element among good ones is 503, not a partial list."""
    fake = _TimedAdapter({"items": [{"project": "spirrow-magickit"}, bad, {"project": "spirrow-mindwire"}]})
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == 503
    body = response.json()
    assert body["error_type"] == "OwnershipScopeIncomplete"
    assert "projects" not in body
    assert fake.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "projects",
    [
        {"error_type": "Unavailable", "error": "down"},
        {},
        {"items": "spirrow-magickit"},
        ["spirrow-magickit"],
        RuntimeError("connect failed to http://secret-host:1234/v1/projects"),
    ],
    ids=["envelope", "items-missing", "items-not-a-list", "top-level-not-a-dict", "adapter-raises"],
)
async def test_projects_route_refuses_an_unreadable_listing(monkeypatch, projects):
    """(e) 503 with no ``projects`` key, and a fixed ``error`` text (no exception string leaks)."""
    fake = _TimedAdapter(projects)
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == 503
    body = response.json()
    assert body == {
        "error_type": "OwnershipScopeIncomplete",
        "error": "the project listing could not be read whole",
        "details": {},
    }
    assert fake.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "projects,status",
    [(_projects("spirrow-magickit"), 200), (RuntimeError("down"), 503)],
    ids=["after-200", "after-503"],
)
async def test_projects_route_keeps_its_answer_when_close_fails(monkeypatch, projects, status):
    """A failing ``close`` does not override the response already decided."""
    fake = _TimedAdapter(projects, close_raises=True)
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == status
    assert "secret-host" not in response.text
    assert fake.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "projects,status",
    [
        (_projects("spirrow-magickit"), 200),
        ({"error_type": "X"}, 503),
        ({"items": [{"project": "spirrow-magickit"}, {}]}, 503),
        (RuntimeError("down"), 503),
    ],
    ids=["success", "envelope", "bad-element", "adapter-raises"],
)
async def test_projects_route_does_not_touch_the_store(monkeypatch, projects, status):
    """(f) Read only: the record store is never obtained, on success or on refusal."""
    fake = _TimedAdapter(projects)
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == status


@pytest.mark.asyncio
async def test_projects_route_matches_the_shared_example(monkeypatch):
    """(g) The provisional shared example: same keys, same projects, same read_at shape."""
    canonical = PROJECTS_EXAMPLE["canonical_commit"]
    assert canonical is None or (isinstance(canonical, str) and re.fullmatch(r"[0-9a-f]{7,40}", canonical))
    example = PROJECTS_EXAMPLE["response"]
    assert core.parse_iso_z(example["read_at"]) is not None
    fake = _TimedAdapter(_projects(*example["projects"]))
    monkeypatch.setattr("magickit.adapters.chatroom.ChatroomAdapter", lambda **_: fake)
    store_calls = _forbid_store(monkeypatch)
    response = await _request("GET", "/v1/ownership/projects")
    assert store_calls == []
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == set(example)
    assert body["projects"] == example["projects"]
    assert core.parse_iso_z(body["read_at"]) is not None
