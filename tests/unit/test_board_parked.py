"""The 人待ち section of the やること board.

Thread T-board-parked-index-intake-and-human-wait-sections (Bohr msg-1820 §2 /
§3, v2 msg-1822). The section lists what mindwire PUT to
``/v1/decisions/{project}/parked`` and nothing else; these tests pin the
claims it makes about that list:

- M1: a row whose head moved on never carries the old head's material.
- M2: past ``stale_after_seconds`` the project gets the stale band; a project
  Conclair knows but that never synced reads 未同期, and an empty set that did
  arrive reads 人待ち 0 with its sync time (Einstein msg-10171).
- M3: after a replacement, the vanished thread's row is gone.
- Lanes go through ``_decision_ask``: protocol_violation and unknown lanes land
  in 判断待ち, never outside it (D7).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import unquote, urljoin, urlsplit

import httpx
import pytest
from starlette.routing import Match

from magickit.core import board_lanes
from magickit.core.parked_index import ParkedIndexStore
from magickit.main import create_app
from magickit.web import board, chatroom_proxy, decisions
from tests.route_table import _leaf_routes
from tests.unit.test_board import (
    NOW,
    _adapter,
    _collect,
    _FrozenClock,
    _no_deploys,
    _put_material,
    _settings,
    _summary,
    _thread,
)

STALE = 16200


@pytest.fixture(autouse=True)
def _one_clock(monkeypatch):
    """Same reason as test_board's fixture: the board and the lane store share NOW."""
    monkeypatch.setattr(board, "datetime", _FrozenClock)
    monkeypatch.setattr(board_lanes, "datetime", _FrozenClock)


def _row(thread_id: str, head: str = "msg-9", **kw: Any) -> dict[str, Any]:
    row = {
        "thread_id": thread_id,
        "head_msg_id": head,
        "lane": "decision",
        "last_msg_at": "2026-09-02T10:00:00Z",
        "protocol_violation": False,
    }
    row.update(kw)
    return row


async def _sync(db_path, project, rows, *, received: datetime = NOW, stale=STALE):
    store = ParkedIndexStore(db_path, clock=lambda: received)
    await store.replace(
        project,
        {
            "schema": 1,
            "scope": "sweep-candidates",
            "generated_at": "2026-09-02T11:59:00Z",
            "stale_after_seconds": stale,
            "rows": rows,
        },
    )


def _projects(context) -> dict[str, board.ParkedProject]:
    return {p.project: p for p in context["parked"]["projects"]}


def _group(project: board.ParkedProject, ask: str) -> board.ParkedGroup:
    return next(g for g in project.groups if g.ask == ask)


def _ids(group: board.ParkedGroup) -> list[str]:
    return [r.thread_id for r in group.rows]


# --- M1: material only on an exact head match ------------------------------


