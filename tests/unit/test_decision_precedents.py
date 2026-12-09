"""判断カードの前例のヒント (判例による一次対応 単位 2 §B・§C)。

- 材料の ``human_stop`` / ``human_stop_pr_ref`` を受けて保存する (型違いは 400)。
- 経路ごと: ``next_human`` は前例の照合 (共有の ``search_precedents``)、仕組みの
  フォールバックは LLM を呼ばず定型文 (R6 / absent_next / guard (i) + merge 済み)。
- 作るのは同じ材料で 1 回 (失敗も保存)。画面は保存済みを読む。
- カード: 前例の番号・引用、選択肢と下書きと宛先の初期値、「前例どおり送る」の
  別 form (同じ投稿の検査を通る)。
- 送信時に「提案どおりか、変えたか」を判例の行に残す。
- 失敗しても判断ページと送信は今までどおり。
"""

from __future__ import annotations

import asyncio
import html as html_lib
import re
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import decision_precedents as dp
from magickit.web import decisions as decisions_module
from magickit.web import escalation_labels as el
from magickit.web import precedent_search as ps
from tests.unit.conftest import (
    REAL_GET_PRECEDENT_HINT,
    REAL_PR_MERGED,
    REAL_PRECEDENT_SCHEDULE_FOR_MATERIAL,
)

PROJECT = "spirrow-magickit"
THREAD = "T-hint"
AUTHORS = frozenset({"bohr", "einstein", "heisenberg", "fermi"})
CHOICES = ["Bohr", "Einstein", "Heisenberg"]
OPTIONS = [
    {"id": "A", "label": "merge する", "gain": "早い", "loss": "なし"},
    {"id": "B", "label": "待つ", "gain": "安全", "loss": "遅い"},
]
PR_URL = "https://github.com/SpirrowGames/spirrow-magickit/pull/166"


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    chatroom_tools.configure(Settings())
    monkeypatch.setattr(el, "_label_authors", lambda: AUTHORS)
    monkeypatch.setattr(
        decisions_module,
        "_participant_choices_registered",
        AsyncMock(return_value=(list(CHOICES), [], False)),
    )
    yield
    chatroom_tools._settings = None


def m(msg_id: str, author: str, content: str) -> dict[str, Any]:
    return {"msg_id": msg_id, "author": author, "content": content}


def esc(msg_id: str, author: str = "Einstein") -> dict[str, Any]:
    return m(msg_id, author, "判断をお願いします。\n\nNEXT: human")


def r6_note(msg_id: str) -> dict[str, Any]:
    return m(
        msg_id,
        "pr-gate-relay",
        "PR-gate admission (pre-gate CI wait) — SpirrowGames/spirrow-magickit#166\n\n"
        "ADMISSION: already_reviewed (rule=R6)\n\nThe gate was NOT fired.\n\nNEXT: human",
    )


def guard_relay(msg_id: str) -> dict[str, Any]:
    return m(
        msg_id,
        "conductor-relay",
        "Conductor stop — guard (i) redirect (design→implement Tier-C gate)\n\n…\n\nNEXT: human",
    )


def thread(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "status": "active",
        "title": THREAD,
        "last_msg_id": messages[-1]["msg_id"],
        "msg_count": len(messages),
    }


def fake_adapter(messages: list[dict[str, Any]]):
    adapter = AsyncMock()
    adapter.get_thread = AsyncMock(return_value={"thread": thread(messages), "messages": messages})
    adapter.post_message = AsyncMock(return_value={"msg": {"msg_id": "msg-answer"}})
    adapter.close = AsyncMock()
    return adapter


def material(head: str, **kw: Any) -> dict[str, Any]:
    out = {
        "head_msg_id": head,
        "question": "PR #12 を merge してよいか",
        "options": OPTIONS,
        "stop_reason": None,
        "parked_lane": None,
        "protocol_violation": None,
        "human_stop": None,
        "human_stop_pr_ref": None,
    }
    out.update(kw)
    return out


