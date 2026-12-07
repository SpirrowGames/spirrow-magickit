"""T-decision-page-stop-done-close-hint: STOP: done で送り close しなかった判断に 1 行添える。

起票 msg-2078、設計 msg-2156 (1–3, 5) / msg-2158 (4')。fixture と mock だけで書く。

- 判断ページから送り、本文が ``STOP: done`` で終わり、close なしで投稿が成功
  したときだけ、成功後の 3 つの行き先 (受信箱 / スレッドのページ / ラベル画面)
  に固定の識別値 ``posted_hint=stop_done_open`` を付ける。
- 3 つの画面はその値が完全一致したときだけ、サーバの定数の文面を出す。
- 本文・ワイヤに送るものは変えない。owner も権限も見ない。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from starlette.requests import Request

from magickit.config import Settings
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import chatroom_view, chatroom_writes, decisions
from magickit.web import escalation_labels as el
from tests.unit.test_board import _no_deploys

PROJECT = "p"
THREAD = "T-1"
HINT = decisions.STOP_DONE_OPEN_HINT
HINT_Q = f"{decisions.POSTED_HINT_PARAM}={decisions.STOP_DONE_OPEN_HINT_VALUE}"
STOP_BODY = "A: これで決着\n\nSTOP: done"

# 3 つの行き先。名前 -> (追加するフォーム値, 行き先の path)
ROUTES = {
    "inbox": ({"_return_to": "/dashboard/decisions"}, "/dashboard/decisions"),
    "thread": ({}, "/dashboard/chatroom"),
    "label": (
        {"_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2"},
        f"/dashboard/decisions/{PROJECT}/{THREAD}/label",
    ),
}


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


def _owner_adapter(owner: str | None) -> AsyncMock:
    """投稿は成功する adapter。thread の owner は (e) のために変えられる。"""
    adapter = AsyncMock()
    thread: dict[str, Any] = {"status": "active", "title": THREAD}
    if owner is not None:
        thread["owner"] = owner
    adapter.get_thread = AsyncMock(return_value={"thread": thread, "messages": []})
    adapter.post_message = AsyncMock(
        return_value={"msg": {"msg_id": "msg-10", "type": "decide"}}
    )
    adapter.close = AsyncMock()
    return adapter


async def _post(
    route: str,
    *,
    content: str = STOP_BODY,
    next_participant: str = "",
    close: bool = False,
    decision_form: bool = True,
    owner: str | None = "human",
) -> tuple[httpx.Response, AsyncMock]:
    adapter = _owner_adapter(owner)
    extra, _path = ROUTES[route]
    data: dict[str, Any] = {
        "type": "decide",
        "author": "human",
        "content": content,
        "next_participant": next_participant,
    }
    if decision_form:
        data.update({"_decision_form": "1", "_freeform": "", **extra})
    if close:
        data["closes_thread"] = THREAD
    passing = AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))

    async def allow(_adapter, *, body_content, **_kw):
        return {"action": "allow", "content": body_content}

    # ラベル経路: 書けなかったことにする (投稿は成功済み)。
    label_ok = route != "label"
    with (
        patch.object(chatroom_tools, "_check_role_allowed", passing),
        patch.object(chatroom_tools, "_check_close_permitted", passing),
        patch.object(chatroom_tools, "_enforce_close_policies", side_effect=allow),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
        patch.object(chatroom_writes, "prepare_decision_label", AsyncMock(return_value=None)),
        patch.object(
            chatroom_writes,
            "commit_decision_label",
            AsyncMock(return_value=el.LabelOutcome(ok=label_ok, error=None if label_ok else el.ERR_STORE)),
        ),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            r = await client.post(
                f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=data
            )
    return r, adapter


def _hint_values(location: str) -> list[str]:
    return parse_qs(urlparse(location).query).get(decisions.POSTED_HINT_PARAM, [])


# --- (a) STOP: done で終わり close なし → 3 経路とも付く ---------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
async def test_a_stop_done_without_close_carries_the_hint_on_every_route(route):
    r, adapter = await _post(route)
    assert r.status_code == 303
    location = r.headers["location"]
    assert urlparse(location).path == ROUTES[route][1]
    assert _hint_values(location) == [decisions.STOP_DONE_OPEN_HINT_VALUE]
    # 文面そのものは URL に載せない
    assert "close" not in location.replace(decisions.STOP_DONE_OPEN_HINT_VALUE, "")
    # 本文・ワイヤは変えない
    kwargs = adapter.post_message.call_args.kwargs
    assert kwargs["content"] == STOP_BODY
    assert kwargs["closes_thread"] is None


@pytest.mark.asyncio
async def test_a_route_specific_query_survives_alongside_the_hint():
    """既存の query (受信箱のタブ・スレッドの id・ラベルの error) は変わらない。"""
    r, _ = await _post("thread")
    assert r.headers["location"] == f"{decisions._thread_page_url(PROJECT, THREAD)}&{HINT_Q}"
    r, _ = await _post("label")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == [el.ERR_STORE] and q["msg"] == ["msg-2"]
    r, _ = await _post("inbox")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["posted_project"] == [PROJECT] and q["posted_msg"] == ["msg-10"]


# --- (b) close あり → 付かない -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
async def test_b_a_closing_decide_carries_no_hint(route):
    r, adapter = await _post(route, close=True)
    assert r.status_code == 303
    assert adapter.post_message.call_args.kwargs["closes_thread"] == THREAD
    assert _hint_values(r.headers["location"]) == []


# --- (c) NEXT: <name> で終わる → 付かない -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
@pytest.mark.parametrize(
    ("content", "next_participant"),
    [
        ("A: 進める\n\nNEXT: Bohr", ""),
        # 宛先を選ぶと本文の後ろに NEXT: が足される ∴ 送った本文は STOP: done で終わらない
        ("A: 進める", "Heisenberg"),
    ],
)
async def test_c_a_body_ending_in_next_carries_no_hint(route, content, next_participant):
    r, adapter = await _post(route, content=content, next_participant=next_participant)
    assert r.status_code == 303
    assert adapter.post_message.call_args.kwargs["content"].rstrip().splitlines()[-1].startswith("NEXT:")
    assert _hint_values(r.headers["location"]) == []


# --- (d) 判断ページ以外の /ui から → 今までどおりの _flash ---------------------------


@pytest.mark.asyncio
async def test_d_a_plain_ui_post_keeps_its_flash_and_shows_no_hint():
    r, adapter = await _post("thread", decision_form=False)
    assert r.status_code == 200
    assert "location" not in r.headers
    assert "posted msg-10" in r.text
    assert HINT not in r.text
    assert decisions.STOP_DONE_OPEN_HINT_VALUE not in r.text
    assert adapter.post_message.call_args.kwargs["content"] == STOP_BODY


# --- (e) owner の種類で変わらない ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
async def test_e_the_hint_does_not_depend_on_the_owner_kind(route):
    locations = set()
    for owner in ("human", "Heisenberg", None):  # human・agent・owner なし
        r, adapter = await _post(route, owner=owner)
        locations.add(r.headers["location"])
        adapter.get_thread.assert_not_called()  # owner を調べていない
    assert len(locations) == 1
    (location,) = locations
    assert _hint_values(location) == [decisions.STOP_DONE_OPEN_HINT_VALUE]


# --- 判定と読み取り (1 か所の部品) ------------------------------------------------


@pytest.mark.parametrize(
    ("body", "closes", "expected"),
    [
        (STOP_BODY, None, True),
        (STOP_BODY + "\n\n", None, True),
        (STOP_BODY, THREAD, False),
        ("A\n\n  STOP: done", None, False),  # 字下げは制御行ではない
        ("STOP: done\n\nNEXT: Bohr", None, False),
        ("A: STOP: done", None, False),
    ],
)
def test_wants_stop_done_hint(body, closes, expected):
    assert decisions.wants_stop_done_hint(body, closes) is expected


def _request(query: bytes) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": query, "headers": []})


def test_a_crafted_hint_value_shows_nothing():
    """完全一致したときだけ定数の文面。それ以外の値はどれも ``None``。"""
    assert decisions.stop_done_hint(_request(HINT_Q.encode())) == HINT
    for query in (
        b"",
        b"posted_hint=",
        b"posted_hint=STOP_DONE_OPEN",
        b"posted_hint=stop_done_open%20",
        b"posted_hint=%3Cscript%3Ealert(1)%3C%2Fscript%3E",
        b"posted_hint=" + HINT.encode().replace(b" ", b"+"),
    ):
        assert decisions.stop_done_hint(_request(query)) is None, query


# --- (f) 3 つの画面の表示 ----------------------------------------------------------


CRAFTED = ["", "posted_hint=other", "posted_hint=%3Cb%3Ex%3C%2Fb%3E"]


async def _get(path: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        return await client.get(path)


def _join(path: str, query: str) -> str:
    if not query:
        return path
    return f"{path}{'&' if '?' in path else '?'}{query}"


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [HINT_Q, *CRAFTED])
async def test_f_inbox_shows_the_hint_only_for_the_fixed_value(temp_db_path, monkeypatch, query):
    _no_deploys(monkeypatch)
    r = await _get(
        _join(f"/dashboard/decisions?posted_project={PROJECT}&posted_thread={THREAD}&posted_msg=msg-10", query)
    )
    assert r.status_code == 200
    assert "裁定を投稿しました" in r.text
    assert (HINT in r.text) is (query == HINT_Q)
    assert "<b>x</b>" not in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [HINT_Q, *CRAFTED])
async def test_f_chatroom_page_shows_the_hint_only_for_the_fixed_value(query):
    adapter = AsyncMock()
    adapter.list_project_summaries = AsyncMock(return_value={"items": [{"project": PROJECT}]})
    adapter.close = AsyncMock()
    chatroom_view.clear_caches()
    with patch.object(chatroom_view, "_adapter", return_value=adapter):
        r = await _get(_join(decisions._thread_page_url(PROJECT, THREAD), query))
    assert r.status_code == 200
    assert (HINT in r.text) is (query == HINT_Q)
    assert "<b>x</b>" not in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [HINT_Q, *CRAFTED])
async def test_f_label_page_shows_the_hint_only_for_the_fixed_value(query):
    adapter = _owner_adapter("human")
    with patch.object(chatroom_tools, "_adapter", return_value=adapter):
        r = await _get(
            _join(f"/dashboard/decisions/{PROJECT}/{THREAD}/label?msg=msg-2&error={el.ERR_STORE}", query)
        )
    assert r.status_code == 200
    assert "保存できませんでした" in r.text  # ラベルの失敗とは別に出る
    assert (HINT in r.text) is (query == HINT_Q)
    assert "<b>x</b>" not in r.text


@pytest.mark.asyncio
async def test_f_the_label_page_url_from_a_failed_label_write_renders_the_hint():
    """投稿 → ラベル失敗 → 303 の行き先を、そのまま GET して文面が出るところまで。"""
    r, _ = await _post("label")
    adapter = _owner_adapter("human")
    with patch.object(chatroom_tools, "_adapter", return_value=adapter):
        page = await _get(r.headers["location"])
    assert page.status_code == 200
    assert HINT in page.text
