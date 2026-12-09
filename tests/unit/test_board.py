"""Unit tests for the やること board (``/dashboard/decisions``).

The board makes one claim per card — **this is still waiting for you** —
and every test here is about that claim being true, or being withheld.
Two properties carry the whole design:

1. A decision card exists only while the parked message is still the
   thread's head. Get this wrong in the permissive direction and the board
   fills with decisions that were answered days ago, which is the exact
   failure that makes a to-do list stop being read.
2. The 完了 column cannot be written to. It is derived from "no longer in
   the live set", so a card sitting there is evidence that something
   actually happened — not that somebody dragged it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.core import board_lanes
from magickit.core.board_lanes import BoardLaneStore, SeenItem
from magickit.core.decision_materials import DecisionMaterialStore
from magickit.deploy import records
from magickit.main import create_app
from magickit.web import board
from tests.route_table import route_table, sole_handler

NOW = datetime(2026, 9, 2, 12, 0, 0, tzinfo=UTC)


def _ago(minutes: float) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


class _FrozenClock(datetime):
    """``datetime`` whose ``now()`` is :data:`NOW`. Everything else is real."""

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _board_reads_the_same_clock_as_the_fixtures(monkeypatch):
    """Give this module **one** clock.

    Every ``last_activity_at`` / ``observed_at`` a mock Conclair returns here
    is anchored to :data:`NOW` (via :func:`_ago`), and the ``_collect`` helper
    passes ``now=NOW`` explicitly. The route handlers do not: ``board_set_lane``
    and ``board_fragment`` call ``collect(settings)`` with no ``now``, so
    ``board.collect`` fell through to ``datetime.now(timezone.utc)``
    (``web/board.py:452``) — the **real** clock. That is two clocks in one
    test, and which one wins depended on what time of day the suite ran.

    It did not stay theoretical. With ``ops_stall_minutes`` defaulting to 30
    (``config.py:123``) and the newest fixture heartbeat at ``NOW - 1min``,
    every route-level test in this file crossed a trip point at
    **2026-09-02T12:29:00Z**. After it, ``ops.classify`` called the fixture
    project ``stalled``, ``_collect_loops`` added a ``loop:`` card,
    ``touch_seen`` recorded *that* key in ``board_seen`` — and the follow-up
    ``_prune`` ran ``DELETE FROM board_lanes WHERE item_key NOT IN (SELECT
    item_key FROM board_seen)`` (``core/board_lanes.py:239-240``), taking out
    the lane row the test had just written. ``test_an_unvouched_move_records_
    no_actor`` then died on ``KeyError: 'k'``. CI last ran green on ``main``
    at 2026-09-02T08:28:52Z — 3h51m *before* the trip point — so the repo's
    gate went red for every PR opened afterwards.

    Freezing the clock the code under test reads (rather than moving the
    fixtures onto the real clock) is what makes this file independent of when
    it runs: the assertions stay pinned to known instants, so a future edit
    cannot re-introduce the drift by picking a new literal.

    ``core.board_lanes`` is frozen to the same instant, because it is the
    *second* half of the same seam: it stamps ``last_seen_at`` from its own
    clock, and ``collect`` then selects against it with
    ``since = now - board_done_days``. Freeze only ``board`` and the 完了
    window is measured from ``NOW`` against rows stamped in real time — which
    still passes today only because the real clock is *ahead* of ``NOW``.
    Freezing both is what makes the file independent of the wall clock in
    both directions; verified by re-running it with the clock shifted
    -400/-5/0/+1/+30/+400/+4000 days.
    """
    monkeypatch.setattr(board, "datetime", _FrozenClock)
    monkeypatch.setattr(board_lanes, "datetime", _FrozenClock)


def _settings(db_path: str, **kw) -> Settings:
    return Settings(db_path=db_path, **kw)


def _thread(thread_id="T-1", last_msg_id="msg-9", **kw):
    entry = {
        "thread_id": thread_id,
        "title": f"title of {thread_id}",
        "status": "active",
        "last_msg_id": last_msg_id,
        "owner": "human",
    }
    entry.update(kw)
    return entry


def _summary(project="p", **kw):
    entry = {
        "project": project,
        "thread_count": 1,
        "threads_by_status": {"active": 1},
        "gated_thread_count": 0,
        "message_count": 1,
        "last_activity_at": _ago(1),
    }
    entry.update(kw)
    return entry


def _parked(msg_id="msg-9", *, to="human", **kw):
    """A parked message: an agent's report, i.e. one I have **not** answered.

    ``next_participant`` is carried because real messages have it, but the
    board deliberately does not read it -- see ``_drop_the_ones_i_already_
    answered``. Pass ``author="human", type="decide"`` for the one shape
    that does take a card off the board.
    """
    msg = {
        "msg_id": msg_id,
        "author": "Bohr",
        "type": "report",
        "next_participant": to,
        "content": "",
    }
    msg.update(kw)
    return msg


def _my_decide(msg_id="msg-9", **kw):
    """My own Tier-C decision, sitting at the thread's tail."""
    return _parked(msg_id, author="human", type="decide", **kw)


