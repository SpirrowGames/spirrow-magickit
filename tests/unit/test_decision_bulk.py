"""まとめて承認 (T-precedent-hints-on-decision-cards D, web/decision_bulk.py).

R6 の定型文のカードで確かめる (LLM も判例も要らない。一括は判例の提案と同じ
``_adopted_proposal`` の経路を通る)。
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from magickit.core import decision_precedent_hints as core
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import board, decisions
from magickit.web import decision_bulk as bulk
from magickit.web import decision_precedent_hints as ph
from tests.unit.test_escalation_labels import (
    PROJECT,
    THREAD,
    _passing_gate,
    _request,
    esc,
    m,
    thread_result,
)

T2 = "T-other-card"
PR_REF = "SpirrowGames/spirrow-magickit#12"
R6_BODY = f"NEXT: pr-review {PR_REF}"
URL = bulk.PAGE_PATH


@pytest.fixture(autouse=True)
def _configured():
    from magickit.config import Settings

    chatroom_tools.configure(Settings())
    board._forget_cache()
    yield
    chatroom_tools._settings = None
    board._forget_cache()


@pytest.fixture
def claims(tmp_path, monkeypatch):
    db = str(tmp_path / "hints.sqlite")
    store = core.DecisionProposalClaimStore(db)
    monkeypatch.setattr(ph, "claim_store", lambda settings=None: store)
    monkeypatch.setattr(ph, "shown_store", lambda settings=None: core.DecisionPrecedentShownStore(db))
    monkeypatch.setattr(
        decisions, "_participant_choices_registered",
        AsyncMock(return_value=(["Bohr", "Heisenberg", "Einstein"], set(), False)),
    )
    return store


async def _r6(store_factory, thread_id: str, head: str = "msg-2") -> None:
    await store_factory().put_material(
        project=PROJECT, thread_id=thread_id, head_msg_id=head, signature=None,
        question="q?", options=None, recommendation=None, recommendation_reason=None,
        unknowns=None, stop_reason="human", human_stop="already_reviewed",
        human_stop_pr_ref=PR_REF,
    )


def _msgs(head: str = "msg-2") -> list[dict[str, Any]]:
    return [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc(head)]


class _Chatroom:
    """スレッドごとの get_thread / post_message。投稿が成功すると head が進む。"""

    def __init__(self, threads: dict[str, list[dict[str, Any]]]):
        self.threads = threads
        self.fail: dict[str, Any] = {}
        self.posted: list[tuple[str, str]] = []

    def adapter(self):
        a = AsyncMock()

        async def get_thread(*, project, thread_id, mode="full"):
            return thread_result(self.threads[thread_id])

        async def post_message(**kw):
            tid = kw["thread_id"]
            self.posted.append((tid, kw["content"]))
            failure = self.fail.get(tid)
            if isinstance(failure, BaseException):
                raise failure
            if failure is not None:
                return failure
            self.threads[tid] = [*self.threads[tid], m("msg-answer", "human", kw["content"])]
            return {"msg": {"msg_id": "msg-answer", "type": "decide"}}

        a.get_thread = AsyncMock(side_effect=get_thread)
        a.post_message = AsyncMock(side_effect=post_message)
        a.close = AsyncMock()
        return a


def _cards(*thread_ids: str) -> dict[str, Any]:
    return {
        "items": [
            board.Card(
                key=f"decision:{PROJECT}/{t}", kind="decision", title=f"title {t}",
                href=f"/dashboard/decisions/{PROJECT}/{t}", project=PROJECT, thread_id=t,
            )
            for t in thread_ids
        ],
        "notices": [],
    }


async def _call(chat: _Chatroom, method: str, *, cards=(), data=None, next_refusal=None):
    with (
        patch.object(board, "collect_cached", AsyncMock(return_value=_cards(*cards))),
        patch.object(chatroom_tools, "_check_role_allowed", _passing_gate()),
        patch.object(
            chatroom_tools, "_check_next_participant", AsyncMock(return_value=next_refusal)
        ),
        patch.object(chatroom_tools, "_adapter", side_effect=chat.adapter),
    ):
        return await _request(method, URL, data=data)


async def _adopted(chat: _Chatroom, thread_id: str) -> str:
    with patch.object(chatroom_tools, "_adapter", side_effect=chat.adapter):
        hints = await bulk.load_card_hints(PROJECT, thread_id)
    assert hints is not None and hints.proposal is not None
    return hints.proposal.adopted_value


def _form(*rows: tuple[int, str, str]) -> dict[str, Any]:
    data: dict[str, Any] = {"pick": [str(i) for i, _t, _a in rows]}
    for i, t, a in rows:
        data.update({f"p{i}": PROJECT, f"t{i}": t, f"a{i}": a})
    return data


@pytest.mark.asyncio
async def test_bulk_page_lists_only_cards_with_a_proposal(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    # T2 は材料が無い → 提案なし、出さない
    chat = _Chatroom({THREAD: _msgs(), T2: _msgs()})
    r = await _call(chat, "GET", cards=(THREAD, T2))
    assert r.status_code == 200, r.text
    assert f'data-bulk-row="{PROJECT}/{THREAD}"' in r.text
    assert f'data-bulk-row="{PROJECT}/{T2}"' not in r.text
    # 投稿される本文そのもの (宛先なし ∴ NEXT 行は足されない)
    assert f"<pre data-bulk-text>{R6_BODY}</pre>" in r.text
    # 一覧は何も書かない・送らない
    assert chat.posted == [] and await claims.list_rows() == []


@pytest.mark.asyncio
async def test_bulk_page_hides_card_with_unsettled_claim(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    await claims.claim(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-2", proposal_id="x",
        subject="pending", plan_hash="y",
    )
    r = await _call(_Chatroom({THREAD: _msgs()}), "GET", cards=(THREAD,))
    assert f'data-bulk-row="{PROJECT}/{THREAD}"' not in r.text


@pytest.mark.asyncio
async def test_bulk_send_posts_the_previewed_text(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    chat = _Chatroom({THREAD: _msgs()})
    page = await _call(chat, "GET", cards=(THREAD,))
    adopted = await _adopted(chat, THREAD)
    assert f'value="{adopted}"' in page.text
    r = await _call(chat, "POST", data=_form((0, THREAD, adopted)))
    assert r.status_code == 200, r.text
    assert 'data-bulk-result="sent"' in r.text
    # 画面に出した本文と同じものが 1 回だけ投稿された
    assert chat.posted == [(THREAD, R6_BODY)]
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "sent" and row["outcome"] == "as_suggested"
    assert row["msg_id"] == "msg-answer"


@pytest.mark.asyncio
async def test_bulk_skips_card_whose_head_moved_after_preview(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    chat = _Chatroom({THREAD: _msgs()})
    adopted = await _adopted(chat, THREAD)
    # プレビューの後に新しい停止 (別の head) が来た
    await _r6(isolated_material_store, THREAD, head="msg-3")
    chat.threads[THREAD] = [*_msgs(), esc("msg-3")]
    r = await _call(chat, "POST", data=_form((0, THREAD, adopted)))
    assert 'data-bulk-result="skipped"' in r.text
    assert bulk.STALE_NOTICE in r.text
    assert chat.posted == []
    assert await claims.list_rows() == []


@pytest.mark.asyncio
async def test_bulk_double_submit_sends_once(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    chat = _Chatroom({THREAD: _msgs()})
    adopted = await _adopted(chat, THREAD)
    first = await _call(chat, "POST", data=_form((0, THREAD, adopted)))
    second = await _call(chat, "POST", data=_form((0, THREAD, adopted)))
    assert 'data-bulk-result="sent"' in first.text
    assert 'data-bulk-result="skipped"' in second.text
    assert len(chat.posted) == 1


@pytest.mark.asyncio
async def test_bulk_and_single_send_race_posts_once(isolated_material_store, claims):
    """一括と単体の「前例どおり送る」が同時に来ても、投稿は 1 回 (送信権)。"""
    await _r6(isolated_material_store, THREAD)
    chat = _Chatroom({THREAD: _msgs()})
    p_adopted = await _adopted(chat, THREAD)
    single = {
        "_decision_form": "1", "type": "decide", "author": "human",
        "content": decisions._FREEFORM_ONLY_VALUE, "_freeform": R6_BODY,
        "next_participant": "", "_adopted_proposal": p_adopted,
    }
    # 投稿の後も head を進めない (どちらが先でも、もう一方は送信権で止まることを見る)
    chat_static = _Chatroom({THREAD: _msgs()})
    orig = chat_static.adapter

    def no_advance():
        a = orig()
        inner = a.post_message.side_effect

        async def post(**kw):
            snapshot = list(chat_static.threads[THREAD])
            out = await inner(**kw)
            chat_static.threads[THREAD] = snapshot
            return out

        a.post_message = AsyncMock(side_effect=post)
        return a

    chat_static.adapter = no_advance
    with (
        patch.object(board, "collect_cached", AsyncMock(return_value=_cards())),
        patch.object(chatroom_tools, "_check_role_allowed", _passing_gate()),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", side_effect=chat_static.adapter),
    ):
        r_bulk, r_single = await asyncio.gather(
            _request("POST", URL, data=_form((0, THREAD, p_adopted))),
            _request("POST", f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=single),
        )
    assert len(chat_static.posted) == 1
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "sent"
    if r_single.status_code == 303:
        assert 'data-bulk-result="skipped"' in r_bulk.text
    else:
        assert 'data-bulk-result="sent"' in r_bulk.text


@pytest.mark.asyncio
async def test_bulk_partial_failure_is_reported_per_card(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    await _r6(isolated_material_store, T2)
    chat = _Chatroom({THREAD: _msgs(), T2: _msgs()})
    a1 = await _adopted(chat, THREAD)
    a2 = await _adopted(chat, T2)
    chat.fail[T2] = {"error_type": "ChatroomServerError", "error": "boom"}
    r = await _call(chat, "POST", data=_form((0, THREAD, a1), (1, T2, a2)))
    assert f'data-bulk-result="sent" data-thread="{PROJECT}/{THREAD}"' in r.text
    assert f'data-bulk-result="unknown" data-thread="{PROJECT}/{T2}"' in r.text
    ok = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    bad = await claims.get(project=PROJECT, thread_id=T2, head_msg_id="msg-2")
    assert ok["state"] == "sent" and ok["outcome"] == "as_suggested"
    assert bad["state"] == "unknown"
    # 送り直しても、成功済みも結果不明も再送しない
    chat.fail.clear()
    r = await _call(chat, "POST", data=_form((0, THREAD, a1), (1, T2, a2)))
    assert r.text.count('data-bulk-result="skipped"') == 2
    assert [t for t, _c in chat.posted] == [THREAD, T2]


@pytest.mark.asyncio
async def test_bulk_exception_after_post_is_unknown(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    chat = _Chatroom({THREAD: _msgs()})
    adopted = await _adopted(chat, THREAD)
    chat.fail[THREAD] = TimeoutError("slow")
    r = await _call(chat, "POST", data=_form((0, THREAD, adopted)))
    assert 'data-bulk-result="unknown"' in r.text
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "unknown"


@pytest.mark.asyncio
async def test_bulk_guard_refusal_is_refused_and_leaves_no_claim(isolated_material_store, claims):
    await _r6(isolated_material_store, THREAD)
    chat = _Chatroom({THREAD: _msgs()})
    adopted = await _adopted(chat, THREAD)
    refusal = {"error_type": "UnknownParticipantError", "error": "no"}
    r = await _call(chat, "POST", data=_form((0, THREAD, adopted)), next_refusal=refusal)
    assert 'data-bulk-result="refused"' in r.text
    assert chat.posted == []
    assert await claims.list_rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {},
        {"pick": ["0"]},  # 中身が欠けている
        {"pick": ["0"], "p0": PROJECT, "t0": THREAD, "a0": "only-one-part"},
        {"pick": ["x"], "p0": PROJECT, "t0": THREAD, "a0": "a b"},
        {"pick": ["0", "1"], "p0": PROJECT, "t0": THREAD, "a0": "a b",
         "p1": PROJECT, "t1": THREAD, "a1": "c d"},  # 同じスレッドが 2 回
        {"pick": [str(i) for i in range(bulk.MAX_ITEMS + 1)]},
    ],
)
async def test_bulk_post_rejects_malformed_forms(isolated_material_store, claims, data):
    chat = _Chatroom({THREAD: _msgs()})
    r = await _call(chat, "POST", data=data)
    assert r.status_code == 400
    assert "何も送っていません" in r.text
    assert chat.posted == []


def test_sent_text_appends_next_for_a_target():
    p = ph.Proposal(
        proposal_id="i", plan={}, plan_hash="h", group="precedent:no_ask",
        body="判例どおり進めてください。", target="Bohr",
        option_id=decisions._FREEFORM_ONLY_VALUE,
    )
    assert bulk.sent_text(p) == "判例どおり進めてください。\n\nNEXT: Bohr"