async def compute(mat: dict[str, Any], messages: list[dict[str, Any]]) -> dp.PrecedentHint:
    return await dp.compute_hint(
        PROJECT, THREAD, mat, messages, thread(messages), settings=Settings()
    )


def found(pid: int = 7, *, status: str = "standing", option: str | None = "A"):
    row = {
        "id": pid,
        "project": PROJECT,
        "thread_id": "T-old",
        "decide_msg_id": "msg-9",
        "status": status,
        "scope": "project",
        "principle": "CI 緑なら進める",
    }
    return ps.PrecedentSearchResult(
        outcome=ps.OUTCOME_HITS,
        matches=(
            ps.PrecedentMatch(
                precedent=row,
                option_id=option,
                draft_freeform="前例どおり merge してよい。",
                quote="CI が緑なら merge してよい",
            ),
        ),
        candidates=1,
        candidate_ids=(pid,),
    )


# ===========================================================================
# 材料の human_stop
# ===========================================================================


async def _request(method: str, path: str, **kw: Any) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        return await client.request(method, path, **kw)


def _put_body(**kw: Any) -> dict[str, Any]:
    body = {
        "head_msg_id": "msg-2",
        "signature": None,
        "question": "q?",
        "options": OPTIONS,
        "recommendation": "A",
        "recommendation_reason": None,
        "unknowns": None,
    }
    body.update(kw)
    return body


@pytest.mark.asyncio
async def test_material_keeps_human_stop_and_pr_ref(isolated_material_store):
    r = await _request(
        "PUT",
        f"/v1/decisions/{PROJECT}/{THREAD}/material",
        json=_put_body(human_stop="already_reviewed", human_stop_pr_ref="o/r#1"),
    )
    assert r.status_code == 200, r.text
    got = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert (got["human_stop"], got["human_stop_pr_ref"]) == ("already_reviewed", "o/r#1")
    # 送らなければ NULL (= 下書きを作らない)。
    await _request("PUT", f"/v1/decisions/{PROJECT}/{THREAD}/material", json=_put_body())
    got = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert (got["human_stop"], got["human_stop_pr_ref"]) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["human_stop", "human_stop_pr_ref"])
async def test_material_refuses_a_non_string_human_stop(isolated_material_store, key):
    r = await _request(
        "PUT", f"/v1/decisions/{PROJECT}/{THREAD}/material", json=_put_body(**{key: 1})
    )
    assert r.status_code == 400 and r.json()["error_type"] == "InvalidMaterialPayload"
    assert await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD) is None


# ===========================================================================
# 経路ごとのヒント
# ===========================================================================


@pytest.mark.asyncio
async def test_next_human_asks_the_shared_search(isolate_decision_precedents):
    search = isolate_decision_precedents.search
    search.return_value = found()
    hint = await compute(material("msg-2"), [m("msg-1", "Bohr", "設計"), esc("msg-2")])
    assert hint.kind == dp.KIND_PRECEDENT
    assert (hint.option_id, hint.draft_freeform, hint.recipient) == (
        "A",
        "前例どおり merge してよい。",
        None,
    )
    assert hint.match["label"] == "P-7" and hint.match["quote"] == "CI が緑なら merge してよい"
    [call] = search.await_args_list
    assert call.kwargs["project"] == PROJECT and call.kwargs["thread_id"] == THREAD
    assert call.kwargs["question"] == "PR #12 を merge してよいか"
    assert call.kwargs["options"] == OPTIONS


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [ps.OUTCOME_NO_HITS, ps.OUTCOME_UNAVAILABLE])
async def test_no_hit_or_failure_is_no_hint(isolate_decision_precedents, outcome):
    isolate_decision_precedents.search.return_value = ps.PrecedentSearchResult(
        outcome=outcome, error="x" if outcome == ps.OUTCOME_UNAVAILABLE else None
    )
    hint = await compute(material("msg-2"), [esc("msg-2")])
    assert hint.kind == dp.KIND_NONE and hint.outcome == outcome