@pytest.mark.asyncio
async def test_m1_a_moved_head_does_not_carry_the_old_material(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, thread_id="T-1", head="msg-9")
    await _sync(temp_db_path, "p", [_row("T-1", head="msg-12")])
    adapter = _adapter(threads={"p": [_thread("T-1", last_msg_id="msg-12")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (row,) = _group(_projects(context)["p"], "decision").rows
    assert row.has_material is False
    assert row.material_href is None
    assert row.href == "/ui/projects/p/threads/T-1"


@pytest.mark.asyncio
async def test_an_exact_match_links_the_material_and_names_the_card(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, thread_id="T-1", head="msg-9")
    await _sync(temp_db_path, "p", [_row("T-1", head="msg-9")])
    adapter = _adapter(threads={"p": [_thread("T-1", last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (row,) = _group(_projects(context)["p"], "decision").rows
    assert row.has_material is True
    assert row.material_href == "/dashboard/decisions/p/T-1"
    assert row.has_card is True
    assert row.title == "title of T-1"  # live.threads, no extra fetch


@pytest.mark.asyncio
async def test_material_of_another_project_does_not_match(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, project="other", thread_id="T-1", head="msg-9")
    await _sync(temp_db_path, "p", [_row("T-1", head="msg-9")])

    context = await _collect(_adapter(), _settings(temp_db_path))

    (row,) = _group(_projects(context)["p"], "decision").rows
    assert row.has_material is False


@pytest.mark.asyncio
async def test_non_decision_lanes_carry_no_material_marker(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, thread_id="T-1", head="msg-9")
    await _sync(
        temp_db_path,
        "p",
        [_row("T-1", lane="operator_work"), _row("T-2", lane="misroute")],
    )

    context = await _collect(_adapter(), _settings(temp_db_path))

    proj = _projects(context)["p"]
    assert [r.has_material for r in _group(proj, "operator_work").rows] == [None]
    assert [r.has_material for r in _group(proj, "misroute").rows] == [None]


# --- M2: stale band, 未同期, empty set ---------------------------------------


@pytest.mark.asyncio
async def test_m2_stale_band_appears_only_past_stale_after_seconds(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "edge", [], received=NOW - timedelta(seconds=STALE))
    await _sync(temp_db_path, "late", [], received=NOW - timedelta(seconds=STALE + 1))
    adapter = _adapter(summaries={"items": [_summary("edge"), _summary("late")]})

    context = await _collect(adapter, _settings(temp_db_path))

    projects = _projects(context)
    assert projects["edge"].stale is False  # boundary is strict ">"
    assert projects["late"].stale is True


@pytest.mark.asyncio
async def test_m2_a_known_project_that_never_synced_is_unsynced(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    adapter = _adapter(summaries={"items": [_summary("never")]})

    context = await _collect(adapter, _settings(temp_db_path))

    proj = _projects(context)["never"]
    assert proj.synced is False
    assert proj.groups == []


@pytest.mark.asyncio
async def test_m2_an_empty_set_clears_unsynced_and_shows_zero(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    adapter = _adapter(summaries={"items": [_summary("p")]})
    before = _projects(await _collect(adapter, _settings(temp_db_path)))["p"]
    assert before.synced is False

    await _sync(temp_db_path, "p", [], received=NOW - timedelta(minutes=5))
    adapter = _adapter(summaries={"items": [_summary("p")]})
    after = _projects(await _collect(adapter, _settings(temp_db_path)))["p"]

    assert after.synced is True
    assert after.total == 0
    assert after.received_at == NOW - timedelta(minutes=5)
    assert after.stale is False


# --- M3 ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m3_a_replaced_set_leaves_no_vanished_row(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("T-A"), _row("T-B")])
    await _sync(temp_db_path, "p", [_row("T-B")])

    context = await _collect(_adapter(), _settings(temp_db_path))

    assert _ids(_group(_projects(context)["p"], "decision")) == ["T-B"]


# --- lanes (D7 through _decision_ask) ---------------------------------------


@pytest.mark.asyncio
async def test_lanes_are_split_and_protocol_violation_stays_a_decision(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _sync(
        temp_db_path,
        "p",
        [
            _row("T-dec"),
            _row("T-work", lane="operator_work"),
            _row("T-mis", lane="misroute"),
            _row("T-pv", lane="operator_work", protocol_violation=True),
            _row("T-new", lane="brand_new_lane"),
        ],
    )

    context = await _collect(_adapter(), _settings(temp_db_path))

    proj = _projects(context)["p"]
    assert [g.label for g in proj.groups] == ["判断待ち", "人手作業", "宛先要確認"]
    decision = _group(proj, "decision")
    assert set(_ids(decision)) == {"T-dec", "T-pv", "T-new"}
    assert _ids(_group(proj, "operator_work")) == ["T-work"]
    assert _ids(_group(proj, "misroute")) == ["T-mis"]
    details = {r.thread_id: r.detail for r in decision.rows}
    assert details["T-pv"] == board._PROTOCOL_VIOLATION_LABEL
    assert details["T-new"] == "brand_new_lane"
    assert proj.total == 5


@pytest.mark.asyncio
async def test_rows_are_listed_oldest_first_and_untimed_last(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(
        temp_db_path,
        "p",
        [
            _row("T-none", last_msg_at=None),
            _row("T-new", last_msg_at="2026-09-02T11:00:00Z"),
            _row("T-old", last_msg_at="2026-09-01T11:00:00Z"),
        ],
    )

    context = await _collect(_adapter(), _settings(temp_db_path))

    assert _ids(_group(_projects(context)["p"], "decision")) == ["T-old", "T-new", "T-none"]


# --- unreadable sources --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_received_project_missing_from_conclair_is_shown_and_named(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "ghost", [_row("T-1")])
    adapter = _adapter(summaries={"items": [_summary("p")]})

    context = await _collect(adapter, _settings(temp_db_path))

    projects = _projects(context)
    assert projects["ghost"].not_in_conclair is True
    assert projects["p"].not_in_conclair is False
    assert projects["p"].synced is False


@pytest.mark.asyncio
async def test_conclair_down_still_shows_received_projects_with_a_notice(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("T-1")])
    adapter = _adapter(summaries=RuntimeError("conclair down"))

    context = await _collect(adapter, _settings(temp_db_path))

    projects = _projects(context)
    assert list(projects) == ["p"]
    assert projects["p"].not_in_conclair is False  # cannot be judged, not claimed
    assert any("未同期の project を判定できません" in n for n in context["notices"])


@pytest.mark.asyncio
async def test_an_unreadable_store_is_not_shown_as_zero(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)

    async def _boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(ParkedIndexStore, "read_snapshot", _boom)
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert context["parked"]["error"] == "db locked"
    assert context["parked"]["projects"] == []
    assert any("人待ちの一覧が読めません" in n for n in context["notices"])


# --- rendering -------------------------------------------------------------


async def _render(temp_db_path, adapter) -> str:
    settings = _settings(temp_db_path)
    app = create_app()
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=adapter):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return (await client.get("/dashboard/decisions/_board")).text


@pytest.mark.asyncio
async def test_the_fragment_renders_scope_unsynced_stale_and_lanes(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _sync(
        temp_db_path,
        "stale-p",
        [_row("T-w", lane="operator_work")],
        received=NOW - timedelta(seconds=STALE + 60),
    )
    await _sync(temp_db_path, "empty-p", [])
    adapter = _adapter(
        summaries={"items": [_summary("stale-p"), _summary("empty-p"), _summary("never-p")]}
    )

    html = await _render(temp_db_path, adapter)

    assert "人待ち" in html
    assert board.PARKED_SCOPE_NOTE in html
    assert board.PARKED_STALE_BAND in html
    assert html.count(board.PARKED_STALE_BAND) == 1
    assert "未同期" in html
    assert "人待ち 0" in html
    assert "最終同期" in html
    assert "人手作業" in html and "宛先要確認" in html and "判断待ち" in html


@pytest.mark.asyncio
async def test_the_fragment_escapes_thread_ids(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("<img src=x onerror=alert(1)>")])

    html = await _render(temp_db_path, _adapter())

    assert "<img src=x" not in html
    assert "&lt;img src=x" in html



# --- links: every id the receiver accepts reaches its destination ----------
#
# PR #129 gate round 2: serialising an href is not the claim. The claim is that
# a browser following it lands on the stored thread. So each test below takes
# the href the board rendered, normalises it the way a browser does
# (RFC 3986 dot-segment removal via urljoin), and routes it through the real
# app -- the /ui proxy to a recording upstream, the decision page through the
# router -- and checks the thread that arrives.

#: Edge ids inside the accepted alphabet: dots that are *not* dot segments,
#: and every allowed punctuation character.
_ACCEPTED_IDS = ["T-1", "a.b", "x_y", "...", ".hidden", "T-board.v2_final"]


def _browser_path(href: str) -> str:
    return urlsplit(urljoin("http://board.test/dashboard/decisions", href)).path


class _RecordingUpstream:
    """Stands in for the Conclair client behind the /ui proxy."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.base_url = "http://conclair.test"

    async def request(self, method, path, **_):
        self.paths.append(path)
        return httpx.Response(200, text="ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_id", _ACCEPTED_IDS)
async def test_the_thread_link_reaches_the_stored_thread_through_the_proxy(
    temp_db_path, monkeypatch, thread_id
):
    _no_deploys(monkeypatch)
    resp = await _put_via_receiver(temp_db_path, "p-1", [_row(thread_id)])
    assert resp.status_code == 200, resp.text

    context = await _collect(_adapter(), _settings(temp_db_path))
    (row,) = _group(_projects(context)["p-1"], "decision").rows
    path = _browser_path(row.href)
    assert path == row.href  # nothing for a browser to normalise away

    upstream = _RecordingUpstream()
    monkeypatch.setattr(chatroom_proxy, "_get_client", lambda: upstream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://board.test"
    ) as client:
        got = await client.get(path)
    assert got.status_code == 200
    assert upstream.paths == [f"/ui/projects/p-1/threads/{thread_id}"]
    assert urlsplit("http://conclair.test" + upstream.paths[0]).fragment == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_id", _ACCEPTED_IDS)
async def test_the_material_link_routes_to_the_decision_page_for_that_thread(
    temp_db_path, monkeypatch, thread_id
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, project="p-1", thread_id=thread_id, head="msg-9")
    resp = await _put_via_receiver(temp_db_path, "p-1", [_row(thread_id, head="msg-9")])
    assert resp.status_code == 200, resp.text

    context = await _collect(_adapter(), _settings(temp_db_path))
    (row,) = _group(_projects(context)["p-1"], "decision").rows
    path = _browser_path(row.material_href)
    assert path == row.material_href

    scope = {"type": "http", "method": "GET", "path": unquote(path), "root_path": ""}
    matched = [
        (route, child)
        for route in _leaf_routes(create_app().routes)
        if hasattr(route, "matches")
        for match, child in [route.matches(scope)]
        if match is Match.FULL
    ]
    assert [r.endpoint.__name__ for r, _ in matched][:1] == ["decision_page"]
    assert matched[0][1]["path_params"] == {"project": "p-1", "thread_id": thread_id}


async def _put_via_receiver(temp_db_path, project, rows):
    """Store through the real PUT (so only ids it admits reach the board)."""
    store = ParkedIndexStore(temp_db_path)
    with patch.object(decisions, "_get_parked_index_store", lambda: store):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            return await client.put(
                f"/v1/decisions/{project}/parked",
                json={
                    "schema": 1,
                    "generated_at": "2026-09-02T11:59:00Z",
                    "stale_after_seconds": STALE,
                    "scope": "sweep-candidates",
                    "rows": rows,
                },
            )
