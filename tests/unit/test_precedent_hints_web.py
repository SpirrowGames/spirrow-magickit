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
    with pytest.raises(_Halt):
        await decision_post(adapter, _form(p))
    # 打ち切ったのは投稿の後 (投稿は 1 回呼ばれている)
    assert adapter.post_message.await_count == 1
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
    assert "_adopted_proposal" not in _decision_form_values(r.text)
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


# ---------------------------------------------------------------------------
# PR-gate round 1 (PR #179) の指摘への追加
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["onlyid", "a  b", "a b c", " ", "a b "])
async def test_malformed_adoption_is_refused(isolated_material_store, stores, bad):
    """値があるのに形が崩れた ``_adopted_proposal`` は送らない (手動に落とさない)。"""
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, _form(p, _adopted_proposal=bad))
    assert r.status_code != 303
    assert "提案が無効になった" in r.text
    assert adapter.post_message.await_count == 0
    assert await claims.list_rows() == []
    assert ph.parse_adopted(None) is None and ph.parse_adopted("") is None


@pytest.mark.asyncio
async def test_malformed_adoption_while_claim_pending_does_not_post(
    isolated_material_store, stores
):
    _db, _claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        _claim, refusal = await ph.begin_send(
            PROJECT, THREAD, (p.proposal_id, p.plan_hash),
            content=SENTINEL, next_participant="", freeform=p.body,
        )
    assert refusal is None
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, _form(p, _adopted_proposal=p.proposal_id))
    assert r.status_code != 303
    assert adapter.post_message.await_count == 0


@pytest.mark.asyncio
async def test_begin_send_refusal_carries_code(isolated_material_store, stores):
    """拒否の理由は拒否を作った場所で決まる。文を変えても分類は変わらない。"""
    _db, _claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)

    async def _send():
        with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
            return await ph.begin_send(
                PROJECT, THREAD, (p.proposal_id, p.plan_hash),
                content=SENTINEL, next_participant="", freeform=p.body,
            )

    first_claim, first_refusal = await _send()
    assert first_refusal is None and first_claim is not None
    with patch.object(ph, "ALREADY_CLAIMED_NOTICE", "文を変えた"):
        claim, refusal = await _send()
    assert claim is None
    assert refusal == ph.SendRefusal("文を変えた", ph.REFUSAL_ALREADY_CLAIMED)
    # 提案が無効のときは理由を付けない (送信済みとは数えない)。
    claim, refusal = await ph.begin_send(
        PROJECT, THREAD, ph.MALFORMED_ADOPTION,
        content=SENTINEL, next_participant="", freeform=p.body,
    )
    assert claim is None and refusal == ph.SendRefusal(ph.INVALID_NOTICE)
    assert refusal.code == ""


@pytest.mark.asyncio
async def test_unsettled_notice_survives_proposal_loss(isolated_material_store, stores):
    """送信が unknown のまま提案が消えても (同じ head)、注意は出し続ける。"""
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    adapter.post_message = AsyncMock(side_effect=TimeoutError("slow"))
    await decision_post(adapter, _form(p))
    # 同じ head のまま、提案が作れない材料に替わる (human_stop が無くなる)
    await put_material(isolated_material_store, "msg-2", stop_reason="human")
    material = await decisions._get_material_store().get_material(
        project=PROJECT, thread_id=THREAD)
    hints = await ph.card_hints(
        PROJECT, THREAD, material, msgs, {"last_msg_id": "msg-2"}, ["Bohr"], compute=False)
    assert hints.proposal is None
    assert hints.blocked and "2 回投稿されることがあります" in hints.notice()
    r = await page_get(fake_adapter(msgs))
    assert r.status_code == 200, r.text
    assert "2 回投稿されることがあります" in r.text


@pytest.mark.asyncio
async def test_send_revalidates_after_claim(isolated_material_store, stores, monkeypatch):
    """送信権を取る間に同じ head の材料が差し替わったら、新しい中身で検証する。"""
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    real_claim = claims.claim

    async def claim_then_swap(**kw):
        ok = await real_claim(**kw)
        await put_material(
            isolated_material_store, "msg-2", stop_reason="human",
            human_stop="already_reviewed",
            human_stop_pr_ref="SpirrowGames/spirrow-magickit#99",
        )
        return ok

    monkeypatch.setattr(claims, "claim", claim_then_swap)
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, _form(p))
    assert r.status_code != 303
    assert "提案が無効になった" in r.text
    assert adapter.post_message.await_count == 0
    assert await claims.list_rows() == []