def _adapter(*, summaries=None, threads=None, control=None, messages=None):
    """A Conclair stand-in. ``threads`` maps project -> list of threads.

    ``messages`` maps thread_id -> the message list ``get_thread`` returns.
    Left out, every thread answers with a single message parked on the
    human whose ``msg_id`` is that thread's ``last_msg_id`` -- i.e. the
    shape a thread has when it really is waiting for a decision.
    """
    adapter = AsyncMock()
    if isinstance(summaries, BaseException):
        adapter.list_project_summaries.side_effect = summaries
    else:
        adapter.list_project_summaries.return_value = (
            summaries if summaries is not None else {"items": [_summary()]}
        )

    threads = threads if threads is not None else {}
    messages = messages if messages is not None else {}

    async def _list_threads(*, project, **_):
        return {"items": threads.get(project, [])}

    async def _get_thread(*, project, thread_id, **_):
        if thread_id in messages:
            found = messages[thread_id]
            return found if isinstance(found, dict) else {"messages": found}
        head = "msg-9"
        for t in threads.get(project, []):
            if str(t.get("thread_id")) == thread_id:
                head = str(t.get("last_msg_id") or head)
        return {"messages": [_parked(head)]}

    adapter.list_threads.side_effect = _list_threads
    adapter.get_thread.side_effect = _get_thread
    adapter.get_loop_control.return_value = control or {
        "desired_state": "run",
        "configured": True,
        "observed_state": "run",
        "observed_at": _ago(1),
    }
    return adapter


async def _put_material(db_path, *, project="p", thread_id="T-1", head="msg-9", **kw):
    await DecisionMaterialStore(db_path=db_path).put_material(
        project=project,
        thread_id=thread_id,
        head_msg_id=head,
        signature=kw.get("signature"),
        question=kw.get("question", "どちらにしますか"),
        stop_reason=kw.get("stop_reason"),
        parked_lane=kw.get("parked_lane"),
        operator_task=kw.get("operator_task"),
        protocol_violation=kw.get("protocol_violation"),
        options=kw.get("options"),
        recommendation=kw.get("recommendation"),
        recommendation_reason=None,
        unknowns=None,
    )


async def _collect(adapter, settings, *, now=NOW):
    with patch.object(board, "ChatroomAdapter", return_value=adapter):
        return await board.collect(settings, now=now)


def _cards(context):
    return list(context["items"])


def _lane(context, lane):
    return [c for c in context["items"] if c.lane == lane]


def _no_deploys(monkeypatch):
    """Deploy requests come off the real file store; keep it out of the way."""
    store = AsyncMock()
    store.list_requests = lambda **_: []
    monkeypatch.setattr(records, "get_store", lambda: store)


# --- 判断待ち: the freshness rule ----------------------------------------