@pytest.mark.asyncio
async def test_r6_drafts_a_hand_nomination_without_asking_lexora(isolate_decision_precedents):
    mat = material(
        "msg-3",
        stop_reason="human",
        human_stop="already_reviewed",
        human_stop_pr_ref="SpirrowGames/spirrow-magickit#166",
    )
    hint = await compute(mat, [esc("msg-2"), r6_note("msg-3")])
    assert (hint.kind, hint.template) == (dp.KIND_TEMPLATE, dp.TEMPLATE_ALREADY_REVIEWED)
    assert hint.draft_freeform == "NEXT: pr-review SpirrowGames/spirrow-magickit#166"
    assert hint.recipient == "" and hint.option_id is None
    isolate_decision_precedents.search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kw",
    [
        {"parked_lane": "merge_wait", "human_stop_pr_ref": "o/r#1"},  # merge 待ちは除く
        {"human_stop_pr_ref": None},  # PR が分からない
    ],
)
async def test_r6_is_not_drafted_for_merge_wait_or_without_a_ref(isolate_decision_precedents, kw):
    mat = material("msg-3", stop_reason="human", human_stop="already_reviewed", **kw)
    hint = await compute(mat, [r6_note("msg-3")])
    assert hint.kind == dp.KIND_NONE
    isolate_decision_precedents.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_absent_next_drafts_continue_to_the_previous_author(isolate_decision_precedents):
    mat = material("msg-3", stop_reason="no_handoff_to_human")
    messages = [m("msg-2", "Einstein", "レビュー済み"), m("msg-3", "Heisenberg", "実装した")]
    hint = await compute(mat, messages)
    assert (hint.kind, hint.template) == (dp.KIND_TEMPLATE, dp.TEMPLATE_ABSENT_NEXT)
    assert hint.draft_freeform == "承認済みの手順どおり継続。待機中の投稿にも NEXT を付ける"
    assert hint.recipient == "Heisenberg"
    isolate_decision_precedents.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_i_with_a_merged_pr_drafts_read_only_to_the_original_next(
    isolate_decision_precedents,
):
    merged = isolate_decision_precedents.pr_merged
    merged.return_value = True
    held = m("msg-2", "Bohr", f"{PR_URL} は確認した。\n\nNEXT: Heisenberg")
    mat = material("msg-3", stop_reason="human", human_stop="guard_i_redirect")
    hint = await compute(mat, [held, guard_relay("msg-3")])
    assert (hint.kind, hint.template) == (dp.KIND_TEMPLATE, dp.TEMPLATE_GUARD_I_MERGED)
    assert hint.draft_freeform == "読み取りの確認のみ。進めてよい"
    assert hint.recipient == "Heisenberg"
    assert hint.pr_ref == "SpirrowGames/spirrow-magickit#166"
    merged.assert_awaited_once_with("SpirrowGames", "spirrow-magickit", 166)
    isolate_decision_precedents.search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [False, None])
async def test_guard_i_with_an_open_or_unknown_pr_is_not_drafted(
    isolate_decision_precedents, state
):
    isolate_decision_precedents.pr_merged.return_value = state
    held = m("msg-2", "Bohr", f"{PR_URL}\n\nNEXT: Heisenberg")
    mat = material("msg-3", stop_reason="human", human_stop="guard_i_redirect")
    hint = await compute(mat, [held, guard_relay("msg-3")])
    assert hint.kind == dp.KIND_NONE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "PR は無い。\n\nNEXT: Heisenberg",
        "SpirrowGames/a#1 と SpirrowGames/b#2 を見た。\n\nNEXT: Heisenberg",
        "#166 だけでは repo が決まらない。\n\nNEXT: Heisenberg",
    ],
)
async def test_guard_i_needs_exactly_one_pr(isolate_decision_precedents, body):
    isolate_decision_precedents.pr_merged.return_value = True
    mat = material("msg-3", stop_reason="human", human_stop="guard_i_redirect")
    hint = await compute(mat, [m("msg-2", "Bohr", body), guard_relay("msg-3")])
    assert hint.kind == dp.KIND_NONE
    isolate_decision_precedents.pr_merged.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_routes_get_no_hint(isolate_decision_precedents):
    mat = material("msg-3", stop_reason="round_cap")
    hint = await compute(mat, [m("msg-3", "Bohr", "まだ続く")])
    assert hint.kind == dp.KIND_NONE and hint.outcome == "route:round_cap"
    isolate_decision_precedents.search.assert_not_awaited()