@pytest.mark.asyncio
async def test_send_refused_when_head_moves_after_claim(
    isolated_material_store, stores, monkeypatch
):
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    real_claim = claims.claim

    async def claim_then_move(**kw):
        ok = await real_claim(**kw)
        await put_material(isolated_material_store, "msg-3", stop_reason="human")
        return ok

    monkeypatch.setattr(claims, "claim", claim_then_move)
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, _form(p))
    assert r.status_code != 303
    assert adapter.post_message.await_count == 0
    assert await claims.list_rows() == []


@pytest.mark.asyncio
async def test_draft_adoption_prefills_form(isolated_material_store, stores):
    """「提案を下書きに使う」(GET ?adopt=) が描くフォームの送信値。

    R6 の空の宛先でも、自由記述のみ・本文・宛先なし・有効な hidden になる。
    描いたフォームの値をそのまま送ると as_suggested で 1 回送られる。
    """
    _db, claims = stores
    msgs = await _r6_card(isolated_material_store)
    p = await _proposal(msgs)
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        r = await _request(
            "GET", f"/dashboard/decisions/{PROJECT}/{THREAD}", params={"adopt": p.proposal_id}
        )
    assert r.status_code == 200, r.text
    form = _decision_form_values(r.text)
    assert form["_adopted_proposal"] == p.adopted_value
    assert form["content"] == SENTINEL
    assert form["_freeform"] == p.body
    assert form["next_participant"] == ""
    # 既定の描画 (?adopt 無し) では宛先の推定が入り hidden は送られない
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        plain = _decision_form_values(
            (await _request("GET", f"/dashboard/decisions/{PROJECT}/{THREAD}")).text
        )
    assert "_adopted_proposal" not in plain
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, form)
    assert r.status_code == 303, r.text
    row = await claims.get(project=PROJECT, thread_id=THREAD, head_msg_id="msg-2")
    assert row["state"] == "sent" and row["outcome"] == "as_suggested"


@pytest.mark.asyncio
async def test_draft_adoption_with_stale_id_keeps_hidden_disabled(
    isolated_material_store, stores
):
    msgs = await _r6_card(isolated_material_store)
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        r = await _request(
            "GET", f"/dashboard/decisions/{PROJECT}/{THREAD}", params={"adopt": "stale"}
        )
    assert r.status_code == 200, r.text
    # GET は入力中の値を運ばない ∴ 「残しています」とは言わない
    assert ph.ADOPT_STALE_NOTICE in r.text
    assert ph.INVALID_NOTICE not in r.text
    assert "_adopted_proposal" not in _decision_form_values(r.text)


@pytest.mark.asyncio
async def test_draft_adoption_for_precedent_proposal_selects_head_author(
    isolated_material_store, lexora, stores
):
    lexora["rows"] = [_prec("P-1", "no_ask")]
    lexora["hits"] = ["P-1"]
    msgs = await _human_gate_card(isolated_material_store)
    hints = await _hints(msgs)
    with patch.object(chatroom_tools, "_adapter", return_value=fake_adapter(msgs)):
        r = await _request(
            "GET", f"/dashboard/decisions/{PROJECT}/{THREAD}",
            params={"adopt": hints.proposal.proposal_id},
        )
    form = _decision_form_values(r.text)
    assert form["next_participant"] == "Einstein"
    assert form["_freeform"] == hints.proposal.body
    assert form["_adopted_proposal"] == hints.proposal.adopted_value


def _decision_form_values(html_text: str) -> dict[str, str]:
    """``class="decision-form"`` の form が送る値 (ブラウザの規則の範囲で)。

    disabled の要素は送らない。radio は checked だけ、select は selected の
    option (無ければ先頭)、textarea は中身。
    """
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.depth = 0
            self.vals: dict[str, str] = {}
            self.select: str | None = None
            self.select_first: str | None = None
            self.select_chosen: str | None = None
            self.textarea: str | None = None
            self.text = ""

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "form":
                if self.depth == 0 and "decision-form" in (a.get("class") or ""):
                    self.depth = 1
                elif self.depth:
                    self.depth += 1
                return
            if not self.depth or "disabled" in a:
                return
            if tag == "input":
                kind = a.get("type") or "text"
                name = a.get("name")
                if not name or kind in ("submit", "button"):
                    return
                if kind in ("radio", "checkbox") and "checked" not in a:
                    return
                self.vals[name] = a.get("value") or ""
            elif tag == "select":
                self.select = a.get("name")
                self.select_first = self.select_chosen = None
            elif tag == "option" and self.select:
                v = a.get("value") or ""
                if self.select_first is None:
                    self.select_first = v
                if "selected" in a:
                    self.select_chosen = v
            elif tag == "textarea":
                self.textarea = a.get("name")
                self.text = ""

        def handle_endtag(self, tag):
            if tag == "form" and self.depth:
                self.depth -= 1
            elif tag == "select" and self.select:
                chosen = self.select_chosen if self.select_chosen is not None else self.select_first
                self.vals[self.select] = chosen or ""
                self.select = None
            elif tag == "textarea" and self.textarea:
                t = self.text[1:] if self.text.startswith("\n") else self.text
                self.vals[self.textarea] = t
                self.textarea = None

        def handle_data(self, data):
            if self.textarea:
                self.text += data

    parser = P()
    parser.feed(html_text)
    return parser.vals


