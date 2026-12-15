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


# ---------------------------------------------------------------------------
# カードの表示 (設計 v4 C、v5 Obj-4-4) と照合の入口 (設計 v4 B)。Lexora は
# ``ph.infer`` を差し替える (呼ばれた回数で「LLM を呼ばない」を確かめる)。
# ---------------------------------------------------------------------------

from magickit.config import Settings  # noqa: E402
from tests.unit.test_escalation_labels import page_get  # noqa: E402

CHOICES = ["Bohr", "Heisenberg", "Einstein"]


def _prec(pid: str, kind: str) -> dict:
    return {
        "precedent_id": pid, "version": 1, "kind": kind, "narrows": None,
        "principle": f"{pid} の原則：細かい実装の選択は担当が決める",
        "applies_when": [f"{pid} 当たる条件"],
        "does_not_apply_when": [f"{pid} 除外条件"],
        "source_project": PROJECT, "source_thread_id": "T-x", "source_msg_id": "msg-1",
        "status": "active", "projects": [PROJECT],
    }


class _Precedents:
    def __init__(self, rows):
        self.rows = rows

    async def active_for_project(self, project):
        return list(self.rows)


@pytest.fixture
def lexora(monkeypatch):
    """判例ストアと Lexora を差し替える。``calls`` に呼ばれた回数が入る。"""
    state = {"rows": [], "hits": [], "calls": 0}

    async def fake_infer(material, precedents, *, settings):
        state["calls"] += 1
        return core.Verified(matches=tuple(
            core.Match(precedent_id=p["precedent_id"], version=1, kind=p["kind"],
                       quote=f"{p['precedent_id']} 当たる条件",
                       source_msg=f"{PROJECT}/T-x#msg-1")
            for p in precedents if p["precedent_id"] in state["hits"]
        ))

    monkeypatch.setattr(ph, "infer", fake_infer)
    monkeypatch.setattr(ph, "_precedent_store", lambda settings: _Precedents(state["rows"]))
    monkeypatch.setattr(
        ph, "get_settings", lambda: Settings(decision_precedent_hint_enabled=True)
    )
    return state


async def _hints(msgs, choices=CHOICES):
    material = await decisions._get_material_store().get_material(
        project=PROJECT, thread_id=THREAD
    )
    return await ph.card_hints(
        PROJECT, THREAD, material, msgs, {"last_msg_id": msgs[-1]["msg_id"]}, choices,
        wait_seconds=5,
    )


