"""The parked index (人待ち) as rows of the やること inbox.

Thread T-board-parked-index-intake-and-human-wait-sections (Bohr msg-1820 §2 /
§3, v2 msg-1822) put what mindwire PUTs to ``/v1/decisions/{project}/parked``
on the board as a separate list. The 2026-12 redesign folds those rows into the
inbox, because human tasks (``operator_work``) and merge waits (``merge_wait``)
only arrive this way. These tests pin what the inbox claims about them:

- One key per thread: a row whose material card is already up is not added
  again (``decision:{project}:{thread_id}`` is shared).
- Lanes go through ``_decision_ask``: protocol_violation and unknown lanes stay
  判断 (D7); ``operator_work`` / ``misroute`` are 人手タスク; ``merge_wait`` is
  merge 待ち.
- Only rows known to have moved on are dropped (head moved, thread closed,
  my own decide at the tail). Not being able to read the thread keeps the row.
- A sync that stopped (past ``stale_after_seconds``) is named, not hidden.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote, urljoin, urlsplit

import httpx
import pytest
from starlette.routing import Match

from magickit.core import board_lanes
from magickit.core.parked_index import ParkedIndexStore
from magickit.main import create_app
from magickit.web import board, chatroom_view, decisions
from tests.route_table import _leaf_routes
from tests.unit.test_board import (
    NOW,
    _adapter,
    _collect,
    _FrozenClock,
    _my_decide,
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


def _items(context) -> dict[str, board.Card]:
    return {c.key: c for c in context["items"]}


# --- one key per thread ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_row_with_a_live_material_card_is_not_added_twice(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, thread_id="T-1", head="msg-9")
    await _sync(temp_db_path, "p", [_row("T-1", head="msg-9")])
    adapter = _adapter(threads={"p": [_thread("T-1", last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = context["items"]
    assert card.key == "decision:p:T-1"
    assert card.has_material is True


@pytest.mark.asyncio
async def test_a_row_without_material_is_an_item_that_says_so(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("T-1", head="msg-12")])
    adapter = _adapter(threads={"p": [_thread("T-1", last_msg_id="msg-12")]})

    context = await _collect(adapter, _settings(temp_db_path))

    card = _items(context)["decision:p:T-1"]
    assert card.has_material is False
    assert card.head_msg_id == "msg-12"
    assert card.title == "title of T-1"  # 題名はスレッド一覧から
    assert card.href == "/dashboard/decisions/p/T-1"
    assert "判断材料なし" in card.detail
    # A moved-on material (msg-9) does not lend its question to the msg-12 row.
    assert card.note == ""


@pytest.mark.asyncio
async def test_a_moved_head_drops_the_row_only_when_the_thread_says_so(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("T-1", head="msg-9"), _row("T-2", head="msg-3")])
    adapter = _adapter(
        threads={"p": [_thread("T-1", last_msg_id="msg-10")]}  # T-1 moved; T-2 unread
    )

    context = await _collect(adapter, _settings(temp_db_path))

    keys = set(_items(context))
    assert "decision:p:T-1" not in keys  # 進んだと分かる
    assert "decision:p:T-2" in keys  # 一覧に無い = 確認できないだけ ∴ 残す


@pytest.mark.asyncio
async def test_a_closed_thread_is_not_an_item(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("T-1")])
    adapter = _adapter(threads={"p": [_thread("T-1", status="resolved")]})

    context = await _collect(adapter, _settings(temp_db_path))

    assert context["items"] == []


@pytest.mark.asyncio
async def test_my_own_decide_on_the_material_thread_keeps_the_row_out(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, thread_id="T-1", head="msg-9")
    await _sync(temp_db_path, "p", [_row("T-1", head="msg-9")])
    adapter = _adapter(
        threads={"p": [_thread("T-1", last_msg_id="msg-9")]},
        messages={"T-1": [_my_decide("msg-9")]},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert context["items"] == []


# --- lanes -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lanes_map_to_the_three_inbox_types(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(
        temp_db_path,
        "p",
        [
            _row("T-d"),
            _row("T-w", lane="operator_work"),
            _row("T-m", lane="misroute"),
            _row("T-merge", lane="merge_wait"),
            _row("T-v", lane="operator_work", protocol_violation=True),
            _row("T-u", lane="brand_new_lane"),
        ],
    )
    context = await _collect(_adapter(), _settings(temp_db_path))

    types = {c.thread_id: c.inbox_type for c in context["items"]}
    assert types == {
        "T-d": "decision",
        "T-w": "human_task",
        "T-m": "human_task",
        "T-merge": "merge_wait",
        "T-v": "decision",  # D7: protocol violation stays a decision
        "T-u": "decision",  # unknown lane stays a decision ...
    }
    unknown = _items(context)["decision:p:T-u"]
    assert "brand_new_lane" in unknown.detail  # ... and is shown verbatim


@pytest.mark.asyncio
async def test_threads_of_parked_only_projects_are_read_for_titles(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "q", [_row("T-9", lane="operator_work")])
    adapter = _adapter(
        summaries={"items": [_summary("q")]},
        threads={"q": [_thread("T-9", title="調べてほしいこと")]},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = context["items"]
    assert card.title == "調べてほしいこと"


# --- sync health -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stopped_sync_is_named_and_its_rows_are_kept(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(
        temp_db_path, "p", [_row("T-1")], received=NOW - timedelta(seconds=STALE + 60)
    )
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert [c.thread_id for c in context["items"]] == ["T-1"]
    assert any("人待ちの一覧の同期が止まっています" in n for n in context["notices"])


@pytest.mark.asyncio
async def test_a_fresh_sync_says_nothing(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("T-1")], received=NOW - timedelta(seconds=60))
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert not any("同期が止まっています" in n for n in context["notices"])


@pytest.mark.asyncio
async def test_conclair_down_still_lists_the_rows_with_a_notice(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(temp_db_path, "p", [_row("T-1", lane="merge_wait")])
    adapter = _adapter(summaries=RuntimeError("conclair down"))

    context = await _collect(adapter, _settings(temp_db_path))

    assert [c.inbox_type for c in context["items"]] == ["merge_wait"]
    assert any("conclair が読めない" in n for n in context["notices"])


@pytest.mark.asyncio
async def test_an_unreadable_store_is_not_shown_as_zero(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)

    async def _boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(ParkedIndexStore, "read_snapshot", _boom)
    context = await _collect(_adapter(), _settings(temp_db_path))

    assert any("人待ちの一覧が読めません" in n for n in context["notices"])


# --- rendering -------------------------------------------------------------


async def _render(temp_db_path, adapter, query: str = "") -> str:
    settings = _settings(temp_db_path)
    app = create_app()
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=adapter):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return (await client.get("/dashboard/decisions/_board" + query)).text


@pytest.mark.asyncio
async def test_the_list_shows_type_badges_for_parked_rows(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _sync(
        temp_db_path, "p", [_row("T-w", lane="operator_work"), _row("T-m", lane="merge_wait")]
    )
    html = await _render(temp_db_path, _adapter())

    assert 'class="type-badge type-human_task">人手タスク<' in html
    assert 'class="type-badge type-merge_wait">merge 待ち<' in html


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
# the href the board rendered, resolves it the way a browser does (RFC 3986
# dot-segment removal via urljoin), and routes it through the real app -- the
# chatroom view and the thread it loads, the decision page through the router
# -- and checks the thread that arrives.

#: Edge ids inside the accepted alphabet: dots that are *not* dot segments,
#: and every allowed punctuation character.
_ACCEPTED_IDS = ["T-1", "a.b", "x_y", "...", ".hidden", "T-board.v2_final"]


def _browser_path(href: str) -> str:
    return urlsplit(urljoin("http://board.test/dashboard/decisions", href)).path


def _browser_url(href: str) -> str:
    return urljoin("http://board.test/dashboard/decisions", href)


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_id", _ACCEPTED_IDS)
async def test_the_thread_link_opens_the_stored_thread_in_the_chatroom_view(
    temp_db_path, monkeypatch, thread_id
):
    """The thread link is Magickit's chatroom view (2026-12-06), not Conclair's /ui.

    The view loads the thread in a second request (``hx-get`` on
    ``#chat-thread``) ∴ follow that one too and check which thread Conclair
    was asked for.
    """
    _no_deploys(monkeypatch)
    resp = await _put_via_receiver(temp_db_path, "p-1", [_row(thread_id)])
    assert resp.status_code == 200, resp.text

    context = await _collect(_adapter(), _settings(temp_db_path))
    (card,) = context["items"]
    with patch.object(board.chatroom_tools, "_adapter", return_value=_adapter()):
        detail = await board.build_item_detail(card, settings=_settings(temp_db_path))
    href = detail["thread_ui_url"]
    url = _browser_url(href)
    assert url == "http://board.test" + href  # nothing for a browser to normalise away
    assert urlsplit(url).path == "/dashboard/chatroom"

    asked: list[tuple[str, str]] = []
    view = AsyncMock()
    view.list_project_summaries.return_value = {"items": [{"project": "p-1"}]}

    async def _get_thread(*, project, thread_id, **_):
        asked.append((project, thread_id))
        return {"error_type": "ChatroomNotFoundError", "error": "test stand-in"}

    view.get_thread.side_effect = _get_thread
    monkeypatch.setattr(chatroom_view, "_adapter", lambda settings=None: view)
    chatroom_view.clear_caches()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://board.test"
    ) as client:
        page = await client.get(url)
        assert page.status_code == 200
        found = re.search(r'id="chat-thread"[^>]*?hx-get="([^"]+)"', page.text, re.S)
        assert found, "the chatroom view did not ask for the thread"
        got = await client.get(html.unescape(found.group(1)))
    assert got.status_code == 200
    assert asked == [("p-1", thread_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_id", _ACCEPTED_IDS)
async def test_the_item_link_routes_to_the_decision_page_for_that_thread(
    temp_db_path, monkeypatch, thread_id
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, project="p-1", thread_id=thread_id, head="msg-9")
    resp = await _put_via_receiver(temp_db_path, "p-1", [_row(thread_id, head="msg-9")])
    assert resp.status_code == 200, resp.text

    context = await _collect(_adapter(), _settings(temp_db_path))
    (card,) = context["items"]
    path = _browser_path(card.href)
    assert path == card.href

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
