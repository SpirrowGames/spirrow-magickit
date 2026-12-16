"""まとめて承認 (T-precedent-hints-on-decision-cards D, web/decision_bulk.py).

多くは R6 の定型文のカードで確かめる (LLM も判例も要らない)。判例の提案のカードは
``test_bulk_precedent_card_end_to_end`` が、保存済みの照合結果から一覧・送信・記録まで通す。
"""

from __future__ import annotations

import asyncio
import html
import re
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from magickit.config import Settings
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
        #: get_thread が読めない (エラーを返す) スレッド。
        self.unreadable: set[str] = set()
        self.posted: list[tuple[str, str]] = []

    def adapter(self):
        a = AsyncMock()

        async def get_thread(*, project, thread_id, mode="full"):
            if thread_id in self.unreadable:
                return {"error_type": "ChatroomUnavailable", "error": "down"}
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
        # 同じ名前の hidden が 2 回 (後ろの値を黙って使わない)
        {"pick": ["0"], "p0": PROJECT, "t0": [THREAD, T2], "a0": "a b"},
        {"pick": ["0"], "p0": PROJECT, "t0": THREAD, "a0": ["a b", "c d"]},
        {"pick": ["0"], "p0": [PROJECT, PROJECT], "t0": THREAD, "a0": "a b"},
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


@pytest.mark.asyncio
async def test_bulk_page_reports_unreadable_cards(isolated_material_store, claims):
    """読めなかったカードは数えて知らせ、「送れる判断はありません」とは言わない。"""
    await _r6(isolated_material_store, THREAD)
    await _r6(isolated_material_store, T2)
    empty = "前例どおりに送れる判断はありません。"
    # 全部読めない
    chat = _Chatroom({THREAD: _msgs(), T2: _msgs()})
    chat.unreadable = {THREAD, T2}
    r = await _call(chat, "GET", cards=(THREAD, T2))
    assert r.status_code == 200
    assert empty not in r.text
    assert bulk.LIST_UNREADABLE_NOTICE.format(count=2) in r.text
    # 一部だけ読めない: 読めたものは出し、読めなかった数を知らせる
    chat.unreadable = {T2}
    r = await _call(chat, "GET", cards=(THREAD, T2))
    assert f'data-bulk-row="{PROJECT}/{THREAD}"' in r.text
    assert bulk.LIST_UNREADABLE_NOTICE.format(count=1) in r.text
    # 判断材料の store が読めないのも「読めない」
    chat.unreadable = set()
    with patch.object(decisions, "_load_material", AsyncMock(return_value=(None, False))):
        r = await _call(chat, "GET", cards=(THREAD,))
    assert empty not in r.text
    assert bulk.LIST_UNREADABLE_NOTICE.format(count=1) in r.text
    # 読めて、送れるものが本当に無いときだけ空と言う
    r = await _call(_Chatroom({"T-none": _msgs()}), "GET", cards=("T-none",))
    assert empty in r.text and "読めませんでした" not in r.text
    assert chat.posted == []


@pytest.mark.asyncio
async def test_bulk_sends_only_checked_rows(isolated_material_store, claims):
    """ブラウザは全行の hidden を送る。チェックを付けた行だけが送られ、送信権を取る。"""
    await _r6(isolated_material_store, THREAD)
    await _r6(isolated_material_store, T2)
    chat = _Chatroom({THREAD: _msgs(), T2: _msgs()})
    a1 = await _adopted(chat, THREAD)
    a2 = await _adopted(chat, T2)
    hidden = {"p0": PROJECT, "t0": THREAD, "a0": a1, "p1": PROJECT, "t1": T2, "a1": a2}
    # チェックなし: 何も送らない
    r = await _call(chat, "POST", data=dict(hidden))
    assert r.status_code == 400 and "何も送っていません" in r.text
    assert chat.posted == [] and await claims.list_rows() == []
    # 2 行目だけ
    r = await _call(chat, "POST", data={**hidden, "pick": ["1"]})
    assert f'data-bulk-result="sent" data-thread="{PROJECT}/{T2}"' in r.text
    assert f'data-thread="{PROJECT}/{THREAD}"' not in r.text
    assert chat.posted == [(T2, R6_BODY)]
    rows = await claims.list_rows()
    assert [(x["thread_id"], x["state"]) for x in rows] == [(T2, "sent")]