@pytest.mark.asyncio
async def test_decision_card_appears_while_the_parked_msg_is_still_the_head(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    cards = _cards(context)
    assert [c.kind for c in cards] == ["decision"]
    assert cards[0].key == "decision:p:T-1"
    assert cards[0].note == "どちらにしますか"


@pytest.mark.asyncio
async def test_answered_decision_does_not_come_back(temp_db_path, monkeypatch):
    """The materials table never deletes: a row outlives the decision.

    Listing on the row's existence alone is the difference between a board
    with 8 things on it and a board with 33, most of them already done.
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-40")]})

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []


@pytest.mark.asyncio
async def test_thread_missing_from_the_listing_is_not_a_card(
    temp_db_path, monkeypatch
):
    """Resolved threads drop out of the listing. They are not waiting."""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, thread_id="T-gone")
    adapter = _adapter(threads={"p": []})

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []


@pytest.mark.asyncio
async def test_a_thread_with_no_last_msg_id_is_not_assumed_fresh(
    temp_db_path, monkeypatch
):
    """Same direction as the judgement page: unreadable falls to *not* fresh."""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(threads={"p": [_thread(last_msg_id=None)]})

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []


# --- degradation: unreadable is not zero ---------------------------------


@pytest.mark.asyncio
async def test_conclair_outage_is_named_not_rendered_as_an_empty_board(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)
    adapter = _adapter(summaries=httpx.ConnectError("down"))

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []
    assert any("conclair が読めない" in n for n in context["notices"])


@pytest.mark.asyncio
async def test_one_projects_thread_read_failing_names_that_project(
    temp_db_path, monkeypatch
):
    """The other projects still render; the broken one is not silently 0."""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, project="good", thread_id="T-1", head="msg-9")
    await _put_material(temp_db_path, project="bad", thread_id="T-2", head="msg-9")

    adapter = _adapter(
        summaries={"items": [_summary("good"), _summary("bad")]},
        threads={"good": [_thread(last_msg_id="msg-9")]},
    )

    async def _list_threads(*, project, **_):
        if project == "bad":
            raise httpx.ConnectError("nope")
        return {"items": [_thread(last_msg_id="msg-9")]}

    adapter.list_threads.side_effect = _list_threads

    context = await _collect(adapter, _settings(temp_db_path))

    assert [c.project for c in _cards(context)] == ["good"]
    assert any(n.startswith("bad:") for n in context["notices"])


@pytest.mark.asyncio
async def test_deploy_approvals_survive_a_conclair_outage(
    temp_db_path, monkeypatch
):
    """The approval column reads a local file store, so an outage in the
    chatroom must not take it off the board along with everything else."""
    pending = records.DeployRequest(
        request_id="abc123",
        target="spirrow-cognilens",
        requested_by="claude-code",
        reason="two-face switch",
        created_at=_ago(30),
    )
    store = AsyncMock()
    store.list_requests = lambda **_: [pending]
    monkeypatch.setattr(records, "get_store", lambda: store)

    adapter = _adapter(summaries=httpx.ConnectError("down"))
    context = await _collect(adapter, _settings(temp_db_path))

    cards = _cards(context)
    assert [c.kind for c in cards] == ["deploy"]
    assert cards[0].key == "deploy:abc123"


# --- 止まったループ -------------------------------------------------------


@pytest.mark.asyncio
async def test_loops_are_classified_but_never_inbox_items(temp_db_path, monkeypatch):
    """`running` needs nothing from me; `unmanaged` never will.

    An old scratch project with no conductor would otherwise sit on the
    board forever, which is how a board stops being read.
    """
    _no_deploys(monkeypatch)
    adapter = _adapter(
        summaries={
            "items": [
                _summary("running-one"),
                _summary("held-one"),
                _summary("stalled-one", last_activity_at=_ago(600)),
                _summary("never-managed", last_activity_at=_ago(99999)),
            ]
        }
    )

    async def _control(*, project):
        if project == "held-one":
            return {
                "desired_state": "hold", "configured": True,
                "observed_state": "hold", "observed_at": _ago(5),
                "desired_actor": "takahito",
            }
        if project == "never-managed":
            return {
                "desired_state": "run", "configured": False,
                "observed_state": None, "observed_at": None,
            }
        return {
            "desired_state": "run", "configured": True,
            "observed_state": "run",
            "observed_at": _ago(600 if project == "stalled-one" else 1),
        }

    adapter.get_loop_control.side_effect = _control

    context = await _collect(adapter, _settings(temp_db_path))

    # ループはもう受信箱の項目ではない (人の判断待ちではない ∴ 停止ページ)。
    assert [c for c in _cards(context) if c.kind == "loop"] == []
    # 判定そのものは残っていて、停止ページとサイドバーが読む。
    statuses = {r.project: r.status for r in context["loop_rows"]}
    assert statuses == {
        "running-one": "running",
        "held-one": "held",
        "stalled-one": "stalled",
        "never-managed": "unmanaged",
    }


# --- lanes ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_untouched_cards_are_new_without_writing_a_row(
    temp_db_path, monkeypatch
):
    """`new` is the absence of a row: looking at the board writes no lane."""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)
    adapter = _adapter(threads={"p": [_thread()]})

    context = await _collect(adapter, _settings(temp_db_path))

    assert len(_lane(context, "new")) == 1
    assert await BoardLaneStore(db_path=temp_db_path).read_lanes() == {}


@pytest.mark.asyncio
async def test_moving_to_doing_and_back_to_new_leaves_no_row(temp_db_path):
    store = BoardLaneStore(db_path=temp_db_path)

    await store.set_lane(
        item_key="decision:p:T-1", lane="doing", fingerprint="msg-9", actor="t"
    )
    assert (await store.read_lanes())["decision:p:T-1"]["lane"] == "doing"

    await store.set_lane(
        item_key="decision:p:T-1", lane="new", fingerprint="msg-9", actor="t"
    )
    assert await store.read_lanes() == {}


@pytest.mark.asyncio
async def test_a_card_that_changed_under_you_says_so(temp_db_path, monkeypatch):
    """Moved to 対応中 at msg-9; the thread is now parked at msg-40.

    The card looks the same and is a different question. Leaving it silent
    is how you answer the wrong one.
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-40")
    await BoardLaneStore(db_path=temp_db_path).set_lane(
        item_key="decision:p:T-1", lane="doing", fingerprint="msg-9", actor="t"
    )
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-40")]})

    context = await _collect(adapter, _settings(temp_db_path))

    card = _lane(context, "doing")[0]
    assert card.changed is True
    assert card.moved_by == "t"


@pytest.mark.asyncio
async def test_an_unmoved_card_is_not_flagged_as_changed(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    await BoardLaneStore(db_path=temp_db_path).set_lane(
        item_key="decision:p:T-1", lane="doing", fingerprint="msg-9", actor="t"
    )
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    assert _lane(context, "doing")[0].changed is False


# --- 完了列 ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_answering_a_decision_moves_it_to_done(temp_db_path, monkeypatch):
    """The whole point of the column: acting on a card is what moves it.

    First render sees it live; the thread then advances; the second render
    finds it gone and reports *why*.
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")

    settings = _settings(temp_db_path)
    await _collect(_adapter(threads={"p": [_thread(last_msg_id="msg-9")]}), settings)

    context = await _collect(
        _adapter(threads={"p": [_thread(last_msg_id="msg-40")]}), settings
    )

    assert _cards(context) == []
    assert [c.key for c in context["done"]] == ["decision:p:T-1"]
    assert context["done"][0].reason == (
        "スレッドが進みました（駐機 msg の後に発言があります）"
    )


@pytest.mark.asyncio
async def test_a_resolved_thread_says_resolved(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    settings = _settings(temp_db_path)

    await _collect(_adapter(threads={"p": [_thread(last_msg_id="msg-9")]}), settings)
    context = await _collect(
        _adapter(
            threads={"p": [_thread(last_msg_id="msg-40", status="resolved")]}
        ),
        settings,
    )

    assert context["done"][0].reason == "スレッドが resolved になりました"


@pytest.mark.asyncio
async def test_done_never_claims_you_were_the_one_who_did_it(temp_db_path):
    """A card can leave because somebody else answered. The column may only
    report that it left, never that the reader acted."""
    store = BoardLaneStore(db_path=temp_db_path)
    await store.touch_seen([SeenItem(item_key="loop:p", kind="loop", title="p")])

    gone = await store.list_gone(live_keys=set(), since=NOW - timedelta(days=7))
    reason = board._gone_reason(gone[0], board._Live())

    assert "あなた" not in reason
    assert reason == "ループが HOLD / 停止疑いでなくなりました"


@pytest.mark.asyncio
async def test_done_only_looks_back_the_configured_window(temp_db_path):
    store = BoardLaneStore(db_path=temp_db_path)
    await store.touch_seen([SeenItem(item_key="k", kind="loop", title="t")])

    fresh = await store.list_gone(
        live_keys=set(), since=NOW - timedelta(days=7)
    )
    old = await store.list_gone(
        live_keys=set(), since=NOW + timedelta(days=1)
    )

    assert [r["item_key"] for r in fresh] == ["k"]
    assert old == []


@pytest.mark.asyncio
async def test_a_live_card_is_never_in_done(temp_db_path):
    store = BoardLaneStore(db_path=temp_db_path)
    await store.touch_seen([SeenItem(item_key="k", kind="loop", title="t")])

    assert await store.list_gone(
        live_keys={"k"}, since=NOW - timedelta(days=7)
    ) == []


# --- the write endpoint ---------------------------------------------------


def _client(settings, adapter):
    app = create_app()
    return app, settings, adapter


@pytest.mark.asyncio
async def test_done_is_refused_by_the_lane_endpoint(temp_db_path, monkeypatch):
    """A draggable 完了 would let the board disagree with the world.

    The refusal names the real mechanism instead of just saying "no": the
    card leaves when the decision is made, not when it is filed.
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)
    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=_adapter(
             threads={"p": [_thread()]})):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.post(
                "/dashboard/decisions/_lane",
                data={
                    "item_key": "decision:p:T-1",
                    "lane": "done",
                    "fingerprint": "msg-9",
                },
            )

    assert response.status_code == 200
    assert "完了には手で移せません" in response.text
    assert await BoardLaneStore(db_path=temp_db_path).read_lanes() == {}


