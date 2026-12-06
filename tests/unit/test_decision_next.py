"""「次の担当」の既定値 (``web/decision_next.py`` / ``core/decision_next_hints.py``)。

Takahito 2026-12-06:「NEXT を必ず手動で選択しなければいけないのが不便。
デフォルト値を入れておいてほしい。変更したいときは手動で変更する」。

本物の Lexora は叩かない。``tests/unit/conftest.py`` の
``isolate_decision_next_hints`` が推定 (``infer_hints``) を AsyncMock にし、
保存先をテストごとの一時ファイルにしている。推定そのものを試すテストは
import 時に掴んだ本物 (``_REAL_INFER_HINTS``) を、偽の Lexora で呼ぶ。
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from magickit.config import Settings
from magickit.core.decision_next_hints import DecisionNextHintStore
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import decision_next
from tests.unit.conftest import REAL_SCHEDULE_FOR_MATERIAL

#: 本物の推定 (conftest が差し替える前に掴む)。
_REAL_INFER_HINTS = decision_next.infer_hints

MATERIAL: dict[str, Any] = {
    "head_msg_id": "msg-9",
    "question": "どちらにしますか",
    "options": [
        {"id": "A", "label": "仕様を直す", "gain": "g", "loss": "l"},
        {"id": "B", "label": "実装する", "gain": "g", "loss": "l"},
    ],
    "recommendation": "B",
}

MESSAGES = [
    {"msg_id": "msg-7", "author": "Heisenberg", "type": "report", "content": "実装した"},
    {"msg_id": "msg-8", "author": "Einstein", "type": "report", "content": "objection"},
    {"msg_id": "msg-9", "author": "Bohr", "type": "report", "content": "聞きたい\n\nNEXT: human"},
]

THREAD = {"title": "T-1 の題", "status": "active", "last_msg_id": "msg-9"}


def _settings(**kw: Any) -> Settings:
    return Settings(**kw)


# --- 純粋な部品 ------------------------------------------------------------------


def test_candidates_are_role_names_in_the_select_but_never_human():
    settings = _settings(
        decision_next_participant_choices=["Bohr", "Heisenberg", "human"],
        decision_next_roles={
            "Bohr": "designer",
            "Heisenberg": "implementer",
            "Einstein": "reviewer",  # select に無い
            "human": "the person",  # 止める宛先は既定にしない
        },
    )
    assert decision_next.hint_candidates(settings) == ["Bohr", "Heisenberg"]


def test_option_ids_follow_what_the_page_draws():
    material = {
        "options": [
            {"id": "A", "label": "x"},
            {"id": "", "label": "no id"},
            {"id": "B", "label": ""},
            "not a dict",
            {"id": "A", "label": "dup"},
            {"id": "C", "label": "y"},
        ]
    }
    assert decision_next.option_ids(material) == ["A", "C"]


def test_parse_hints_keeps_only_known_ids_and_candidates():
    text = 'blah {"next": {"A": "Bohr", "B": "Fermi", "Z": "Heisenberg"}} trailing'
    assert decision_next.parse_hints(text, ["A", "B"], ["Bohr", "Heisenberg"]) == {
        "A": "Bohr"
    }


@pytest.mark.parametrize("text", ["", None, "no json here", '{"other": 1}'])
def test_parse_hints_raises_when_there_is_nothing_to_read(text):
    with pytest.raises(ValueError):
        decision_next.parse_hints(text, ["A"], ["Bohr"])


def test_response_format_pins_every_id_to_the_candidates():
    fmt = decision_next.response_format(["A", "B"], ["Bohr", "Heisenberg"])
    nxt = fmt["json_schema"]["schema"]["properties"]["next"]
    assert nxt["required"] == ["A", "B"]
    assert nxt["properties"]["A"]["enum"] == ["Bohr", "Heisenberg"]
    assert nxt["additionalProperties"] is False


def test_the_prompt_stops_at_the_materials_head():
    later = [*MESSAGES, {"msg_id": "msg-10", "author": "Bohr", "content": "AFTER HEAD"}]
    prompt = decision_next.build_user_prompt(MATERIAL, later, THREAD)
    assert "AFTER HEAD" not in prompt
    assert "[msg-9 by Bohr (report)]" in prompt
    assert "T-1 の題" in prompt and "A: 仕様を直す" in prompt and "B: 実装する" in prompt


def test_initial_target_order():
    hints = {"A": "Bohr", "B": "Heisenberg"}
    # 選んだ選択肢の推定
    assert decision_next.initial_target(
        hints, checked_option_id="A", recommendation="B", fallback="X"
    ) == "Bohr"
    # まだ選んでいない → 推奨の選択肢の推定
    assert decision_next.initial_target(
        hints, checked_option_id=None, recommendation="B", fallback="X"
    ) == "Heisenberg"
    # 「自由記述だけ」を選んだ (id なし) → 推奨は使わず fallback
    assert decision_next.initial_target(
        hints, checked_option_id="", recommendation="B", fallback="X"
    ) == "X"
    # 推定が無い
    assert decision_next.initial_target(
        {}, checked_option_id=None, recommendation="B", fallback="X"
    ) == "X"


def test_fallback_is_the_last_worker_in_the_thread():
    settings = _settings(decision_next_fallback_authors=["Bohr", "Heisenberg"])
    choices = ["Bohr", "Heisenberg", "Einstein", "human"]
    # 末尾の Bohr
    assert decision_next.fallback_target(MESSAGES, choices, settings=settings) == "Bohr"
    # Einstein (reviewer) や pr-gate-relay は飛ばす
    msgs = [MESSAGES[0], {"author": "Einstein"}, {"author": "pr-gate-relay"}]
    assert decision_next.fallback_target(msgs, choices, settings=settings) == "Heisenberg"
    # select に無い名前は既定にしない
    assert decision_next.fallback_target(MESSAGES, ["Heisenberg"], settings=settings) == (
        "Heisenberg"
    )
    # 誰も居なければ空 (= 宛先を送らない)
    assert decision_next.fallback_target([{"author": "x"}], choices, settings=settings) == ""


def test_usable_hints_drops_names_the_select_does_not_offer():
    assert decision_next.usable_hints({"A": "Bohr", "B": "Ghost"}, ["Bohr"]) == {"A": "Bohr"}


# --- 保存 ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_store_answers_only_for_the_same_head(tmp_path):
    store = DecisionNextHintStore(str(tmp_path / "h.db"))
    await store.put(
        project="p", thread_id="T-1", head_msg_id="msg-9",
        hints={"A": "Bohr"}, error=None, tier="light",
    )
    got = await store.get(project="p", thread_id="T-1", head_msg_id="msg-9")
    assert got is not None and got.hints == {"A": "Bohr"} and got.error is None
    assert await store.get(project="p", thread_id="T-1", head_msg_id="msg-12") is None
    # 材料が更新されたら置き換わる (1 スレッド 1 行)
    await store.put(
        project="p", thread_id="T-1", head_msg_id="msg-12",
        hints={}, error="TimeoutError: x", tier="light",
    )
    assert await store.get(project="p", thread_id="T-1", head_msg_id="msg-9") is None
    again = await store.get(project="p", thread_id="T-1", head_msg_id="msg-12")
    assert again is not None and again.hints == {} and again.error == "TimeoutError: x"


# --- get_hints: 作る・待つ・覚える ---------------------------------------------------


def _hint_settings(**kw: Any) -> Settings:
    base = {
        "decision_next_participant_choices": ["Bohr", "Heisenberg", "Einstein", "human"],
        "decision_next_hint_wait_seconds": 2.0,
    }
    base.update(kw)
    return _settings(**base)


async def _hints(settings: Settings) -> dict[str, str]:
    return await decision_next.get_hints(
        "p", "T-1", MATERIAL, MESSAGES, THREAD, settings=settings
    )


@pytest.mark.asyncio
async def test_hints_are_inferred_once_and_then_read_back(isolate_decision_next_hints):
    infer = isolate_decision_next_hints
    infer.return_value = {"A": "Bohr", "B": "Heisenberg"}
    settings = _hint_settings()

    first = await _hints(settings)
    second = await _hints(settings)

    assert first == second == {"A": "Bohr", "B": "Heisenberg"}
    assert infer.await_count == 1


@pytest.mark.asyncio
async def test_a_failure_is_remembered_and_not_retried(isolate_decision_next_hints):
    infer = isolate_decision_next_hints
    infer.side_effect = RuntimeError("lexora down")
    settings = _hint_settings()

    assert await _hints(settings) == {}
    assert await _hints(settings) == {}
    assert infer.await_count == 1
    stored = await decision_next._store(settings).get(
        project="p", thread_id="T-1", head_msg_id="msg-9"
    )
    assert stored is not None and "lexora down" in (stored.error or "")


@pytest.mark.asyncio
async def test_a_new_head_is_inferred_again(isolate_decision_next_hints):
    infer = isolate_decision_next_hints
    infer.return_value = {"A": "Bohr"}
    settings = _hint_settings()
    await decision_next.get_hints("p", "T-1", MATERIAL, MESSAGES, THREAD, settings=settings)

    infer.return_value = {"A": "Heisenberg"}
    moved = {**MATERIAL, "head_msg_id": "msg-12"}
    got = await decision_next.get_hints("p", "T-1", moved, MESSAGES, THREAD, settings=settings)

    assert got == {"A": "Heisenberg"} and infer.await_count == 2


@pytest.mark.asyncio
async def test_a_slow_estimate_does_not_hold_the_page_but_is_kept(isolate_decision_next_hints):
    release = asyncio.Event()

    async def slow(*_a, **_k):
        await release.wait()
        return {"A": "Bohr"}

    isolate_decision_next_hints.side_effect = slow
    settings = _hint_settings()

    got = await decision_next.get_hints(
        "p", "T-1", MATERIAL, MESSAGES, THREAD, settings=settings, wait_seconds=0.05
    )
    assert got == {}  # 今回は fallback で描く

    release.set()
    await asyncio.gather(*decision_next.drain_for_tests())
    got = await decision_next.get_hints("p", "T-1", MATERIAL, MESSAGES, THREAD, settings=settings)
    assert got == {"A": "Bohr"}
    assert isolate_decision_next_hints.await_count == 1


@pytest.mark.asyncio
async def test_concurrent_readers_share_one_estimate(isolate_decision_next_hints):
    release = asyncio.Event()

    async def slow(*_a, **_k):
        await release.wait()
        return {"A": "Bohr"}

    isolate_decision_next_hints.side_effect = slow
    settings = _hint_settings()

    readers = [
        asyncio.create_task(
            decision_next.get_hints("p", "T-1", MATERIAL, MESSAGES, THREAD, settings=settings)
        )
        for _ in range(3)
    ]
    await asyncio.sleep(0.01)
    release.set()
    assert await asyncio.gather(*readers) == [{"A": "Bohr"}] * 3
    assert isolate_decision_next_hints.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "material,settings_kw",
    [
        (MATERIAL, {"decision_next_hint_enabled": False}),
        (None, {}),
        ({**MATERIAL, "options": []}, {}),
        (MATERIAL, {"decision_next_roles": {}}),
    ],
)
async def test_nothing_to_infer_means_no_call(isolate_decision_next_hints, material, settings_kw):
    settings = _hint_settings(**settings_kw)
    got = await decision_next.get_hints("p", "T-1", material, MESSAGES, THREAD, settings=settings)
    assert got == {}
    isolate_decision_next_hints.assert_not_awaited()


# --- 推定本体 (偽の Lexora) -------------------------------------------------------


class _FakeLexora:
    calls: list[dict[str, Any]] = []
    answer: Any = '{"next": {"A": "Bohr", "B": "Heisenberg"}}'

    def __init__(self, **kw: Any) -> None:
        self.kw = kw

    async def chat(self, **kw: Any) -> Any:
        type(self).calls.append({"init": self.kw, **kw})
        return type(self).answer

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_infer_asks_light_with_the_schema_and_a_short_timeout():
    _FakeLexora.calls = []
    _FakeLexora.answer = '{"next": {"A": "Bohr", "B": "Heisenberg"}}'
    settings = _hint_settings(decision_next_hint_timeout_seconds=7.0)
    with patch.object(decision_next, "LexoraAdapter", _FakeLexora):
        got = await _REAL_INFER_HINTS(MATERIAL, MESSAGES, THREAD, settings=settings)

    assert got == {"A": "Bohr", "B": "Heisenberg"}
    (call,) = _FakeLexora.calls
    assert call["model"] == "light" and call["temperature"] == 0
    assert call["init"]["timeout"] == 7.0
    assert call["response_format"]["type"] == "json_schema"
    system = call["messages"][0]["content"]
    assert "Bohr" in system and "Heisenberg" in system and "human" not in system


@pytest.mark.asyncio
async def test_infer_raises_when_the_answer_was_cut_off():
    """vLLM は打ち切りで content=null を返す (2026-09-18 実測) → 失敗として記録される。"""
    _FakeLexora.calls = []
    _FakeLexora.answer = None
    with patch.object(decision_next, "LexoraAdapter", _FakeLexora):
        with pytest.raises(ValueError):
            await _REAL_INFER_HINTS(MATERIAL, MESSAGES, THREAD, settings=_hint_settings())


# --- 材料の PUT の直後に裏で始める ------------------------------------------------------


class _ThreadAdapter:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    async def get_thread(self, **_: Any) -> dict[str, Any]:
        return self.payload

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_scheduling_infers_when_the_material_is_the_threads_head(
    isolate_decision_next_hints,
):
    isolate_decision_next_hints.return_value = {"A": "Bohr"}
    adapter = _ThreadAdapter({"thread": THREAD, "messages": MESSAGES})
    with patch.object(chatroom_tools, "_adapter", return_value=adapter), patch.object(
        decision_next, "get_settings", return_value=_hint_settings()
    ):
        REAL_SCHEDULE_FOR_MATERIAL("p", "T-1", MATERIAL)
        await asyncio.gather(*decision_next.drain_for_tests())
        await asyncio.gather(*decision_next.drain_for_tests())

    stored = await decision_next._store(_hint_settings()).get(
        project="p", thread_id="T-1", head_msg_id="msg-9"
    )
    assert stored is not None and stored.hints == {"A": "Bohr"}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure"])
async def test_scheduling_the_same_material_again_does_not_infer_again(
    isolate_decision_next_hints, outcome
):
    """同じ材料の PUT が繰り返されても、保存済みの結果 (成功も失敗も) があれば
    Lexora を呼び直さず、保存済みの結果も書き換えない (PR #149 gate round 1 Obj-2)。"""
    infer = isolate_decision_next_hints
    if outcome == "success":
        infer.return_value = {"A": "Bohr"}
    else:
        infer.side_effect = RuntimeError("lexora down")
    adapter = _ThreadAdapter({"thread": THREAD, "messages": MESSAGES})
    with patch.object(chatroom_tools, "_adapter", return_value=adapter), patch.object(
        decision_next, "get_settings", return_value=_hint_settings()
    ):
        REAL_SCHEDULE_FOR_MATERIAL("p", "T-1", MATERIAL)
        await asyncio.gather(*decision_next.drain_for_tests())
        await asyncio.gather(*decision_next.drain_for_tests())
        infer.side_effect = None
        infer.return_value = {"A": "Heisenberg"}
        REAL_SCHEDULE_FOR_MATERIAL("p", "T-1", MATERIAL)
        await asyncio.gather(*decision_next.drain_for_tests())
        await asyncio.gather(*decision_next.drain_for_tests())

    assert infer.await_count == 1
    stored = await decision_next._store(_hint_settings()).get(
        project="p", thread_id="T-1", head_msg_id="msg-9"
    )
    assert stored is not None
    if outcome == "success":
        assert stored.hints == {"A": "Bohr"}
    else:
        assert stored.hints == {} and "lexora down" in (stored.error or "")


@pytest.mark.asyncio
async def test_scheduling_skips_a_material_the_thread_has_moved_past(
    isolate_decision_next_hints,
):
    adapter = _ThreadAdapter({"thread": {**THREAD, "last_msg_id": "msg-12"}, "messages": MESSAGES})
    with patch.object(chatroom_tools, "_adapter", return_value=adapter), patch.object(
        decision_next, "get_settings", return_value=_hint_settings()
    ):
        REAL_SCHEDULE_FOR_MATERIAL("p", "T-1", MATERIAL)
        await asyncio.gather(*decision_next.drain_for_tests())

    isolate_decision_next_hints.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_material_put_schedules_an_estimate(monkeypatch):
    chatroom_tools.configure(Settings())
    seen: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        decision_next, "schedule_for_material", lambda p, t, m: seen.append((p, t, m))
    )
    body = {
        "head_msg_id": "msg-9",
        "question": "どちらにしますか",
        "options": MATERIAL["options"],
        "recommendation": "B",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver"
    ) as client:
        r = await client.put("/v1/decisions/p/T-1/material", json=body)
    chatroom_tools._settings = None

    assert r.status_code == 200, r.text
    assert seen == [
        ("p", "T-1", {"head_msg_id": "msg-9", "question": "どちらにしますか",
                      "options": MATERIAL["options"]})
    ]


