"""The やること inbox (``/dashboard/decisions``) after the 2026-12 redesign.

What the inbox claims, and what is pinned here:

- **Only what waits on a person.** 判断 / 人手タスク / merge 待ち. A loop that
  stopped moving is not a person's decision and lives on the 停止 page.
- **Tabs and filters cut one list.** 未対応 / 対応中 / 保留 / 完了 by state,
  then type and project. Counts are taken after the *other* axis' filter, so a
  number and the list behind it never disagree.
- **The detail only shows what the material says.** Options, 推奨 and the
  question come from a fresh material; nothing is guessed when there is none.
- **「裁定を投稿」 cannot be pressed before an option is chosen.** The button is
  rendered disabled; ``inbox.js`` enables it on a checked option (or, for an
  item with no options, on a non-empty 補足).
- The post goes through the decision page's own route (``_decision_form=1``)
  and comes back to the inbox only through ``_return_to`` = the inbox URL.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
import pytest

from magickit.config import Settings
from magickit.core import board_lanes
from magickit.core.board_lanes import BoardLaneStore
from magickit.core.stop_ledger import StopLedgerStore
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import board, chatroom_writes, decisions, nav, stops_view
from tests.unit.test_board import (
    NOW,
    _adapter,
    _ago,
    _collect,
    _FrozenClock,
    _no_deploys,
    _put_material,
    _settings,
    _summary,
    _thread,
)

STATIC = Path(board.__file__).resolve().parent.parent / "static"


@pytest.fixture(autouse=True)
def _one_clock(monkeypatch):
    monkeypatch.setattr(board, "datetime", _FrozenClock)
    monkeypatch.setattr(board_lanes, "datetime", _FrozenClock)
    board._forget_cache()
    stops_view._CACHE = None
    yield
    board._forget_cache()


OPTIONS = [
    {"id": "A", "label": "今のまま進める", "gain": "速い", "loss": "後で直す"},
    {"id": "B", "label": "設計を見直す", "gain": "きれい", "loss": "2 日遅れる"},
]


async def _seed(temp_db_path, isolated_material_store, **kw):
    """The board reads the db_path store; the detail reads the decision page's
    store (patched per test by conftest). Seed both with the same material."""
    await _put_material(temp_db_path, **kw)
    store = isolated_material_store()
    await store.put_material(
        project=kw.get("project", "p"),
        thread_id=kw.get("thread_id", "T-1"),
        head_msg_id=kw.get("head", "msg-9"),
        signature=None,
        question=kw.get("question", "どちらにしますか"),
        stop_reason=None,
        parked_lane=kw.get("parked_lane"),
        operator_task=kw.get("operator_task"),
        protocol_violation=None,
        options=kw.get("options"),
        recommendation=kw.get("recommendation"),
        recommendation_reason=None,
        unknowns=None,
    )


# --- the list: what is in it ------------------------------------------------


@pytest.mark.asyncio
async def test_a_stalled_loop_never_reaches_the_inbox(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)
    adapter = _adapter(
        summaries={"items": [_summary("p", last_activity_at=_ago(600))]},
        threads={"p": [_thread()]},
        control={
            "desired_state": "run", "configured": True,
            "observed_state": "run", "observed_at": _ago(600),
        },
    )

    context = await _collect(adapter, _settings(temp_db_path))

    assert [c.inbox_type for c in context["items"]] == ["decision"]
    assert [r.status for r in context["loop_rows"]] == ["stalled"]


def test_every_card_kind_has_a_place_or_is_explicitly_excluded():
    assert board.inbox_type_of("decision", "decision") == "decision"
    assert board.inbox_type_of("decision", None) == "decision"
    assert board.inbox_type_of("deploy", None) == "decision"
    assert board.inbox_type_of("decision", "operator_work") == "human_task"
    assert board.inbox_type_of("decision", "misroute") == "human_task"
    assert board.inbox_type_of("summon", None) == "human_task"
    assert board.inbox_type_of("decision", "merge_wait") == "merge_wait"
    assert board.inbox_type_of("merge", None) == "merge_wait"
    assert board.inbox_type_of("loop", None) is None


def test_merge_wait_is_a_known_lane_but_a_violation_still_wins():
    assert board._decision_ask({"parked_lane": "merge_wait"}) == ("merge_wait", "")
    assert board._decision_ask(
        {"parked_lane": "merge_wait", "protocol_violation": True}
    )[0] == "decision"


# --- tabs and filters --------------------------------------------------------


def _card(key, *, lane="new", ask=None, kind="decision", project="p"):
    card = board.Card(key=key, kind=kind, title=key, href="#", ask=ask, project=project)
    card.lane = lane
    return card


def _done(key, *, kind="decision", project="p"):
    return board.DoneCard(
        key=key, kind=kind, title=key, href="#", last_seen_at=None,
        reason="r", project=project,
    )


CONTEXT = {
    "items": [
        _card("d1"),
        _card("d2", project="q"),
        _card("w1", ask="operator_work"),
        _card("m1", ask="merge_wait", lane="doing"),
        _card("x1", ask="decision", lane="parked", project="q"),
    ],
    "done": [_done("old1"), _done("old2", kind="merge", project="q")],
}


def test_the_new_tab_is_the_default_and_counts_every_tab():
    view = board.inbox_view(CONTEXT)

    assert view["tab"] == "new"
    assert [r.key for r in view["rows"]] == ["d1", "d2", "w1"]
    assert view["tab_counts"] == {"new": 3, "doing": 1, "parked": 1, "done": 2}


def test_a_type_filter_narrows_the_rows_and_the_tab_counts():
    view = board.inbox_view(CONTEXT, type_="human_task")

    assert [r.key for r in view["rows"]] == ["w1"]
    assert view["tab_counts"] == {"new": 1, "doing": 0, "parked": 0, "done": 0}
    # The type options count the current tab, before the type filter.
    assert view["type_counts"] == {"decision": 2, "human_task": 1, "merge_wait": 0}


def test_a_project_filter_narrows_rows_tabs_and_types():
    view = board.inbox_view(CONTEXT, project="q")

    assert [r.key for r in view["rows"]] == ["d2"]
    assert view["tab_counts"] == {"new": 1, "doing": 0, "parked": 1, "done": 1}
    assert view["projects"] == ["p", "q"]


def test_the_done_tab_lists_done_items_by_type():
    view = board.inbox_view(CONTEXT, tab="done", type_="merge_wait")

    assert [r.key for r in view["rows"]] == ["old2"]


def test_unknown_values_fall_back_instead_of_emptying_the_list():
    view = board.inbox_view(CONTEXT, tab="archive", type_="bogus", project="nope")

    assert (view["tab"], view["type"], view["project"]) == ("new", "", "")
    assert len(view["rows"]) == 3


@pytest.mark.asyncio
async def test_the_list_route_reads_tab_and_filters_from_the_query(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)
    await BoardLaneStore(db_path=temp_db_path).set_lane(
        item_key="decision:p:T-1", lane="parked", fingerprint="msg-9", actor="t"
    )
    adapter = _adapter(threads={"p": [_thread()]})
    settings = _settings(temp_db_path)

    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=adapter):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            new = (await client.get("/dashboard/decisions/_board")).text
            parked = (await client.get("/dashboard/decisions/_board?tab=parked")).text

    assert "いま未対応のものはありません" in new
    assert 'class="empty-ok"' in new
    assert 'data-key="decision:p:T-1"' in parked
    assert 'class="inbox-tab is-active"' in parked and 'data-tab="parked"' in parked


# --- the detail ----------------------------------------------------------------


async def _detail(temp_db_path, key="decision:p:T-1", *, adapter=None, messages=None):
    settings = _settings(temp_db_path)
    adapter = adapter or _adapter(threads={"p": [_thread()]}, messages=messages)
    thread_payload = {
        "thread": _thread(),
        "messages": messages
        or [{"msg_id": "msg-9", "author": "Bohr", "type": "report",
             "content": "どちらにしますか\n\nNEXT: human"}],
    }
    detail_adapter = _adapter(threads={"p": [_thread()]})
    detail_adapter.get_thread.side_effect = None
    detail_adapter.get_thread.return_value = thread_payload

    async def _found(name, **_):
        return chatroom_tools._IdentityLookup(
            unavailable_reason=None, found=True, allowed_roles=()
        )

    with patch.object(board, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=adapter), \
         patch.object(chatroom_tools, "_adapter", return_value=detail_adapter), \
         patch.object(decisions, "_resolve_identity", side_effect=_found):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            return (await client.get(f"/dashboard/decisions/_item?key={key}")).text


@pytest.mark.asyncio
async def test_the_detail_shows_options_with_the_recommendation_badge(
    temp_db_path, monkeypatch, isolated_material_store
):
    _no_deploys(monkeypatch)
    await _seed(
        temp_db_path, isolated_material_store, options=OPTIONS, recommendation="B"
    )

    html = await _detail(temp_db_path)

    assert "何を聞かれているか" in html and "どちらにしますか" in html
    # 2 つの選択肢 + 「選択肢を選ばずに自由記述だけで送る」(判断ページと同じ)。
    assert html.count('name="content"') == 3
    assert html.count(">推奨<") == 1
    assert html.index("設計を見直す") < html.index(">推奨<")  # 推奨は B に付く
    assert 'value="A: 今のまま進める"' in html
    # 同じ投稿経路 (判断ページの opt-in) を通る。
    assert 'action="/ui/projects/p/threads/T-1/messages"' in html
    assert 'name="_decision_form" value="1"' in html
    assert 'name="_return_to" value="/dashboard/decisions"' in html
    assert "<code>T-1</code>" in html and "<code>msg-9</code>" in html


def _form_of(html: str) -> str:
    start = html.index('<form method="post"')
    return html[start : html.index("</form>", start) + len("</form>")]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [OPTIONS, None])
async def test_the_detail_draws_the_same_judgement_as_the_decision_page(
    temp_db_path, monkeypatch, isolated_material_store, options
):
    """Takahito 2026-12-06:「右側に出る判断詳細は独立した判断ページと同じ内容にして」。

    材料の表示からフォームの最後まで、判断ページと 1 バイトも違わない
    (同じ context 関数・同じ部品)。
    """
    _no_deploys(monkeypatch)
    await _seed(
        temp_db_path, isolated_material_store, options=options, recommendation="A"
    )
    pane = await _detail(temp_db_path)

    page = await _decision_page(temp_db_path)

    body = page[page.index('<div class="decision-summary-slot">') :]
    shared = body[: body.index("</form>") + len("</form>")]
    assert shared in pane
    assert _form_of(pane) == _form_of(page)


async def _decision_page(temp_db_path, project="p", thread_id="T-1") -> str:
    """The stand-alone decision page, read with the same stand-ins as ``_detail``."""
    detail_adapter = _adapter(threads={"p": [_thread()]})
    detail_adapter.get_thread.side_effect = None
    detail_adapter.get_thread.return_value = {
        "thread": _thread(),
        "messages": [{"msg_id": "msg-9", "author": "Bohr", "type": "report",
                      "content": "どちらにしますか\n\nNEXT: human"}],
    }

    async def _found(name, **_):
        return chatroom_tools._IdentityLookup(
            unavailable_reason=None, found=True, allowed_roles=()
        )

    with patch.object(chatroom_tools, "_adapter", return_value=detail_adapter), \
         patch.object(decisions, "_resolve_identity", side_effect=_found):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            r = await client.get(f"/dashboard/decisions/{project}/{thread_id}")
    assert r.status_code == 200, r.text
    return r.text


@pytest.mark.asyncio
async def test_without_options_nothing_is_guessed(
    temp_db_path, monkeypatch, isolated_material_store
):
    _no_deploys(monkeypatch)
    await _seed(temp_db_path, isolated_material_store, options=None)

    html = await _detail(temp_db_path)

    assert "decision-choice-table" not in html
    assert ">推奨<" not in html
    # 判断ページと同じく「自由記述だけで送る」だけが残り、それが選ばれている。
    sentinel = f'name="content" value="{decisions._FREEFORM_ONLY_VALUE}"'
    assert html.count('name="content"') == 1 and sentinel in html
    assert "checked" in html.split(sentinel)[1].split(">")[0]


@pytest.mark.asyncio
async def test_a_stale_material_lends_nothing_to_the_detail(
    temp_db_path, monkeypatch, isolated_material_store
):
    """The board card is fresh at msg-9; the detail re-reads and finds msg-12."""
    _no_deploys(monkeypatch)
    await _seed(temp_db_path, isolated_material_store, options=OPTIONS, recommendation="A")
    moved = [
        {"msg_id": "msg-12", "author": "Bohr", "type": "report", "content": "x\n\nNEXT: human"}
    ]
    settings = _settings(temp_db_path)
    with patch.object(board, "ChatroomAdapter",
                      return_value=_adapter(threads={"p": [_thread()]})):
        context = await board.collect(settings, now=NOW)
    (card,) = context["items"]
    detail_adapter = _adapter()
    detail_adapter.get_thread.side_effect = None
    detail_adapter.get_thread.return_value = {
        "thread": _thread(last_msg_id="msg-12"), "messages": moved,
    }
    with patch.object(chatroom_tools, "_adapter", return_value=detail_adapter), \
         patch.object(decisions, "_resolve_identity",
                      side_effect=lambda *a, **k: chatroom_tools._IdentityLookup(
                          unavailable_reason=None, found=True, allowed_roles=())):
        d = await board.build_item_detail(card, settings=settings)

    assert d["question"] == ""
    judgement = d["judgement"]
    assert judgement["material_state"] == "stale"
    assert judgement["material"] is None and judgement["choice_options"] == []
    assert judgement["next_hints"] == {}
    assert d["msg_id"] == "msg-12"


@pytest.mark.asyncio
async def test_should_it_have_been_asked_uses_the_existing_label_wire(
    temp_db_path, monkeypatch, isolated_material_store
):
    _no_deploys(monkeypatch)
    await _seed(temp_db_path, isolated_material_store, options=OPTIONS)

    html = await _detail(temp_db_path)

    assert "この件は人に聞くべきだったか" in html
    assert 'name="_esc_target" value="msg-9"' in html
    assert 'name="_esc_label" value="should_ask"' in html
    assert 'name="_esc_label" value="should_not_ask"' in html


@pytest.mark.asyncio
async def test_the_pane_reads_the_material_once(
    temp_db_path, monkeypatch, isolated_material_store
):
    """PR #150 gate round 1 Obj-2: 作業の説明と判断 UI は同じ 1 回の読みから。

    2 回読むと、間で材料が差し替わったとき古い説明の下に新しい選択肢が並ぶ。
    2 回目の読みが別の材料を返すようにしても、画面は 1 回目だけで描かれる。
    """
    _no_deploys(monkeypatch)
    await _seed(temp_db_path, isolated_material_store, options=OPTIONS,
                parked_lane="operator_work")

    def _material(task: str, label: str) -> dict:
        return {
            "head_msg_id": "msg-9", "question": "どちらにしますか",
            "parked_lane": "operator_work", "operator_task": task,
            "options": [{"id": "A", "label": label, "gain": "", "loss": ""}],
            "recommendation": None, "recommendation_reason": None, "unknowns": None,
        }

    load = AsyncMock(side_effect=[
        (_material("古い作業の説明", "古い選択肢"), True),
        (_material("新しい作業の説明", "新しい選択肢"), True),
    ])
    with patch.object(decisions, "_load_material", load):
        html = await _detail(temp_db_path)

    assert load.await_count == 1
    assert "古い作業の説明" in html and "古い選択肢" in html
    assert "新しい" not in html


@pytest.mark.asyncio
async def test_an_operator_task_is_shown_above_the_decision(
    temp_db_path, monkeypatch, isolated_material_store
):
    """人手タスクの作業の説明は判断ページに無い ∴ 判断 UI の上に別に置く。"""
    _no_deploys(monkeypatch)
    await _seed(
        temp_db_path,
        isolated_material_store,
        options=OPTIONS,
        parked_lane="operator_work",
        operator_task="sudo で env を書き換えてください",
    )

    html = await _detail(temp_db_path)

    assert "頼まれている作業" in html
    assert "sudo で env を書き換えてください" in html
    assert html.index("頼まれている作業") < html.index('<form method="post"')


@pytest.mark.asyncio
async def test_the_detail_selects_the_estimated_next_for_the_recommendation(
    temp_db_path, monkeypatch, isolated_material_store, isolate_decision_next_hints
):
    """選択肢ごとの推定を radio に持たせ、まだ選んでいないときは推奨の推定を既定に。"""
    _no_deploys(monkeypatch)
    isolate_decision_next_hints.return_value = {"A": "Heisenberg", "B": "Bohr"}
    await _seed(
        temp_db_path, isolated_material_store, options=OPTIONS, recommendation="A"
    )

    html = await _detail(temp_db_path)

    assert 'id="decision-choice-A"' in html
    a = html.split('id="decision-choice-A"')[1].split(">")[0]
    b = html.split('id="decision-choice-B"')[1].split(">")[0]
    assert 'data-next="Heisenberg"' in a and 'data-next="Bohr"' in b
    assert re.findall(r'<option value="([^"]*)"\s*selected', html) == ["Heisenberg"]
    assert 'data-fallback="Bohr"' in html  # 推定の無い「自由記述だけ」に戻したとき
    assert "選んだ選択肢から推定した担当" in html
    js = (STATIC / "js" / "decision.js").read_text(encoding="utf-8")
    assert "data-touched" in js and "data-next" in js


@pytest.mark.asyncio
async def test_not_the_humans_turn_shows_a_note_and_no_form(
    temp_db_path, monkeypatch, isolated_material_store
):
    _no_deploys(monkeypatch)
    await _seed(temp_db_path, isolated_material_store, options=OPTIONS)
    settings = _settings(temp_db_path)
    with patch.object(board, "ChatroomAdapter",
                      return_value=_adapter(threads={"p": [_thread()]})):
        context = await board.collect(settings, now=NOW)
    (card,) = context["items"]
    detail_adapter = _adapter()
    detail_adapter.get_thread.side_effect = None
    detail_adapter.get_thread.return_value = {
        "thread": _thread(last_msg_id="msg-12"),
        "messages": [{"msg_id": "msg-12", "author": "Bohr", "type": "handoff",
                      "content": "x\n\nNEXT: Heisenberg",
                      "next_participant": "Heisenberg"}],
    }
    with patch.object(chatroom_tools, "_adapter", return_value=detail_adapter):
        d = await board.build_item_detail(card, settings=settings)

    assert d["judgement"] is None
    assert "人の番ではない" in d["form_note"]


@pytest.mark.asyncio
async def test_a_done_item_shows_why_it_left(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await BoardLaneStore(db_path=temp_db_path).touch_seen(
        [board_lanes.SeenItem(
            item_key="decision:p:T-7", kind="decision", title="終わった件",
            project="p", thread_id="T-7", href="/dashboard/decisions/p/T-7",
        )]
    )

    html = await _detail(temp_db_path, key="decision:p:T-7")

    assert "やることから外れた理由" in html
    assert "裁定を投稿" not in html
    assert "hx-post" not in html


@pytest.mark.asyncio
async def test_an_unknown_key_says_it_is_not_in_the_list(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    html = await _detail(temp_db_path, key="decision:p:nope")

    assert "いまの一覧にありません" in html


# --- return to the inbox after posting -------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("/dashboard/decisions", "/dashboard/decisions"),
        (
            "/dashboard/decisions?tab=doing&type=decision",
            "/dashboard/decisions?tab=doing&type=decision",
        ),
        ("", None),
        (None, None),
        ("https://evil.example/dashboard/decisions", None),
        ("//evil.example/dashboard/decisions", None),
        ("/dashboard/decisions/p/T-1", None),
        ("/ui/projects/p", None),
        ("/dashboard/decisions?x=\r\nSet-Cookie: a=b", None),
        ("/dashboard/decisions?x=" + chr(92) + "evil", None),
    ],
)
def test_return_to_only_accepts_the_inbox(value, expected):
    assert chatroom_writes._safe_return_to(value) == expected


# --- the sidebar counts ------------------------------------------------------


def _nav_adapter():
    """p: waiting on a decision. s: stalled (10h). h: held (not counted)."""
    adapter = _adapter(
        summaries={"items": [
            _summary("p"),
            _summary("s", last_activity_at=_ago(600)),
            _summary("h", last_activity_at=_ago(600)),
        ]},
        threads={"p": [_thread()]},
    )

    async def _control(*, project):
        if project == "h":
            return {"desired_state": "hold", "configured": True,
                    "observed_state": "hold", "observed_at": _ago(600)}
        idle = 600 if project == "s" else 1
        return {"desired_state": "run", "configured": True,
                "observed_state": "run", "observed_at": _ago(idle)}

    adapter.get_loop_control.side_effect = _control
    return adapter


async def _ledger(db_path, units):
    await StopLedgerStore(db_path, clock=lambda: NOW).replace(
        "sg-tomtebo-01",
        {
            "schema": 1, "generated_at": "2026-09-02T12:00:00Z", "stale_after_seconds": 2700,
            "stops": [
                {"unit": u, "since": "2026-09-02T09:00:00Z", "next": None, "reason": "r"}
                for u in units
            ],
            "blind": [],
        },
    )


async def _nav(temp_db_path, monkeypatch, adapter) -> str:
    settings = _settings(temp_db_path)
    monkeypatch.setattr(stops_view, "datetime", _FrozenClock)
    with patch.object(nav, "get_settings", return_value=settings), \
         patch.object(board, "ChatroomAdapter", return_value=adapter), \
         patch.object(stops_view, "ChatroomAdapter", return_value=adapter):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            return (await client.get("/dashboard/_nav_counts")).text


STOPS_BADGE = 'id="nav-count-stops" aria-label="止まっているものと動きのないループの件数"'


@pytest.mark.asyncio
async def test_the_todo_badge_counts_unhandled_items(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _put_material(temp_db_path)

    html = await _nav(temp_db_path, monkeypatch, _nav_adapter())

    assert 'id="nav-count-todo" aria-label="未対応の件数" hx-swap-oob="true">1<' in html


@pytest.mark.asyncio
async def test_the_stops_badge_is_ledger_stops_plus_stalled_loops(temp_db_path, monkeypatch):
    """停止ページの「停止中」2 + 「動きのないループ」1 = 3。HOLD は数えない。"""
    _no_deploys(monkeypatch)
    await _ledger(temp_db_path, ["thread:p/T-1", "pr:o/r#1"])

    html = await _nav(temp_db_path, monkeypatch, _nav_adapter())

    badge = html.split(STOPS_BADGE)[1].split("</span>")[0]
    assert badge.endswith(">3")
    assert 'title="止まっているもの 2・動きのないループ 1"' in badge


@pytest.mark.asyncio
async def test_the_stops_badge_matches_the_stops_page_cards(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _ledger(temp_db_path, ["thread:p/T-1", "pr:o/r#1"])
    settings = _settings(temp_db_path)
    monkeypatch.setattr(stops_view, "datetime", _FrozenClock)

    with patch.object(stops_view, "ChatroomAdapter", return_value=_nav_adapter()):
        page = await stops_view.collect(settings, now=NOW)
        stops_view._CACHE = None
        ledger, stalled = await stops_view.badge_counts_cached(settings)

    assert (ledger, stalled) == (page["stops_total"], page["stalled_count"]) == (2, 1)


@pytest.mark.asyncio
async def test_the_stops_badge_says_unknown_when_a_part_is_unreadable(
    temp_db_path, monkeypatch
):
    """読めた側だけの数を出すと少なく見せる ∴ 合計は出さず「?」。"""
    _no_deploys(monkeypatch)

    async def _boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(StopLedgerStore, "read_snapshot", _boom)
    html = await _nav(temp_db_path, monkeypatch, _nav_adapter())

    badge = html.split(STOPS_BADGE)[1].split("</span>")[0]
    assert badge.endswith(">?")
    assert "止まっているもの ?・動きのないループ 1" in badge


@pytest.mark.asyncio
async def test_no_stops_and_no_stalled_loops_shows_no_badge(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    await _ledger(temp_db_path, [])
    html = await _nav(temp_db_path, monkeypatch, _adapter(threads={}))

    assert html.split(STOPS_BADGE)[1].split("</span>")[0] == ' hx-swap-oob="true">'


# --- the shell on every page -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, active",
    [
        ("/dashboard/decisions", "やること"),
        ("/dashboard/stops", "停止"),
        ("/dashboard/prs", "PR"),
        ("/dashboard", "稼働状況"),
    ],
)
async def test_every_page_has_the_sidebar_with_the_current_page_marked(
    temp_db_path, monkeypatch, path, active
):
    _no_deploys(monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        html = (await client.get(path)).text

    assert 'class="sidebar"' in html
    assert html.count('aria-current="page"') == 1
    current = html.split('aria-current="page"')[1].split("</a>")[0]
    assert f"<span>{active}</span>" in current
    for label in ("稼働状況", "やること", "停止", "判例", "PR", "Chatroom", "Deploys", "Projects", "Tasks"):
        assert f"<span>{label}</span>" in html
    assert "検索・移動" in html and "Ctrl K" in html
    assert 'hx-get="/dashboard/_nav_counts"' in html
    assert "に更新" in html


def _rule(css: str, selector: str) -> str:
    return css[css.index(selector + " {"):].split("}")[0]


def test_the_narrow_layout_stacks_the_sidebar_and_scrolls_tables():
    css = (STATIC / "css" / "dashboard.css").read_text(encoding="utf-8")
    narrow = css[css.index("サイドバーは上に積む"):]
    assert ".app { grid-template-columns: minmax(0, 1fr); }" in narrow
    assert "position: static;" in _rule(narrow, "    .sidebar")
    wrap = css[css.index(".table-wrap {"):]
    assert "overflow-x: auto;" in wrap.split("}")[0]


def test_the_sidebar_column_runs_the_full_page_and_the_sidebar_sticks():
    """背景は rail (ページの高さまで伸びる列) が持ち、中身は画面の高さで止まる。"""
    css = (STATIC / "css" / "dashboard.css").read_text(encoding="utf-8")
    wide = css[: css.index("サイドバーは上に積む")]
    rail = _rule(wide, ".sidebar-rail")
    assert "background: var(--surface);" in rail
    assert "border-right: 1px solid var(--border);" in rail
    sidebar = _rule(wide, "\n.sidebar")
    assert "position: sticky;" in sidebar and "top: 0;" in sidebar
    assert "height: 100vh;" in sidebar and "overflow-y: auto;" in sidebar
    assert "background" not in sidebar  # 背景を持つと画面の高さで途切れる
    base = (STATIC.parent / "templates" / "base.html").read_text(encoding="utf-8")
    assert base.index('<div class="sidebar-rail">') < base.index('<aside class="sidebar"')


@pytest.mark.asyncio
async def test_the_detail_has_a_back_link_shown_only_when_stacked(
    temp_db_path, monkeypatch, isolated_material_store
):
    _no_deploys(monkeypatch)
    await _seed(temp_db_path, isolated_material_store, options=OPTIONS)

    html = await _detail(temp_db_path)

    assert html.index('class="detail-back" href="#inbox"') < html.index("detail-title")
    assert ">一覧に戻る<" in html
    assert 'id="inbox-detail-title" tabindex="-1"' in html
    css = (STATIC / "css" / "dashboard.css").read_text(encoding="utf-8")
    assert ".detail-back { display: none; }" in css
    stacked = css[css.index(".detail-back { display: none; }"):]
    assert "display: inline-flex;" in _rule(stacked, "    .detail-back")


def test_a_row_click_scrolls_to_the_detail_only_when_stacked():
    js = (STATIC / "js" / "inbox.js").read_text(encoding="utf-8")
    assert 'var STACKED = "(max-width: 768px)";' in js
    # 宣言は IIFE の先頭に 1 組だけ (#140 で change / focusout の中にも
    # 複製が紛れ込んでいた)。
    for decl in ("var STACKED", "var scrollToDetail", "function stacked(", "function scrollTo("):
        assert js.count(decl) == 1, decl
    assert "scrollToDetail = stacked();" in js  # 行を押したときだけ立てる
    after = js[js.index('if (target.id === "inbox-detail")'):]
    assert "if (scrollToDetail)" in after.split("return;")[0]
    assert "scrollToDetail = false;" in after.split("return;")[0]
    css = (STATIC / "css" / "dashboard.css").read_text(encoding="utf-8")
    assert "@media (max-width: 768px) {\n    .inbox {" in css  # JS と同じ幅


def test_no_emoji_in_the_new_templates():
    templates_dir = STATIC.parent / "templates"
    for name in (
        "base.html", "board.html", "stops.html",
        "partials/inbox_list.html", "partials/inbox_detail.html",
        "partials/stops_body.html", "partials/icons.html", "partials/nav_counts.html",
    ):
        text = (templates_dir / name).read_text(encoding="utf-8")
        assert not any(0x1F300 <= ord(ch) <= 0x1FAFF or 0x2600 <= ord(ch) <= 0x27BF
                       for ch in text), name


# --- 送ったあとは受信箱に戻る (スレッドへ飛ばない, 2026-12-06) ---------------------


async def _post_decision(data: dict[str, str]) -> httpx.Response:
    adapter = AsyncMock()
    adapter.post_message = AsyncMock(
        return_value={"msg": {"msg_id": "msg-10", "type": "decide"}}
    )
    adapter.close = AsyncMock()
    passing = AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))
    with patch.object(chatroom_tools, "_check_role_allowed", passing), \
         patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)), \
         patch.object(chatroom_tools, "_adapter", return_value=adapter):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            return await client.post("/ui/projects/p/threads/T-1/messages", data=data)


_DECIDE = {
    "type": "decide",
    "author": "human",
    "_decision_form": "1",
    "content": "A: 今のまま進める",
    "_freeform": "",
    "next_participant": "Heisenberg",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "return_to",
    ["/dashboard/decisions", "/dashboard/decisions?tab=doing&type=decision"],
)
async def test_a_posted_decision_lands_back_on_the_inbox_with_a_notice(return_to):
    chatroom_tools.configure(Settings())
    try:
        r = await _post_decision({**_DECIDE, "_return_to": return_to})
    finally:
        chatroom_tools._settings = None

    assert r.status_code == 303
    location = r.headers["location"]
    path, _, query = location.partition("?")
    assert path == "/dashboard/decisions"
    params = parse_qs(query)
    assert params["posted_project"] == ["p"] and params["posted_thread"] == ["T-1"]
    assert params["posted_msg"] == ["msg-10"]
    if "tab=doing" in return_to:  # 今のタブ・絞り込みは保つ
        assert params["tab"] == ["doing"] and params["type"] == ["decision"]


@pytest.mark.asyncio
async def test_the_inbox_says_what_was_posted_and_links_into_magickit(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        r = await client.get(
            "/dashboard/decisions?posted_project=p&posted_thread=T-1&posted_msg=msg-10"
        )

    assert r.status_code == 200
    assert "裁定を投稿しました" in r.text
    assert 'href="/dashboard/chatroom?project=p&amp;thread=T-1#msg-10"' in r.text
    assert '<script src="/static/js/decision.js"></script>' in r.text


@pytest.mark.asyncio
async def test_a_crafted_notice_cannot_link_elsewhere(temp_db_path, monkeypatch):
    _no_deploys(monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        r = await client.get(
            "/dashboard/decisions",
            params={"posted_project": "javascript:alert(1)", "posted_thread": "<b>x</b>"},
        )

    assert r.status_code == 200
    assert "裁定を投稿しました" in r.text
    assert "<b>x</b>" not in r.text and "&lt;b&gt;x&lt;/b&gt;" in r.text
    assert "スレッドで確認する" not in r.text  # 行き先を組めない id ∴ リンクなし


def test_the_notice_is_dropped_from_the_url_after_it_is_shown():
    js = (STATIC / "js" / "inbox.js").read_text(encoding="utf-8")
    assert "posted_" in js and "remember()" in js


def test_the_chatroom_view_scrolls_to_the_linked_message():
    js = (STATIC / "js" / "chatroom.js").read_text(encoding="utf-8")
    assert "location.hash" in js and "revealAnchor()" in js
    # 最初の読み込みに行き先を渡す (サーバがそこを含む範囲を返す。
    # test_chatroom_view.test_a_linked_older_message_is_in_the_first_window)
    assert "htmx:configRequest" in js and "parameters.anchor = pendingAnchor" in js