@pytest.mark.asyncio
async def test_an_unknown_lane_is_refused(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=_adapter()):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.post(
                "/dashboard/decisions/_lane",
                data={"item_key": "k", "lane": "archive", "fingerprint": ""},
            )

    assert "知らない状態です" in response.text
    assert await BoardLaneStore(db_path=temp_db_path).read_lanes() == {}


@pytest.mark.asyncio
async def test_a_cross_site_post_is_refused(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=_adapter()):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.post(
                "/dashboard/decisions/_lane",
                data={"item_key": "k", "lane": "doing", "fingerprint": ""},
                headers={"Sec-Fetch-Site": "cross-site"},
            )

    assert "別サイトからの操作" in response.text
    assert await BoardLaneStore(db_path=temp_db_path).read_lanes() == {}


@pytest.mark.asyncio
async def test_a_lane_move_lands_and_the_whole_board_comes_back(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)
    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=_adapter(
             threads={"p": [_thread()]})):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.post(
                "/dashboard/decisions/_lane",
                data={
                    "item_key": "decision:p:T-1",
                    "lane": "doing",
                    "fingerprint": "msg-9",
                },
            )

    lanes = await BoardLaneStore(db_path=temp_db_path).read_lanes()
    assert lanes["decision:p:T-1"]["lane"] == "doing"
    # The response is the whole list (tabs + rows), not one card: a move
    # changes which tab the item is under, so the counts must redraw too.
    assert 'data-tab="new"' in response.text
    assert 'data-tab="parked"' in response.text
    # The item left 未対応 (the tab the form was on) ...
    assert 'data-key="decision:p:T-1"' not in response.text
    # ... and the detail pane, which does not poll, is told to redraw.
    assert response.headers.get("HX-Trigger") == "inbox-detail-refresh"


# --- routing --------------------------------------------------------------


def test_the_board_owns_the_decisions_index_and_nothing_else_does():
    """The 302 stub is gone. Two handlers on one path would make the winner
    depend on registration order -- an invisible fact."""
    app = create_app()

    assert sole_handler(app, "GET", "/dashboard/decisions") == (
        "magickit.web.board.board_page"
    )


async def _board_page_html(settings: Settings) -> str:
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    with patch.object(board, "get_settings", return_value=settings):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.get("/dashboard/decisions")
    assert response.status_code == 200
    return response.text


@pytest.mark.asyncio
async def test_board_polls_at_the_configured_interval(temp_db_path):
    html = await _board_page_html(_settings(temp_db_path, board_ui_poll_seconds=45))

    assert 'hx-trigger="load, every 45s[!window.__inboxBusy], inbox-refresh"' in html


@pytest.mark.asyncio
async def test_board_polls_every_20s_by_default(temp_db_path):
    html = await _board_page_html(_settings(temp_db_path))

    assert 'hx-trigger="load, every 20s[!window.__inboxBusy], inbox-refresh"' in html


def test_zero_ui_poll_seconds_is_refused(temp_db_path):
    """``every 0s`` would have each open tab re-render back to back."""
    with pytest.raises(ValueError, match="board_ui_poll_seconds"):
        _settings(temp_db_path, board_ui_poll_seconds=0)


def test_the_board_fragments_do_not_collide_with_the_judgement_page():
    """`/_board` is one segment, `/{project}/{thread_id}` is two."""
    app = create_app()
    table = route_table(app)

    assert table[("GET", "/dashboard/decisions/_board")] == [
        "magickit.web.board.board_fragment"
    ]
    assert table[("POST", "/dashboard/decisions/_lane")] == [
        "magickit.web.board.board_set_lane"
    ]
    assert table[("GET", "/dashboard/decisions/{project}/{thread_id}")] == [
        "magickit.web.decisions.decision_page"
    ]


# --- rendering ------------------------------------------------------------