async def _human_gate_card(store, author="Einstein", **kw):
    await put_material(store, "msg-2", stop_reason="human", **kw)
    return [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2", author)]


@pytest.mark.asyncio
async def test_human_gate_card_no_ask_proposes_to_head_author(isolated_material_store, lexora):
    lexora["rows"] = [_prec("P-1", "no_ask"), _prec("P-2", "no_human_task")]
    lexora["hits"] = ["P-1", "P-2"]
    msgs = await _human_gate_card(isolated_material_store)
    hints = await _hints(msgs)
    assert lexora["calls"] == 1
    assert hints.proposal is not None and hints.proposal.target == "Einstein"
    assert hints.proposal.option_id == SENTINEL
    assert [x.ref() for x in hints.decision.basis] == ["P-1@1"]
    # 種類が合わない判例は参考だけ
    assert [x.ref() for x in hints.decision.reference] == ["P-2@1"]
    assert hints.proposal.body == core.draft_body("no_ask", hints.decision.basis)


@pytest.mark.asyncio
async def test_operator_work_card_uses_only_no_human_task(isolated_material_store, lexora):
    lexora["rows"] = [_prec("P-1", "no_ask")]
    lexora["hits"] = ["P-1"]
    msgs = await _human_gate_card(isolated_material_store, parked_lane="operator_work")
    hints = await _hints(msgs)
    assert hints.gate == core.GATE_MATCH_OPERATOR_WORK
    assert hints.proposal is None
    assert [x.ref() for x in hints.decision.reference] == ["P-1@1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("author", ["Fermi", "conductor-relay", "human"])
async def test_head_author_not_sendable_is_reference_only(
    isolated_material_store, lexora, author
):
    lexora["rows"] = [_prec("P-1", "no_ask")]
    lexora["hits"] = ["P-1"]
    msgs = await _human_gate_card(isolated_material_store, author=author)
    hints = await _hints(msgs, CHOICES + ["conductor-relay", "human"])
    assert hints.proposal is None and not hints.buttons
    if author == "Fermi":
        # 照合はしたが宛先が決まらない → 根拠を参考に落とす
        assert [x.ref() for x in hints.decision.reference] == ["P-1@1"]
    else:
        # システムの作者・human の head は規則 1 の外 (照合もしない)
        assert lexora["calls"] == 0 and hints.decision.basis == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kw", "head"),
    [
        ({"human_stop": "already_reviewed", "human_stop_pr_ref": PR_REF}, "esc"),
        ({"human_stop": "guard_i_redirect"}, "esc"),
        ({"human_stop": "already_reviewed"}, "esc"),  # pr_ref が欠けた R6
        ({}, "absent"),  # absent_next: head に NEXT が無い
        ({"protocol_violation": True}, "esc"),  # next_human だが止まった理由
    ],
)
async def test_mechanism_stops_never_call_llm_nor_show_precedents(
    isolated_material_store, lexora, kw, head
):
    lexora["rows"] = [_prec("P-1", "no_ask")]
    lexora["hits"] = ["P-1"]
    await put_material(isolated_material_store, "msg-2", stop_reason="absent_next"
                       if head == "absent" else "human", **kw)
    msgs = [m("msg-1", "Einstein", "x\n\nNEXT: Bohr"),
            m("msg-2", "Bohr", "待機します") if head == "absent" else esc("msg-2")]
    hints = await _hints(msgs)
    assert lexora["calls"] == 0
    assert hints.decision.basis == () and hints.decision.reference == ()
    assert not any(s.startswith("precedent:") for s in hints.shown_subjects())


@pytest.mark.asyncio
async def test_disabled_setting_does_not_call_llm(isolated_material_store, lexora, monkeypatch):
    monkeypatch.setattr(ph, "get_settings", lambda: Settings())
    lexora["rows"] = [_prec("P-1", "no_ask")]
    lexora["hits"] = ["P-1"]
    msgs = await _human_gate_card(isolated_material_store)
    hints = await _hints(msgs)
    assert lexora["calls"] == 0 and hints.proposal is None


@pytest.mark.asyncio
async def test_page_shows_two_buttons_and_records_shown_once(
    isolated_material_store, lexora, stores
):
    db, _claims = stores
    lexora["rows"] = [_prec("P-1", "no_ask")]
    lexora["hits"] = ["P-1"]
    msgs = await _human_gate_card(isolated_material_store)
    adapter = fake_adapter(msgs)
    r = await page_get(adapter)
    assert r.status_code == 200, r.text
    assert "前例どおり送る" in r.text and "提案を下書きに使う" in r.text
    assert 'id="precedent-send-form"' in r.text
    assert "P-1@1" in r.text and "P-1 当たる条件" in r.text
    # 判断 form の hidden は disabled (採用していない送信は通常の手動送信)
    assert 'name="_adopted_proposal" value="" disabled' in r.text
    # 「自由記述のみ」以外のラジオを選択済みにしない
    hints = await _hints(msgs)
    assert f'value="{hints.proposal.adopted_value}"' in r.text
    await page_get(adapter)
    with sqlite3.connect(db) as raw:
        subjects = sorted(
            s for (s,) in raw.execute("SELECT subject FROM decision_precedent_hint_shown")
        )
    assert subjects == sorted(
        [f"proposal:{hints.proposal.proposal_id}|precedent:no_ask", "precedent:P-1@1:basis"]
    )


@pytest.mark.asyncio
async def test_page_with_unsettled_claim_shows_notice_not_buttons(
    isolated_material_store, stores
):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        claim, refusal = await ph.begin_send(
            PROJECT, THREAD, (p.proposal_id, p.plan_hash),
            content=SENTINEL, next_participant="", freeform=p.body,
        )
    assert refusal is None
    r = await page_get(fake_adapter(msgs))
    assert r.status_code == 200, r.text
    assert "前例どおり送る" not in r.text and "提案を下書きに使う" not in r.text
    assert 'id="precedent-send-form"' not in r.text
    assert "2 回投稿されることがあります" in r.text


@pytest.mark.asyncio
async def test_template_card_page_shows_draft_and_buttons(isolated_material_store, stores):
    msgs = await _r6_card(isolated_material_store)
    r = await page_get(fake_adapter(msgs))
    assert r.status_code == 200, r.text
    assert "定型の下書き" in r.text and R6_BODY in r.text
    assert "前例どおり送る" in r.text
    assert "参考の判例" not in r.text


@pytest.mark.asyncio
async def test_label_stats_page_shows_proposal_rows(isolated_material_store, stores):
    msgs = await _r6_card(isolated_material_store)
    await page_get(fake_adapter(msgs))  # shown を 1 件
    p = await _proposal(msgs)
    r = await decision_post(fake_adapter(msgs), _form(p))
    assert r.status_code == 303, r.text
    r = await _request("GET", "/dashboard/decisions/label-stats")
    assert r.status_code == 200, r.text
    assert "決定カードの提案" in r.text
    assert "template:r6_already_reviewed" in r.text
    assert "<td>1</td><td>1</td><td>1</td><td>0</td>" in r.text