def test_pr_refs_follow_mindwire_parse_pr_ref():
    text = f"{PR_URL} と SpirrowGames/spirrow-magickit#166 (同じ) と o/r#2、#9 は数えない"
    assert dp.pr_refs(text) == [
        ("SpirrowGames", "spirrow-magickit", 166),
        ("o", "r", 2),
    ]


@pytest.mark.asyncio
async def test_pr_merged_reads_the_github_payload(monkeypatch):
    from magickit.mcp import github_dispatch

    calls = []

    async def fake_call(method, params, pat):
        calls.append(params)
        return {"content": [{"type": "text", "text": '{"merged": true, "state": "closed"}'}]}

    monkeypatch.setattr(github_dispatch, "_resolve_pat", lambda env: "pat")
    monkeypatch.setattr(github_dispatch, "_mcp_call", fake_call)
    assert await REAL_PR_MERGED("o", "r", 3) is True
    assert calls[0]["arguments"] == {"method": "get", "owner": "o", "repo": "r", "pullNumber": 3}

    async def broken(method, params, pat):
        raise RuntimeError("github down")

    monkeypatch.setattr(github_dispatch, "_mcp_call", broken)
    assert await REAL_PR_MERGED("o", "r", 3) is None


# ===========================================================================
# 作るのは 1 回、画面は保存済みを読む
# ===========================================================================


@pytest.mark.asyncio
async def test_a_hint_is_made_once_and_read_back(isolate_decision_precedents, monkeypatch):
    monkeypatch.setattr(dp, "get_hint", REAL_GET_PRECEDENT_HINT)
    search = isolate_decision_precedents.search
    search.return_value = found()
    mat, messages = material("msg-2"), [esc("msg-2")]
    first = await dp.get_hint(PROJECT, THREAD, mat, messages, thread(messages))
    second = await dp.get_hint(PROJECT, THREAD, mat, messages, thread(messages))
    assert first is not None and second is not None
    assert second.match == first.match and second.kind == dp.KIND_PRECEDENT
    assert search.await_count == 1


@pytest.mark.asyncio
async def test_a_failure_is_stored_and_not_retried(isolate_decision_precedents, monkeypatch):
    monkeypatch.setattr(dp, "get_hint", REAL_GET_PRECEDENT_HINT)
    search = isolate_decision_precedents.search
    search.return_value = ps.PrecedentSearchResult(
        outcome=ps.OUTCOME_UNAVAILABLE, error="timed out", timed_out=True
    )
    mat, messages = material("msg-2"), [esc("msg-2")]
    for _ in range(2):
        got = await dp.get_hint(PROJECT, THREAD, mat, messages, thread(messages))
        assert got is not None and got.kind == dp.KIND_NONE
    assert search.await_count == 1
    stored = await isolate_decision_precedents.store.get(
        project=PROJECT,
        thread_id=THREAD,
        head_msg_id="msg-2",
        material_fp=dp.material_fingerprint(mat),
    )
    assert stored.outcome == ps.OUTCOME_UNAVAILABLE and stored.error == "timed out"