@pytest.mark.asyncio
async def test_nothing_on_the_page_moves_an_item_into_done(temp_db_path, monkeypatch):
    """The refusal in the handler is a rule; this is the same rule expressed
    as structure -- no button anywhere posts ``lane=done``."""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)
    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    board._forget_cache()
    with patch.object(board, "get_settings", return_value=settings),          patch.object(board, "ChatroomAdapter", return_value=_adapter(
             threads={"p": [_thread()]})),          patch.object(board.chatroom_tools, "_adapter", return_value=_adapter(
             threads={"p": [_thread()]})):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            html = (await client.get("/dashboard/decisions/_board")).text
            html += (
                await client.get("/dashboard/decisions/_item?key=decision:p:T-1")
            ).text

    lanes = set(re.findall(r'"lane": "([^"]+)"', html))
    assert lanes == {"doing", "parked"}  # 未対応の項目: 対応中 / 保留 だけ
    assert "done" not in lanes


@pytest.mark.asyncio
async def test_a_title_carrying_html_is_escaped(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, question="<script>alert(1)</script>")
    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    adapter = _adapter(
        threads={"p": [_thread(title="<img src=x onerror=alert(1)>")]}
    )
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=adapter):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            html = (await client.get("/dashboard/decisions/_board")).text

    assert "<img src=x" not in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;img src=x" in html


@pytest.mark.asyncio
async def test_an_unvouched_move_records_no_actor(temp_db_path, monkeypatch):
    """"nobody named themselves" and "someone named `unknown`" are different.

    `identity.tailnet_name` falls back to the literal "unknown", which would
    print on the card as 「対応中へ たった今（unknown）」 -- a name that is
    not a name.
    """
    _no_deploys(monkeypatch)
    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=_adapter()):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            await client.post(
                "/dashboard/decisions/_lane",
                data={"item_key": "k", "lane": "doing", "fingerprint": ""},
            )

    lanes = await BoardLaneStore(db_path=temp_db_path).read_lanes()
    assert lanes["k"]["moved_by"] is None


def test_cards_are_ordered_oldest_first_within_a_kind():
    """The board exists to stop things rotting, so what has waited longest
    is what you see first. New arrivals are visible from the count and from
    the age printed on every card."""
    def _card(kind, minutes):
        return board.Card(
            key=f"{kind}:{minutes}", kind=kind, title="t", href="#",
            since=NOW - timedelta(minutes=minutes),
        )

    cards = [
        _card("decision", 10),
        _card("loop", 9999),
        _card("decision", 5000),
        _card("deploy", 1),
    ]
    cards.sort(key=board._sort_key)

    assert [c.key for c in cards] == [
        "deploy:1",        # 承認は本番が止まって待っている種類 ∴ 先頭
        "decision:5000",   # 判断は古い順
        "decision:10",
        "loop:9999",
    ]


def test_a_card_with_no_timestamp_sorts_last_rather_than_first():
    """Unreadable is not "just now" and not "ancient"."""
    dated = board.Card(key="a", kind="decision", title="t", href="#", since=NOW)
    undated = board.Card(key="b", kind="decision", title="t", href="#")

    cards = [undated, dated]
    cards.sort(key=board._sort_key)

    assert [c.key for c in cards] == ["a", "b"]


def test_a_loop_card_does_not_print_its_project_twice():
    """The loop card's title *is* the project name."""
    card = board.Card(
        key="loop:p", kind="loop", title="p", href="/dashboard",
        project="p", detail="停止疑い · 返答待ち 2",
    )

    assert card.subline == "停止疑い · 返答待ち 2"


def test_a_decision_card_keeps_the_project_in_its_subline():
    """There the title is the thread's, so the project is new information."""
    card = board.Card(
        key="decision:p:T-1", kind="decision", title="スレッドのタイトル",
        href="#", project="p",
    )

    assert card.subline == "p"


# --- カードから次の一手へ行けること --------------------------------------
#
# 板は「何が待っているか」までしか答えない ∴ 行き止まりのカードは、読んだ
# 人にもう一度どこかを探させる。飛び先が **正しい先を指していること** と、
# 指す根拠が無いときに **推測しないこと** の両方をここで留める。