# ---------------------------------------------------------------------------
# 本物の ``infer`` (Lexora の呼び出しを差し替える)
# ---------------------------------------------------------------------------


class _FakeLexora:
    instances: list[_FakeLexora] = []

    def __init__(self, *, reply=None, exc=None, delay=0.0, **kw):
        self.kw = kw
        self.reply, self.exc, self.delay = reply, exc, delay
        self.calls: list[dict] = []
        self.closed = False
        _FakeLexora.instances.append(self)

    async def chat(self, **kw):
        self.calls.append(kw)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.reply

    async def close(self):
        self.closed = True


def _patch_lexora(monkeypatch, **behaviour) -> list[_FakeLexora]:
    _FakeLexora.instances = []
    monkeypatch.setattr(
        ph, "LexoraAdapter", lambda **kw: _FakeLexora(**behaviour, **kw)
    )
    return _FakeLexora.instances


def _infer_settings(**kw):
    return Settings(decision_precedent_hint_timeout_seconds=kw.get("timeout", 2.0))


@pytest.mark.asyncio
async def test_infer_valid_response_is_verified(monkeypatch):
    import json as _json

    precs = [_prec("P-1", "no_ask")]
    reply = "```json\n" + _json.dumps({"results": [{
        "precedent_id": "P-1", "version": 1, "applies": True, "excluded_by": None,
        "quote": "P-1 当たる条件",
    }]}, ensure_ascii=False) + "\n```"
    inst = _patch_lexora(monkeypatch, reply=reply)
    v = await ph.infer({"question": "q?", "options": []}, precs, settings=_infer_settings())
    assert v.error is None and [x.ref() for x in v.matches] == ["P-1@1"]
    (lx,) = inst
    assert lx.closed
    (call,) = lx.calls
    assert call["model"] == ph.REQUESTED_TIER == "light"
    assert call["temperature"] == 0
    assert call["response_format"] == ph.response_format()
    assert call["messages"][0]["content"] == ph.SYSTEM_PROMPT
    assert "P-1 当たる条件" in call["messages"][1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    "not json at all", '{"results": "x"}', "{broken", '[{"results": []}]',
    '{"results": [], "error": "inference incomplete"}',
    'prefix {"results": []}', '```json\n[{"results": []}]\n```',
    # 同じキーが重なる応答 (Obj-4-1): ask の applies が true と false、外側の results が 2 つ
    '{"results": [{"precedent_id": "P-1", "version": 1, "applies": true, "excluded_by": null, '
     '"quote": "P-1 当たる条件"}, {"precedent_id": "P-2", "version": 1, "applies": true, '
     '"applies": false, "excluded_by": null, "quote": "P-2 当たる条件"}]}',
    '{"results": [], "results": []}',
])
async def test_infer_malformed_response(monkeypatch, reply):
    precs = [_prec("P-1", "no_ask"), _prec("P-2", "ask")]
    inst = _patch_lexora(monkeypatch, reply=reply)
    v = await ph.infer({"question": "q?"}, precs, settings=_infer_settings())
    assert v.matches == ()
    # JSON が無い・壊れている・results が配列でない → 照合の失敗 (置かれない)。
    # 偶然の例外名ではなく、形の不正として弾かれたことを確かめる。
    assert v.error == core.MALFORMED_RESPONSE
    assert inst[0].closed