@pytest.mark.asyncio
async def test_a_changed_stop_kind_is_made_again(isolate_decision_precedents, monkeypatch):
    """head が同じでも停止の種類が変われば指紋が変わる。"""
    monkeypatch.setattr(dp, "get_hint", REAL_GET_PRECEDENT_HINT)
    messages = [r6_note("msg-3")]
    plain = material("msg-3", stop_reason="human")
    r6 = material(
        "msg-3", stop_reason="human", human_stop="already_reviewed", human_stop_pr_ref="o/r#1"
    )
    assert dp.material_fingerprint(plain) != dp.material_fingerprint(r6)
    assert (await dp.get_hint(PROJECT, THREAD, plain, messages, thread(messages))).kind == "none"
    got = await dp.get_hint(PROJECT, THREAD, r6, messages, thread(messages))
    assert got.template == dp.TEMPLATE_ALREADY_REVIEWED


@pytest.mark.asyncio
async def test_a_slow_match_does_not_hold_the_page(isolate_decision_precedents, monkeypatch):
    monkeypatch.setattr(dp, "get_hint", REAL_GET_PRECEDENT_HINT)
    release = asyncio.Event()

    async def slow(**_kw):
        await release.wait()
        return found()

    isolate_decision_precedents.search.side_effect = slow
    mat, messages = material("msg-2"), [esc("msg-2")]
    got = await dp.get_hint(PROJECT, THREAD, mat, messages, thread(messages), wait_seconds=0.05)
    assert got is None
    release.set()
    await asyncio.gather(*dp.drain_for_tests())
    got = await dp.get_hint(PROJECT, THREAD, mat, messages, thread(messages))
    assert got.kind == dp.KIND_PRECEDENT


@pytest.mark.asyncio
async def test_disabled_makes_nothing(isolate_decision_precedents, monkeypatch):
    monkeypatch.setattr(dp, "get_hint", REAL_GET_PRECEDENT_HINT)
    mat, messages = material("msg-2"), [esc("msg-2")]
    got = await dp.get_hint(
        PROJECT,
        THREAD,
        mat,
        messages,
        thread(messages),
        settings=Settings(precedent_match_enabled=False),
    )
    assert got is None
    isolate_decision_precedents.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_material_put_starts_the_hint_in_the_background(
    isolate_decision_precedents, isolated_material_store, monkeypatch
):
    monkeypatch.setattr(dp, "schedule_for_material", REAL_PRECEDENT_SCHEDULE_FOR_MATERIAL)
    isolate_decision_precedents.search.return_value = found()
    messages = [esc("msg-2")]
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(messages)):
        r = await _request(
            "PUT",
            f"/v1/decisions/{PROJECT}/{THREAD}/material",
            json=_put_body(question="PR #12 を merge してよいか"),
        )
        assert r.status_code == 200
        await asyncio.gather(*dp.drain_for_tests())
        await asyncio.gather(*dp.drain_for_tests())
    stored = await isolate_decision_precedents.store.get(
        project=PROJECT,
        thread_id=THREAD,
        head_msg_id="msg-2",
        material_fp=dp.material_fingerprint(
            material("msg-2", question="PR #12 を merge してよいか")
        ),
    )
    assert stored is not None and stored.kind == dp.KIND_PRECEDENT


@pytest.mark.asyncio
async def test_a_thread_past_the_material_gets_no_hint(
    isolate_decision_precedents, isolated_material_store, monkeypatch
):
    monkeypatch.setattr(dp, "schedule_for_material", REAL_PRECEDENT_SCHEDULE_FOR_MATERIAL)
    messages = [esc("msg-2"), m("msg-3", "Bohr", "続き")]
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(messages)):
        await _request("PUT", f"/v1/decisions/{PROJECT}/{THREAD}/material", json=_put_body())
        await asyncio.gather(*dp.drain_for_tests())
    isolate_decision_precedents.search.assert_not_awaited()


# ===========================================================================
# カード
# ===========================================================================