@pytest.mark.asyncio
async def test_a_decision_card_links_to_the_pr_its_material_names(
    temp_db_path, monkeypatch
):
    """材料が PR を名指していれば、その PR へ 1 クリックで行ける。

    専用の欄は無く、``question`` の本文に混ざって来る (実測 57 件中 26 件)。
    """
    _no_deploys(monkeypatch)
    await _put_material(
        temp_db_path,
        question="SpirrowGames/spirrow-magickit#50 の pin で十分ですか",
    )
    adapter = _adapter(threads={"p": [_thread()]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    (link,) = card.links
    assert link.href == "https://github.com/SpirrowGames/spirrow-magickit/pull/50"
    assert link.label == "PR #50"
    assert link.external is True


@pytest.mark.asyncio
async def test_a_decision_with_no_pr_gets_no_pr_link(temp_db_path, monkeypatch):
    """PR が無い判断のほうが多い。**無いものを推測しない。**

    ここで「たぶんこのリポジトリだろう」と番号を作ると、板は存在しない
    PR を指し、押した人はそれが板の間違いだと分からない。
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, question="どちらにしますか")
    adapter = _adapter(threads={"p": [_thread()]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    assert card.links == []


@pytest.mark.asyncio
async def test_the_material_wins_over_a_stale_pr_in_the_thread_title(
    temp_db_path, monkeypatch
):
    """題名は古い PR を名指したまま残るが、材料は駐機のたびに書き直る。"""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, question="SpirrowGames/r#2 でどうですか")
    adapter = _adapter(threads={"p": [_thread(title="SpirrowGames/r#1 の件")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    assert card.links[0].href.endswith("/pull/2")


@pytest.mark.asyncio
async def test_a_deploy_card_links_to_its_own_row_not_the_top_of_the_list(
    temp_db_path, monkeypatch
):
    """承認ボタンは行の中にある ∴ 一覧の頭に落とすと board から来た意味が無い。"""
    request = records.DeployRequest(
        request_id="abc123",
        target="spirrow-prismind",
        requested_by="loop",
        reason="merged",
        created_at=_ago(5),
        status=records.STATUS_PENDING,
    )
    store = AsyncMock()
    store.list_requests = lambda **_: [request]
    monkeypatch.setattr(records, "get_store", lambda: store)
    adapter = _adapter(summaries={"items": []})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    assert card.href == "/dashboard/deploys#deploy-abc123"


@pytest.mark.asyncio
async def test_a_held_loop_is_not_an_inbox_item(temp_db_path, monkeypatch):
    """HOLD は人が意図して止めたもの。判断待ちではない ∴ 停止ページが出す。"""
    _no_deploys(monkeypatch)
    adapter = _adapter(
        summaries={"items": [_summary(project="spirrow-mindwire")]},
        control={
            "desired_state": "hold",
            "configured": True,
            "observed_state": "hold",
            "observed_at": _ago(1),
        },
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []
    (row,) = context["loop_rows"]
    assert row.status == "held"


def test_the_board_and_the_ledger_agree_on_what_a_pr_reference_is():
    """PR の指し方を板が別に定義していないこと。

    2 箇所で定義すると、ledger が PR と認めない文字列を板が PR として
    指す (あるいはその逆) が起こる。板は ``parse_pr_ref`` を呼ぶだけ。
    """
    from magickit.mcp import pr_gate_ledger

    assert board.parse_pr_ref is pr_gate_ledger.parse_pr_ref
    assert board._pr_link("no pr here") is None
    assert board._pr_link("https://github.com/o/r/pull/7").href == (
        "https://github.com/o/r/pull/7"
    )


# --- 「僕の番」の 3 条件 --------------------------------------------------
#
# 鮮度だけを見ていた頃、本番の板は判断カード 5 枚のうち **1 枚しか本当に
# 僕の番ではなかった** (2026-09-14 実測)。落ちていたのは下の 2 つで、どちらも
# 判断ページは最初から持っていた ∴ 板を開いて飛んだ先が「判断待ちでは
# ありません」と答える、という形で両者は食い違っていた。


@pytest.mark.asyncio
async def test_a_resolved_thread_is_not_a_card_even_though_it_is_fresh(
    temp_db_path, monkeypatch
):
    """鮮度では resolved が**構造的に**落ちない。

    スレッドを解決した msg がそのまま末尾になる (``resolved_by_msg ==
    last_msg_id``) ので、``head == last_msg_id`` は永久に真のまま。本番で
    `T-gate-bootstrap-close-retried-on-resolved-thread` が 8 日間そうやって
    居座った。落とす根拠は status であって鮮度ではない。
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(
        threads={"p": [_thread(last_msg_id="msg-9", status="resolved",
                               resolved_by_msg="msg-9")]}
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []


@pytest.mark.asyncio
async def test_superseded_is_closed_too(temp_db_path, monkeypatch):
    """``_thread_write_state`` の closed は 2 値。片方だけ塞がない。"""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9",
                                              status="superseded")]})

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []


@pytest.mark.asyncio
async def test_a_thread_handed_to_the_implementer_is_still_my_card(
    temp_db_path, monkeypatch
):
    """``NEXT: Heisenberg`` は「Heisenberg の番」ではない。

    mindwire の ``guard_proposer_to_implementer`` (guard (i)) は、非 human
    の著者から implementer への handoff を **design→implement の Tier-C
    ゲート**として人に差し戻す ∴ conductor は ``StopReason.HUMAN`` で
    止まり、だからこそ材料が push されてくる。

    2026-09-14 に一度これを ``_is_parked_to_human`` で落とす実装を入れ、
    **本物の判断待ちを 3 件消した**。このテストはその再発を止めるためのもの。
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(
        threads={"p": [_thread(last_msg_id="msg-9")]},
        messages={"T-1": [_parked("msg-9", to="Heisenberg")]},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert [c.key for c in _cards(context)] == ["decision:p:T-1"]


@pytest.mark.asyncio
async def test_a_message_with_no_handoff_at_all_is_still_my_card(
    temp_db_path, monkeypatch
):
    """宛先が付いていないこと自体は「僕の番ではない」の根拠にならない。"""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(
        threads={"p": [_thread(last_msg_id="msg-9")]},
        messages={"T-1": [_parked("msg-9", to=None)]},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert [c.key for c in _cards(context)] == ["decision:p:T-1"]


@pytest.mark.asyncio
async def test_my_own_decide_at_the_tail_is_not_a_card(temp_db_path, monkeypatch):
    """答えた後にスレッドが動いていないと、材料は鮮度を保ったまま残る。

    鮮度だけでは落ちない ∴ 「僕が既に答えた」は別に見る必要がある。落とす
    のはこの 1 形だけで、「誰に宛てられているか」ではない。
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(
        threads={"p": [_thread(last_msg_id="msg-9")]},
        messages={"T-1": [_my_decide("msg-9")]},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert _cards(context) == []


@pytest.mark.asyncio
async def test_an_agents_decide_is_not_my_decide(temp_db_path, monkeypatch):
    """``type=decide`` だけでは足りない。**著者が human** であること。"""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(
        threads={"p": [_thread(last_msg_id="msg-9")]},
        messages={"T-1": [_parked("msg-9", author="Bohr", type="decide")]},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert [c.key for c in _cards(context)] == ["decision:p:T-1"]


@pytest.mark.asyncio
async def test_an_unreadable_parked_msg_keeps_the_card(temp_db_path, monkeypatch):
    """**読めなかったら残す。** ここだけ倒す向きが逆。

    答えたと分かることと、確認できないことは別。後者で消すと「僕への依頼が
    黙って board から消える」という、この板が存在する理由そのものを壊す。
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(
        threads={"p": [_thread(last_msg_id="msg-9")]},
        messages={"T-1": {"error_type": "Unreachable", "error": "conclair down"}},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert [c.key for c in _cards(context)] == ["decision:p:T-1"]


@pytest.mark.asyncio
async def test_the_done_column_does_not_claim_a_thread_advanced_when_it_did_not(
    temp_db_path, monkeypatch
):
    """答えたまま止まったカードに「スレッドが進みました」と書かない。"""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    store = BoardLaneStore(db_path=temp_db_path)
    await store.touch_seen([
        SeenItem(item_key="decision:p:T-1", kind="decision", title="t",
                 project="p", thread_id="T-1", href="#"),
    ])
    adapter = _adapter(
        threads={"p": [_thread(last_msg_id="msg-9")]},
        messages={"T-1": [_my_decide("msg-9")]},
    )

    context = await _collect(adapter, _settings(temp_db_path))

    reasons = {c.key: c.reason for c in context["done"]}
    assert reasons["decision:p:T-1"] == (
        "あなたが回答済みです（決裁がスレッドの末尾にあります）"
    )


def test_the_board_and_the_decision_page_share_both_predicates():
    """板がこの 2 つを別に実装していないこと。

    かつて板は鮮度だけを持ち、docstring に「判断ページと同じ規則」と
    書いていた。同じと書いてある規則は、同じ関数であるべき。
    """
    from magickit.web import decisions as decisions_module

    assert board.decisions._is_human_decide is decisions_module._is_human_decide
    assert board.decisions._thread_write_state is decisions_module._thread_write_state


# --- 停止理由をカードに出す ----------------------------------------------
#
# 材料が来ていること自体は「conductor が人で止まった」までしか言わない。
# Tier-C の判断依頼と、ラウンド上限に当たっただけの異常が同じ顔で並ぶと、
# 板は「何を待たれているか」を答えなくなる。


@pytest.mark.asyncio
async def test_a_known_stop_reason_is_translated_on_the_card(
    temp_db_path, monkeypatch
):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9", stop_reason="human")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    assert card.detail == "人の判断で停止"
    assert card.subline == "p · 人の判断で停止"


@pytest.mark.asyncio
async def test_an_anomaly_reads_differently_from_a_decision(
    temp_db_path, monkeypatch
):
    """``round_cap`` は判断依頼ではない。同じ文言にしたら足した意味が無い。"""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9", stop_reason="round_cap")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    assert card.detail == "ラウンド上限"


@pytest.mark.asyncio
async def test_an_unknown_reason_is_shown_verbatim_not_dropped(
    temp_db_path, monkeypatch
):
    """語彙の持ち主は mindwire ∴ 知らない値は訳さず**そのまま出す**。

    黙って捨てると、mindwire が ``StopReason`` を足した日に板は理由が
    無いふりをする。読めない語が出るほうが、理由が消えるより良い。
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9", stop_reason="brand_new_reason")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    assert card.detail == "brand_new_reason"


@pytest.mark.asyncio
async def test_a_material_with_no_reason_says_nothing_rather_than_unknown(
    temp_db_path, monkeypatch
):
    """field ができる前に保存された材料 (本番に 57 行) がこれ。

    「不明」と書かない —— 理由が不明なのではなく、この材料には理由が
    付いていない。副題は project だけに戻る。
    """
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})

    context = await _collect(adapter, _settings(temp_db_path))

    (card,) = _cards(context)
    assert card.detail == ""
    assert card.subline == "p"


def test_the_board_does_not_parse_the_signature_for_a_reason():
    """``signature`` は spec §1.1 が「parse しない」と書いている欄。

    実際には ``<reason>:<msg_id>`` で届くので取り出せてしまうが、取り出せる
    ことと取り出してよいことは別。理由は ``stop_reason`` から読む。
    """
    assert board._stop_reason_label({"signature": "human:msg-9"}) == ""
    assert board._stop_reason_label({"stop_reason": "human"}) == "人の判断で停止"


# --- parked lane (spec S5 §2.1.2, thread T-board-parked-lane-from-stop-marker)
# 分類は mindwire が行い、板は受け取って表示するだけ。D7 の不変条件
# (Tier-C は必ず「判断」) は受け取る側でも守る。


async def _one_card(temp_db_path, monkeypatch, **material):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9", **material)
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})
    context = await _collect(adapter, _settings(temp_db_path))
    (card,) = _cards(context)
    return card