@pytest.mark.asyncio
async def test_a_rejected_material_put_schedules_nothing(monkeypatch):
    chatroom_tools.configure(Settings())
    seen: list[Any] = []
    monkeypatch.setattr(
        decision_next, "schedule_for_material", lambda *a: seen.append(a)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver"
    ) as client:
        r = await client.put(
            "/v1/decisions/p/T-1/material",
            json={"head_msg_id": "msg-9", "composer_status": "failed"},
        )
    chatroom_tools._settings = None

    assert r.status_code == 400
    assert seen == []


# --- 判断ページの既定 ---------------------------------------------------------------


def test_the_default_role_descriptions_cover_the_fallback_authors():
    settings = Settings()
    assert set(settings.decision_next_fallback_authors) <= set(settings.decision_next_roles)
    assert "human" not in settings.decision_next_roles


# --- 選択肢を選び直したときの宛先 (static/js/decision.js) ---------------------------


def test_switching_to_an_unhinted_choice_can_fall_back_to_no_target():
    """推定も既定も無い選択肢 / 「自由記述だけ」へ選び直したら、空の sentinel
    (宛先を送らない) に戻す。前の選択肢の宛先を残さない (PR #149 gate round 1 Obj-1)。

    この環境に JS の実行系が無いので、挙動は次の 3 点の組で固定する:
    (1) 推定の無い選択肢と「自由記述だけ」の radio は data-next="" を描く、
    (2) select は空値の option (宛先を送らない) を持つ、
    (3) decision.js は空値を弾かずに select.value へ入れる (旧: ``if (next && ...)``)。
    """
    from pathlib import Path

    from magickit.web.decisions import NO_TARGET_VALUE

    assert NO_TARGET_VALUE == ""
    root = Path(decision_next.__file__).resolve().parent.parent
    tpl = (root / "templates" / "partials" / "decision_judgement.html").read_text(
        encoding="utf-8"
    )
    assert "data-next=\"{{ next_hints.get(opt.id, '') }}\"" in tpl
    freeform = tpl.split('class="decision-choice decision-choice-freeform"')[1].split(">")[1]
    assert 'data-next=""' in freeform
    assert '<option value="{{ no_target_value }}"' in tpl
    js = (root / "static" / "js" / "decision.js").read_text(encoding="utf-8")
    assert "if (hasOption(select, next)) select.value = next;" in js
    assert "if (next && hasOption" not in js