def test_parse_reply():
    """応答全体を 1 つの JSON 文書として読む。中身の抜き出しはしない (Obj-3-1)。"""
    assert ph.parse_reply('{"results": []}') == {"results": []}
    assert ph.parse_reply('  {"results": []}\n') == {"results": []}
    assert ph.parse_reply('```json\n{"results": []}\n```') == {"results": []}
    assert ph.parse_reply('```\n{"results": []}\n```') == {"results": []}
    # CRLF の fence も読む (Obj-4-2)
    assert ph.parse_reply('```json\r\n{"results": []}\r\n```') == {"results": []}
    assert ph.parse_reply('```\r\n{"results": []}\r\n```\r\n') == {"results": []}
    # どの深さでも同じキーが重なれば読まない (Obj-4-1)
    assert ph.parse_reply('{"results": [], "results": []}') is None
    assert ph.parse_reply('{"results": [{"applies": true, "applies": false}]}') is None
    assert ph.parse_reply('[{"results": []}]') == [{"results": []}]
    assert ph.parse_reply('note: {"results": []}') is None
    assert ph.parse_reply("") is None
    assert ph.parse_reply(None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    "not json at all", '[{"results": []}]',
    '{"results": [], "error": "inference incomplete"}',
    '{"results": [], "results": []}',
    '{"results": [{"precedent_id": "P-1", "version": 1, "applies": false, "applies": true, '
    '"excluded_by": null, "quote": "P-1 当たる条件"}]}',
])
async def test_malformed_reply_is_not_cached_and_recovers(
    isolated_material_store, monkeypatch, tmp_path, bad
):
    """形の崩れた応答の後、同じキーで正しい応答が来れば提案が出る (PR #179 gate round 2)。"""
    import json as _json

    hint_store = core.DecisionPrecedentHintStore(db_path=str(tmp_path / "h.sqlite"))
    monkeypatch.setattr(ph, "_hint_store", lambda settings: hint_store)
    monkeypatch.setattr(ph, "_precedent_store", lambda settings: _Precedents([_prec("P-1", "no_ask")]))
    monkeypatch.setattr(ph, "get_settings", lambda: Settings(decision_precedent_hint_enabled=True))
    valid = _json.dumps({"results": [{
        "precedent_id": "P-1", "version": 1, "applies": True, "excluded_by": None,
        "quote": "P-1 当たる条件",
    }]}, ensure_ascii=False)
    replies = iter([bad, valid])

    class _Seq(_FakeLexora):
        async def chat(self, **kw):
            self.calls.append(kw)
            return next(replies)

    monkeypatch.setattr(ph, "LexoraAdapter", lambda **kw: _Seq())
    msgs = await _human_gate_card(isolated_material_store)
    first = await _hints(msgs)
    assert first.proposal is None
    assert await hint_store.get(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-2",
        material_fp=first.material_fp, precedents_hash=first.precedents_hash,
    ) is None
    second = await _hints(msgs)
    assert second.material_fp == first.material_fp
    assert second.precedents_hash == first.precedents_hash
    assert second.proposal is not None


@pytest.mark.asyncio
async def test_infer_timeout_is_error_and_closes(monkeypatch):
    inst = _patch_lexora(monkeypatch, reply="{}", delay=5)
    v = await ph.infer(
        {"question": "q?"}, [_prec("P-1", "no_ask")], settings=_infer_settings(timeout=0.05)
    )
    assert v.error == "TimeoutError" and v.matches == ()
    assert inst[0].closed


@pytest.mark.asyncio
async def test_infer_error_is_not_cached(isolated_material_store, monkeypatch, tmp_path):
    """一時的な失敗は置かない ∴ 次に開いたときにもう一度聞く (回復できる)。"""
    hint_store = core.DecisionPrecedentHintStore(db_path=str(tmp_path / "h.sqlite"))
    monkeypatch.setattr(ph, "_hint_store", lambda settings: hint_store)
    monkeypatch.setattr(ph, "_precedent_store", lambda settings: _Precedents([_prec("P-1", "no_ask")]))
    monkeypatch.setattr(ph, "get_settings", lambda: Settings(decision_precedent_hint_enabled=True))
    calls = {"n": 0}

    async def flaky(material, precedents, *, settings):
        calls["n"] += 1
        if calls["n"] == 1:
            return core.Verified(error="TimeoutError")
        return core.Verified(matches=(core.Match(
            precedent_id="P-1", version=1, kind="no_ask", quote="P-1 当たる条件",
            source_msg=None),))

    monkeypatch.setattr(ph, "infer", flaky)
    msgs = await _human_gate_card(isolated_material_store)
    first = await _hints(msgs)
    assert first.proposal is None
    # 以前の版が置いた失敗の行も、計算してよいときは無いものとして扱う
    await hint_store.put(
        project=PROJECT, thread_id=THREAD, head_msg_id="msg-2",
        material_fp=first.material_fp, precedents_hash=first.precedents_hash,
        verified=core.Verified(error="TimeoutError"), tier="light",
    )
    second = await _hints(msgs)
    assert calls["n"] == 2
    assert second.proposal is not None