async def put_material(store_factory, head: str, **kw: Any) -> dict[str, Any]:
    values = {
        "signature": None,
        "question": "PR #12 を merge してよいか",
        "options": OPTIONS,
        "recommendation": "B",
        "recommendation_reason": "慎重に",
        "unknowns": None,
    }
    values.update(kw)
    await store_factory().put_material(
        project=PROJECT, thread_id=THREAD, head_msg_id=head, **values
    )
    return await store_factory().get_material(project=PROJECT, thread_id=THREAD)


async def store_hint(isolate, mat: dict[str, Any], hint: dp.PrecedentHint) -> None:
    await isolate.store.put(
        project=PROJECT,
        thread_id=THREAD,
        head_msg_id=mat["head_msg_id"],
        material_fp=dp.material_fingerprint(mat),
        kind=hint.kind,
        hint=hint.payload(),
        outcome=hint.outcome,
        error=hint.error,
        tier=hint.tier,
    )


def precedent_hint(mat: dict[str, Any], **kw: Any) -> dp.PrecedentHint:
    base = {
        "head_msg_id": mat["head_msg_id"],
        "material_fp": dp.material_fingerprint(mat),
        "kind": dp.KIND_PRECEDENT,
        "outcome": ps.OUTCOME_HITS,
        "match": found().matches[0].summary(),
        "option_id": "A",
        "draft_freeform": "前例どおり merge してよい。",
    }
    base.update(kw)
    return dp.PrecedentHint(**base)


async def page(messages: list[dict[str, Any]]) -> str:
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(messages)):
        r = await _request("GET", f"/dashboard/decisions/{PROJECT}/{THREAD}")
    assert r.status_code == 200, r.text
    return r.text


def apply_form(text: str) -> dict[str, str] | None:
    match = re.search(r'<form[^>]*id="decision-precedent-apply".*?</form>', text, re.S)
    if match is None:
        return None
    return {
        name: html_lib.unescape(value)
        for name, value in re.findall(
            r'<input type="hidden" name="([^"]+)" value="([^"]*)">', match.group(0)
        )
    }


def checked_radio(text: str) -> str:
    radios = re.findall(
        r'<input type="radio" name="content" value="([^"]*)"[^>]*?(checked)?>', text, re.S
    )
    return html_lib.unescape(next(v for v, c in radios if c))


def selected_target(text: str) -> str:
    select = text.split('id="np-select"')[1].split("</select>")[0]
    return re.search(r'<option value="([^"]*)"[^>]*selected', select, re.S).group(1)


@pytest.mark.asyncio
async def test_the_card_shows_the_precedent_and_prefills_the_form(
    isolate_decision_precedents, isolated_material_store, monkeypatch
):
    mat = await put_material(isolated_material_store, "msg-2")
    isolate_decision_precedents.get_hint.return_value = precedent_hint(mat)
    text = await page([m("msg-1", "Heisenberg", "実装"), esc("msg-2")])

    assert 'class="decision-precedent"' in text
    assert "P-7" in text and "CI が緑なら merge してよい" in text and "常設" in text
    assert '原則: <span class="pre-wrap">CI 緑なら進める</span>' in text
    # Jev の行の近く (判断フォームの中、送信の前)。
    assert text.index('class="decision-precedent"') < text.index('class="decision-submit"')
    # 初期値: 提案の選択肢 (推奨の B ではなく A) と下書き。
    assert checked_radio(text) == "A: merge する"
    assert "前例どおり merge してよい。</textarea>" in text
    # 「前例どおり送る」は別 form を form 属性で送る。中身は提案そのもの。
    assert 'form="decision-precedent-apply"' in text
    form = apply_form(text)
    assert form == {
        "_decision_form": "1",
        "type": "decide",
        "author": "human",
        "_return_to": "/dashboard/decisions",
        "content": "A: merge する",
        "_freeform": "前例どおり merge してよい。",
        "next_participant": "Heisenberg",  # 直前に作業していた人 (decision_next の既定)
        "_prec_scope": "project",
    }
    assert selected_target(text) == "Heisenberg"
    # 判例へのリンクは Magickit のチャットルーム、その裁定の発言まで。
    assert "/dashboard/chatroom?project=spirrow-magickit&amp;thread=T-old#msg-9" in text


