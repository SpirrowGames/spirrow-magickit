"""判例のヒント — 画面と送信の側 (T-precedent-hints-on-decision-cards 設計 v2〜v5)。"""

from __future__ import annotations

import pytest

from tests.unit.test_escalation_labels import PROJECT, THREAD, _request

PATH = f"/v1/decisions/{PROJECT}/{THREAD}/material"


@pytest.mark.asyncio
async def test_put_stores_human_stop_and_does_not_carry_it_over(isolated_material_store):
    r = await _request("PUT", PATH, json={
        "head_msg_id": "msg-2", "human_stop": "already_reviewed",
        "human_stop_pr_ref": "SpirrowGames/spirrow-magickit#12",
    })
    assert r.status_code == 200, r.text
    mat = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert mat["human_stop"] == "already_reviewed"
    assert mat["human_stop_pr_ref"] == "SpirrowGames/spirrow-magickit#12"
    # 次の PUT に無ければ NULL (前の値を持ち越さない)
    r = await _request("PUT", PATH, json={"head_msg_id": "msg-3"})
    assert r.status_code == 200
    mat = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert mat["human_stop"] is None and mat["human_stop_pr_ref"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [123, "", "x" * 201, ["a"], {"a": 1}])
async def test_put_ignores_malformed_human_stop(isolated_material_store, bad):
    r = await _request("PUT", PATH, json={"head_msg_id": "msg-2", "human_stop": bad})
    assert r.status_code == 200, r.text
    mat = await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD)
    assert mat["human_stop"] is None


# ---------------------------------------------------------------------------
# 採用した提案の送信と送信権 (設計 v4 C・送信権、v5)。R6 の定型文のカードで
# 確かめる (LLM も判例も要らない。送信権の扱いは判例の提案と同じ経路)。
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402
import sqlite3  # noqa: E402
from unittest.mock import AsyncMock, patch  # noqa: E402

from magickit.core import decision_precedent_hints as core  # noqa: E402
from magickit.mcp.tools import chatroom as chatroom_tools  # noqa: E402
from magickit.web import decision_precedent_hints as ph  # noqa: E402
from magickit.web import decisions  # noqa: E402
from tests.unit.test_escalation_labels import (  # noqa: E402
    decision_post,
    esc,
    fake_adapter,
    m,
    put_material,
)

PR_REF = "SpirrowGames/spirrow-magickit#12"
SENTINEL = decisions._FREEFORM_ONLY_VALUE
R6_BODY = f"NEXT: pr-review {PR_REF}"


@pytest.fixture(autouse=True)
def _configured():
    from magickit.config import Settings

    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


@pytest.fixture
def stores(tmp_path, monkeypatch):
    db = str(tmp_path / "hints.sqlite")
    claims = core.DecisionProposalClaimStore(db)
    monkeypatch.setattr(ph, "claim_store", lambda settings=None: claims)
    monkeypatch.setattr(ph, "shown_store", lambda settings=None: core.DecisionPrecedentShownStore(db))
    monkeypatch.setattr(
        decisions, "_participant_choices_registered",
        AsyncMock(return_value=(["Bohr", "Heisenberg", "Einstein"], set(), False)),
    )
    return db, claims


async def _r6_card(isolated_material_store) -> list[dict]:
    await put_material(
        isolated_material_store, "msg-2", stop_reason="human",
        human_stop="already_reviewed", human_stop_pr_ref=PR_REF,
    )
    return [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]


async def _proposal(msgs) -> ph.Proposal:
    material = await decisions._get_material_store().get_material(
        project=PROJECT, thread_id=THREAD
    )
    hints = await ph.card_hints(
        PROJECT, THREAD, material, msgs, {"last_msg_id": msgs[-1]["msg_id"]},
        ["Bohr", "Heisenberg"], compute=False,
    )
    assert hints.proposal is not None
    return hints.proposal


def _form(p: ph.Proposal, **over) -> dict:
    form = {
        "content": SENTINEL, "_freeform": p.body, "next_participant": p.target,
        "_adopted_proposal": p.adopted_value,
    }
    form.update(over)
    return form


@pytest.mark.asyncio
async def test_adopted_send_as_suggested_records_one_update(isolated_material_store, stores):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    assert p.target == "" and p.body == R6_BODY and p.option_id == SENTINEL
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, _form(p))
    assert r.status_code == 303, r.text
    assert adapter.post_message.await_count == 1
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "sent" and row["outcome"] == "as_suggested"
    assert row["msg_id"] == "msg-answer" and row["subject"] == "template:r6_already_reviewed"


@pytest.mark.asyncio
async def test_adopted_then_edited_is_changed(isolated_material_store, stores):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    r = await decision_post(fake_adapter(msgs), _form(p, _freeform="確認しました。\n" + R6_BODY))
    assert r.status_code == 303, r.text
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["outcome"] == "changed"


@pytest.mark.asyncio
async def test_manual_send_without_adoption_makes_no_claim(isolated_material_store, stores):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    r = await decision_post(fake_adapter(msgs), _form(p, _adopted_proposal=""))
    assert r.status_code == 303, r.text
    assert await claims.list_rows() == []


@pytest.mark.asyncio
async def test_invalid_adoption_does_not_send_and_releases(isolated_material_store, stores):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, _form(p, _adopted_proposal=f"{p.proposal_id} deadbeef"))
    assert r.status_code != 303
    assert "提案が無効になった" in r.text
    assert adapter.post_message.await_count == 0
    assert await claims.list_rows() == []