class _Precedents:
    def __init__(self, rows):
        self.rows = rows

    async def active_for_project(self, project):
        return list(self.rows)


def _prec(pid: str, kind: str) -> dict[str, Any]:
    return {
        "precedent_id": pid, "version": 1, "kind": kind, "narrows": None,
        "principle": f"{pid} の原則：細かい実装の選択は担当が決める",
        "applies_when": [f"{pid} 当たる条件"],
        "does_not_apply_when": [f"{pid} 除外条件"],
        "source_project": PROJECT, "source_thread_id": "T-x", "source_msg_id": "msg-1",
        "status": "active", "projects": [PROJECT],
    }


@pytest.mark.asyncio
async def test_bulk_precedent_card_end_to_end(isolated_material_store, claims, tmp_path, monkeypatch):
    """保存済みの判例の照合 (宛先あり) を、一覧 → 送信 → 記録まで通す。一括は計算しない。"""
    hint_store = core.DecisionPrecedentHintStore(db_path=str(tmp_path / "h.sqlite"))
    monkeypatch.setattr(ph, "_hint_store", lambda settings: hint_store)
    monkeypatch.setattr(ph, "_precedent_store", lambda settings: _Precedents([_prec("P-1", "no_ask")]))
    monkeypatch.setattr(ph, "get_settings", lambda: Settings(decision_precedent_hint_enabled=True))
    calls = {"n": 0}

    async def fake_infer(material, precedents, *, settings):
        calls["n"] += 1
        return core.Verified(matches=(core.Match(
            precedent_id="P-1", version=1, kind="no_ask", quote="P-1 当たる条件",
            source_msg=f"{PROJECT}/T-x#msg-1"),))

    monkeypatch.setattr(ph, "infer", fake_infer)
    await isolated_material_store().put_material(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-2", signature=None,
        question="q?", options=None, recommendation=None, recommendation_reason=None,
        unknowns=None, stop_reason="human",
    )
    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2", "Einstein")]
    # 照合を 1 回計算して保存する (カード単体の画面が開かれたときに相当)
    material = await decisions._get_material_store().get_material(project=PROJECT, thread_id=THREAD)
    seeded = await ph.card_hints(
        PROJECT, THREAD, material, msgs, {"last_msg_id": "msg-2"},
        ["Bohr", "Heisenberg", "Einstein"], wait_seconds=5,
    )
    assert seeded.proposal is not None and seeded.proposal.target == "Einstein"
    assert calls["n"] == 1
    expected = core.draft_body("no_ask", seeded.decision.basis) + "\n\nNEXT: Einstein"

    chat = _Chatroom({THREAD: msgs})
    page = await _call(chat, "GET", cards=(THREAD,))
    assert f'data-bulk-row="{PROJECT}/{THREAD}"' in page.text
    assert "判例 P-1@1" in page.text and "P-1 当たる条件" in page.text
    assert "宛先 Einstein" in page.text
    assert f"<pre data-bulk-text>{expected}</pre>" in page.text
    # 画面のフォームから値を取って送る
    adopted = re.search(r'name="a0" value="([^"]+)"', page.text)
    assert adopted is not None
    r = await _call(chat, "POST", data=_form((0, THREAD, html.unescape(adopted.group(1)))))
    assert 'data-bulk-result="sent"' in r.text, r.text
    assert chat.posted == [(THREAD, expected)]
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "sent" and row["outcome"] == "as_suggested"
    assert row["subject"] == "precedent:no_ask"
    # 一覧も送信前の確かめ直しも、Lexora を呼ばない
    assert calls["n"] == 1