@pytest.mark.asyncio
async def test_the_r6_template_prefills_the_hand_nomination_with_no_target(
    isolate_decision_precedents, isolated_material_store
):
    mat = await put_material(
        isolated_material_store,
        "msg-3",
        stop_reason="human",
        human_stop="already_reviewed",
        human_stop_pr_ref="SpirrowGames/spirrow-magickit#166",
    )
    isolate_decision_precedents.get_hint.return_value = dp.PrecedentHint(
        head_msg_id="msg-3",
        material_fp=dp.material_fingerprint(mat),
        kind=dp.KIND_TEMPLATE,
        outcome=dp.TEMPLATE_ALREADY_REVIEWED,
        template=dp.TEMPLATE_ALREADY_REVIEWED,
        draft_freeform="NEXT: pr-review SpirrowGames/spirrow-magickit#166",
        recipient="",
        pr_ref="SpirrowGames/spirrow-magickit#166",
    )
    text = await page([esc("msg-2"), r6_note("msg-3")])
    assert "定型文" in text and "R6" in text
    assert checked_radio(text) == decisions_module._FREEFORM_ONLY_VALUE
    assert selected_target(text) == ""
    form = apply_form(text)
    assert form["_freeform"] == "NEXT: pr-review SpirrowGames/spirrow-magickit#166"
    assert (
        form["next_participant"] == "" and form["content"] == decisions_module._FREEFORM_ONLY_VALUE
    )


@pytest.mark.asyncio
async def test_a_recipient_outside_the_choices_is_dropped_and_no_apply(
    isolate_decision_precedents, isolated_material_store, monkeypatch
):
    mat = await put_material(isolated_material_store, "msg-3", stop_reason="no_handoff_to_human")
    isolate_decision_precedents.get_hint.return_value = dp.PrecedentHint(
        head_msg_id="msg-3",
        material_fp=dp.material_fingerprint(mat),
        kind=dp.KIND_TEMPLATE,
        outcome=dp.TEMPLATE_ABSENT_NEXT,
        template=dp.TEMPLATE_ABSENT_NEXT,
        draft_freeform=dp.DRAFT_ABSENT_NEXT,
        recipient="Someone",
    )
    # 直前の作業者も候補に無い → 宛先は「送らない」→ 下書きに NEXT 行が無い ∴ ボタンなし。
    text = await page([m("msg-3", "pr-gate-relay", "通知\n\nNEXT: human")])
    assert "提案の宛先は宛先の候補にないため外しました" in text
    assert apply_form(text) is None and 'form="decision-precedent-apply"' not in text


@pytest.mark.asyncio
async def test_no_hint_draws_the_page_as_before(
    isolate_decision_precedents, isolated_material_store
):
    await put_material(isolated_material_store, "msg-2")
    text = await page([esc("msg-2")])
    assert 'class="decision-precedent"' not in text and apply_form(text) is None
    assert checked_radio(text) == decisions_module._FREEFORM_ONLY_VALUE


@pytest.mark.asyncio
async def test_an_unreadable_hint_store_draws_the_page_as_before(
    isolate_decision_precedents, isolated_material_store, monkeypatch
):
    monkeypatch.setattr(dp, "get_hint", REAL_GET_PRECEDENT_HINT)

    class Broken:
        async def get(self, **_kw):
            raise RuntimeError("database is locked")

        async def put(self, **_kw):
            raise RuntimeError("database is locked")

    monkeypatch.setattr(dp, "_store", lambda settings: Broken())
    await put_material(isolated_material_store, "msg-2")
    text = await page([esc("msg-2")])
    assert 'name="_decision_form"' in text


def test_the_templates_do_not_unescape():
    for name in ("precedent_hint.html", "precedent_apply_form.html"):
        with open(f"src/magickit/templates/partials/{name}", encoding="utf-8") as f:
            assert "|safe" not in f.read()