@pytest.mark.asyncio
async def test_guard_refusal_before_post_leaves_no_claim(isolated_material_store, stores):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    refusal = {"error_type": "UnknownParticipantError", "error": "no"}
    with patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=refusal)):
        data = {"_decision_form": "1", "type": "decide", "author": "human", **_form(p)}
        with (
            patch.object(chatroom_tools, "_check_role_allowed", AsyncMock(
                return_value=chatroom_tools._RoleDecision(error=None, role=None))),
            patch.object(chatroom_tools, "_adapter", return_value=adapter),
        ):
            r = await _request(
                "POST", f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=data
            )
    assert r.status_code != 303
    assert adapter.post_message.await_count == 0
    assert await claims.list_rows() == []  # 再試行できる
    r = await decision_post(adapter, _form(p))
    assert r.status_code == 303, r.text


@pytest.mark.asyncio
async def test_concurrent_adopted_posts_send_once(isolated_material_store, stores):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    data = {"_decision_form": "1", "type": "decide", "author": "human", **_form(p)}
    url = f"/ui/projects/{PROJECT}/threads/{THREAD}/messages"
    with (
        patch.object(chatroom_tools, "_check_role_allowed", AsyncMock(
            return_value=chatroom_tools._RoleDecision(error=None, role=None))),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        r1, r2 = await asyncio.gather(
            _request("POST", url, data=data), _request("POST", url, data=data)
        )
    assert sorted([r1.status_code == 303, r2.status_code == 303]) == [False, True]
    assert adapter.post_message.await_count == 1
    loser = r1 if r1.status_code != 303 else r2
    assert "送信済みか送信中" in loser.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", ["ChatroomStateError", "ChatroomServerError"])
async def test_structured_error_after_post_is_unknown_and_not_resendable(
    isolated_material_store, stores, error_type
):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    adapter.post_message = AsyncMock(return_value={"error_type": error_type, "error": "x"})
    r = await decision_post(adapter, _form(p))
    assert r.status_code != 303
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "unknown"
    r = await decision_post(adapter, _form(p))
    assert "送信済みか送信中" in r.text
    assert adapter.post_message.await_count == 1
    hints = await ph.card_hints(
        PROJECT, THREAD, await decisions._get_material_store().get_material(
            project=PROJECT, thread_id=THREAD), msgs, {"last_msg_id": "msg-2"}, ["Bohr"],
        compute=False,
    )
    assert hints.blocked and not hints.buttons
    assert "2 回投稿されることがあります" in hints.notice()


@pytest.mark.asyncio
async def test_exception_from_post_is_unknown(isolated_material_store, stores):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    adapter.post_message = AsyncMock(side_effect=TimeoutError("slow"))
    r = await decision_post(adapter, _form(p))
    assert r.status_code != 303
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "unknown"


@pytest.mark.asyncio
async def test_success_update_failure_leaves_pending_and_blocks_resend(
    isolated_material_store, stores, monkeypatch
):
    db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)

    async def broken(**_kw):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(claims, "mark_sent", broken)
    r = await decision_post(adapter, _form(p))
    assert r.status_code == 303, r.text  # 投稿は済んでいる
    with sqlite3.connect(db) as raw:
        assert raw.execute("SELECT state FROM decision_proposal_send_claims").fetchall() == [
            ("pending",)
        ]
    r = await decision_post(adapter, _form(p))
    assert "送信済みか送信中" in r.text
    assert adapter.post_message.await_count == 1


class _Halt(BaseException):
    """``except Exception`` で捕まらない打ち切り (プロセス停止の代わり)。"""


@pytest.mark.asyncio
async def test_halt_after_claim_before_post_leaves_committed_pending(
    isolated_material_store, stores
):
    db, _claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        claim, refusal = await ph.begin_send(
            PROJECT, THREAD, (p.proposal_id, p.plan_hash),
            content=SENTINEL, next_participant="", freeform=p.body,
        )
    assert refusal is None and claim is not None
    # ここで打ち切る (投稿も settle もしない)。別の接続から読む。
    with sqlite3.connect(db) as raw:
        assert raw.execute("SELECT state FROM decision_proposal_send_claims").fetchall() == [
            ("pending",)
        ]
    material = await decisions._get_material_store().get_material(
        project=PROJECT, thread_id=THREAD)
    hints = await ph.card_hints(
        PROJECT, THREAD, material, msgs, {"last_msg_id": "msg-2"}, ["Bohr"], compute=False)
    assert hints.blocked and not hints.buttons


@pytest.mark.asyncio
async def test_halt_after_post_leaves_pending(isolated_material_store, stores, monkeypatch):
    db, _claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    from magickit.web import chatroom_writes

    async def halt(adapter, **kw):
        await adapter.post_message(**kw)
        raise _Halt()

    monkeypatch.setattr(chatroom_writes, "_post_via_adapter", halt)
    adapter = fake_adapter(msgs)
    with pytest.raises(BaseException):
        await decision_post(adapter, _form(p))
    with sqlite3.connect(db) as raw:
        assert raw.execute("SELECT state FROM decision_proposal_send_claims").fetchall() == [
            ("pending",)
        ]
    monkeypatch.undo()