@pytest.mark.asyncio
async def test_misroute_gets_its_own_badge_and_a_chatroom_link(
    temp_db_path, monkeypatch
):
    """テスト 1a: 宛先誤りは「判断」ではない。次の一手は宛先の付け直し。"""
    card = await _one_card(temp_db_path, monkeypatch, parked_lane="misroute")

    assert card.kind == "decision"  # key / lane 行 / 完了列は共有のまま
    assert card.key == "decision:p:T-1"
    assert card.kind_label == "宛先誤り"
    assert card.note == "どちらにしますか"
    assert any(
        link.href == "/dashboard/chatroom?project=p&thread=T-1" for link in card.links
    )


@pytest.mark.asyncio
async def test_operator_work_shows_the_task_as_its_note(temp_db_path, monkeypatch):
    """テスト 1b: operator 作業のバッジは「作業」、note は operator_task。"""
    card = await _one_card(
        temp_db_path,
        monkeypatch,
        parked_lane="operator_work",
        operator_task="merge 済み PR のブランチを消す",
    )

    assert card.kind_label == "作業"
    assert card.note == "merge 済み PR のブランチを消す"
    assert card.note_full == "merge 済み PR のブランチを消す"


@pytest.mark.asyncio
async def test_operator_work_with_only_the_task_is_not_material_less(temp_db_path, monkeypatch):
    """A-6 (T-human-work-labels-and-discretion-precedents): head + lane +
    operator_task だけの材料でも、カードは文面を出し「判断材料なし」にしない。"""
    card = await _one_card(
        temp_db_path,
        monkeypatch,
        parked_lane="operator_work",
        question="",
        operator_task="GitHub の branch protection に required check を足す",
    )

    assert card.note == "GitHub の branch protection に required check を足す"
    assert "判断材料なし" not in (card.detail or "")
    assert card.has_material is True


@pytest.mark.asyncio
async def test_operator_work_without_a_task_falls_back_to_the_question(
    temp_db_path, monkeypatch
):
    card = await _one_card(temp_db_path, monkeypatch, parked_lane="operator_work")

    assert card.kind_label == "作業"
    assert card.note == "どちらにしますか"


@pytest.mark.asyncio
async def test_a_protocol_violation_is_a_decision_whatever_the_lane_says(
    temp_db_path, monkeypatch
):
    """テスト 2 (D7 の不変条件): protocol_violation=true は lane より強い。

    Tier-C を ``NEXT: operator`` に渡そうとした駐機は、宛先がどう書かれて
    いても判断を待っている。lane を先に見ると Tier-C が判断の外に漏れる。
    """
    for lane in ("misroute", "operator_work"):
        card = await _one_card(
            temp_db_path, monkeypatch, parked_lane=lane, protocol_violation=True
        )
        assert card.kind_label == "判断", lane
        assert card.ask == board.ASK_DECISION
        assert "protocol 違反" in card.detail


@pytest.mark.asyncio
async def test_no_lane_reads_as_a_decision_with_nothing_added(
    temp_db_path, monkeypatch
):
    """テスト 3a: lane の無い材料 (land 前に保存された行) は今と同じ「判断」。"""
    card = await _one_card(temp_db_path, monkeypatch)

    assert card.kind_label == "判断"
    assert card.detail == ""


@pytest.mark.asyncio
async def test_an_unknown_lane_is_a_decision_and_shown_verbatim(
    temp_db_path, monkeypatch
):
    """テスト 3b: 知らない値は「判断」に倒し、token をそのまま副題に出す。"""
    card = await _one_card(
        temp_db_path, monkeypatch, parked_lane="brand_new", stop_reason="human"
    )

    assert card.kind_label == "判断"
    assert card.detail == "人の判断で停止 · brand_new"


def test_decision_ask_is_fail_closed_on_a_non_boolean_violation():
    """``is True`` で見る: 真偽値以外は lane に従うが、違反扱いにも外しにもしない。

    PUT は JSON boolean 以外を 400 で弾くのでここには来ない。来たとしても
    lane が decision / 未知なら判断のまま。
    """
    assert board._decision_ask({"parked_lane": None, "protocol_violation": False}) == (
        board.ASK_DECISION,
        "",
    )
    assert board._decision_ask({"parked_lane": "decision"}) == (board.ASK_DECISION, "")


def test_asks_sort_decision_then_merge_then_work_then_loop_then_misroute():
    """並び順: 判断は deploy の次、作業はマージの下、宛先誤りは一番下。"""
    t = datetime(2026, 9, 1, tzinfo=UTC)

    def card(key, kind, ask=None):
        return board.Card(key=key, kind=kind, title=key, href="/", since=t, ask=ask)

    cards = [
        card("misroute", "decision", board.ASK_MISROUTE),
        card("loop", "loop"),
        card("work", "decision", board.ASK_OPERATOR_WORK),
        card("merge", "merge"),
        card("decision", "decision", board.ASK_DECISION),
        card("deploy", "deploy"),
    ]
    cards.sort(key=board._sort_key)

    assert [c.key for c in cards] == [
        "deploy", "decision", "merge", "work", "loop", "misroute",
    ]


@pytest.mark.asyncio
async def test_the_ask_badge_is_what_the_board_page_prints(
    temp_db_path, monkeypatch
):
    """テンプレートが ``kind`` ではなく ask のバッジを出していること。"""
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path, head="msg-9", parked_lane="misroute")
    adapter = _adapter(threads={"p": [_thread(last_msg_id="msg-9")]})

    settings = _settings(temp_db_path)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=adapter):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            html = (await client.get("/dashboard/decisions/_board")).text

    # 宛先誤りは「人手タスク」に入る (人が宛先を付け直すまで進まない)。
    assert 'class="type-badge type-human_task"' in html
    assert ">人手タスク<" in html