# ===========================================================================
# 送信: 同じ検査を通り、提案どおりかを判例に残す
# ===========================================================================


async def post(form: dict[str, str], messages: list[dict[str, Any]]):
    adapter = fake_adapter(messages)
    gate = AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))
    with (
        patch.object(chatroom_tools, "_check_role_allowed", gate),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        r = await _request("POST", f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=form)
    return r, adapter


@pytest.mark.asyncio
async def test_the_apply_form_posts_through_the_same_checks_and_records_followed(
    isolate_decision_precedents, isolated_material_store, isolated_precedent_store
):
    messages = [m("msg-1", "Heisenberg", "実装"), esc("msg-2")]
    mat = await put_material(isolated_material_store, "msg-2")
    hint = precedent_hint(mat)
    isolate_decision_precedents.get_hint.return_value = hint
    await store_hint(isolate_decision_precedents, mat, hint)

    form = apply_form(await page(messages))
    r, adapter = await post(form, messages)

    assert r.status_code == 303, r.text
    sent = adapter.post_message.await_args.kwargs
    assert sent["author"] == "human" and sent["type"] == "decide"
    assert "A: merge する" in sent["content"] and "前例どおり merge してよい。" in sent["content"]
    [row] = await isolated_precedent_store().list_precedents()
    assert row["hint_kind"] == dp.KIND_PRECEDENT and row["hint_precedent_id"] == 7
    assert row["hint_followed"] is True
    assert row["hint"]["quote"] == "CI が緑なら merge してよい"


@pytest.mark.asyncio
async def test_a_changed_answer_is_recorded_as_not_followed(
    isolate_decision_precedents, isolated_material_store, isolated_precedent_store
):
    messages = [esc("msg-2")]
    mat = await put_material(isolated_material_store, "msg-2")
    await store_hint(isolate_decision_precedents, mat, precedent_hint(mat))
    form = {
        "_decision_form": "1",
        "type": "decide",
        "author": "human",
        "content": "B: 待つ",
        "_freeform": "今回は待つ",
        "next_participant": "Bohr",
        "_prec_scope": "project",
    }
    r, _ = await post(form, messages)
    assert r.status_code == 303
    [row] = await isolated_precedent_store().list_precedents()
    assert row["hint_followed"] is False and row["hint_precedent_id"] == 7


@pytest.mark.asyncio
async def test_without_a_hint_the_columns_stay_empty(
    isolate_decision_precedents, isolated_material_store, isolated_precedent_store
):
    messages = [esc("msg-2")]
    await put_material(isolated_material_store, "msg-2")
    form = {
        "_decision_form": "1",
        "type": "decide",
        "author": "human",
        "content": "A: merge する",
        "next_participant": "Bohr",
        "_prec_scope": "project",
    }
    r, _ = await post(form, messages)
    assert r.status_code == 303
    [row] = await isolated_precedent_store().list_precedents()
    assert (row["hint_kind"], row["hint_precedent_id"], row["hint_followed"], row["hint"]) == (
        None,
        None,
        None,
        None,
    )


def test_suggestion_columns_compare_option_text_and_template_recipient():
    hint = dp.PrecedentHint(
        head_msg_id="h",
        material_fp="f",
        kind=dp.KIND_TEMPLATE,
        outcome="absent_next",
        template="absent_next",
        draft_freeform="続けて",
        recipient="Heisenberg",
    )
    same = dp.suggestion_columns(
        hint, chosen_option=None, freeform=" 続けて\n", next_participant="Heisenberg"
    )
    assert same["hint_followed"] is True and same["hint_precedent_id"] is None
    other = dp.suggestion_columns(
        hint, chosen_option=None, freeform="続けて", next_participant="Bohr"
    )
    assert other["hint_followed"] is False
    assert dp.suggestion_columns(None, chosen_option=None, freeform="", next_participant="") == {}
