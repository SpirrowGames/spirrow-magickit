"""起動できない次の担当の警告と確認 (T-decision-page-warns-unspawnable-
next-participant, Bohr msg-2072 / msg-2074 / msg-2076 v0.3).

- 材料の ``spawn_blocked`` (Conductor の判定) を PUT で受け、形が違えば 400。
- 判断ページの select は起動できない名前に印を付け、警告と確認 checkbox を出す。
- 送信時、実効宛先 (select → 本文の最後の単独行 NEXT:) が起動できない名前なら、
  その宛先の正規化キーと一致する確認が無ければ 400 で描き直す。
- 判定が無ければ notice だけで確認は求めない。human は対象外。
- 判定はそのカードにだけ効き、既定の宛先は変えない。
"""

from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import decisions

PROJECT = "spirrow-magickit"
THREAD = "T-x"
OTHER = "T-other"
FIXTURE = Path("tests/fixtures/decision_material_spawn_blocked_v1.json")
WARNING = decisions.UNSPAWNABLE_WARNING


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


def _gate():
    return AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))


def _adapter(last: dict[str, Any] | None = None, head: str = "msg-1") -> AsyncMock:
    adapter = AsyncMock()
    adapter.get_thread = AsyncMock(return_value={
        "thread": {"title": "T", "status": "active", "last_msg_id": head},
        "messages": [last or {"msg_id": "msg-1", "author": "Bohr",
                              "content": "please decide",
                              "next_participant": "human"}],
        "mode": "full",
    })
    adapter.post_message = AsyncMock(
        return_value={"msg": {"msg_id": "posted", "type": "decide"}}
    )
    adapter.close = AsyncMock()
    return adapter


async def _client_call(method: str, path: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        return await client.request(method, path, **kw)


async def _put_material(thread: str = THREAD, **extra) -> httpx.Response:
    body = {"head_msg_id": "msg-1", "question": "Q?",
            "options": [{"id": "a", "label": "A"}], **extra}
    return await _client_call(
        "PUT", f"/v1/decisions/{PROJECT}/{thread}/material", json=body
    )


async def _page(adapter: AsyncMock) -> httpx.Response:
    with patch.object(chatroom_tools, "_adapter", return_value=adapter):
        return await _client_call("GET", f"/dashboard/decisions/{PROJECT}/{THREAD}")


async def _post(next_participant: str, freeform: str = "決めました。",
                ack: str | None = None) -> tuple[httpx.Response, AsyncMock]:
    adapter = _adapter()
    data = {
        "type": "decide", "author": "human", "_decision_form": "1",
        "content": "(自由記述のみ)", "_freeform": freeform,
        "next_participant": next_participant,
    }
    if ack is not None:
        data["_ack_unspawnable"] = ack
    with (
        patch.object(chatroom_tools, "_check_role_allowed", _gate()),
        patch.object(chatroom_tools, "_check_next_participant",
                     AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        r = await _client_call(
            "POST", f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=data
        )
    return r, adapter


BLOCKED = {"fermi": "web_ai_chat", "einstein": "web_ai_chat"}


# --- PUT: 受け取り、形を確かめ、読み戻せる -------------------------------


@pytest.mark.asyncio
async def test_contract_fixture_is_accepted_and_reads_back():
    material = json.loads(FIXTURE.read_text(encoding="utf-8"))["material"]
    r = await _client_call(
        "PUT", f"/v1/decisions/{PROJECT}/{THREAD}/material", json=material
    )
    assert r.status_code == 200
    got = await _client_call("GET", f"/v1/decisions/{PROJECT}/{THREAD}/material")
    assert got.json()["spawn_blocked"] == {"fermi": "web_ai_chat"}


@pytest.mark.asyncio
async def test_duet_app_verdict_reads_back_unchanged():
    """R-2a (d), T-magickit-embodiment-duet-app: Noether's ``duet_app``
    verdict survives the material PUT -> GET round trip as given."""
    r = await _put_material(spawn_blocked={"noether": "duet_app"})
    assert r.status_code == 200, r.text
    got = await _client_call("GET", f"/v1/decisions/{PROJECT}/{THREAD}/material")
    assert got.json()["spawn_blocked"] == {"noether": "duet_app"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [["fermi"], "fermi", {"fermi": 1}, {"fermi": None}, 3]
)
async def test_malformed_spawn_blocked_is_refused_and_nothing_stored(bad):
    r = await _put_material(spawn_blocked=bad)
    assert r.status_code == 400
    got = await _client_call("GET", f"/v1/decisions/{PROJECT}/{THREAD}/material")
    assert got.status_code == 404


@pytest.mark.asyncio
async def test_a_later_put_without_spawn_blocked_clears_it():
    await _put_material(spawn_blocked=BLOCKED)
    await _put_material()
    got = await _client_call("GET", f"/v1/decisions/{PROJECT}/{THREAD}/material")
    assert got.json()["spawn_blocked"] is None


# --- 判断ページの表示 ------------------------------------------------------


@pytest.mark.asyncio
async def test_page_marks_unspawnable_option_and_dates_the_verdict():
    await _put_material(spawn_blocked=BLOCKED)
    r = await _page(_adapter())
    assert r.status_code == 200
    assert f"Fermi{decisions.UNSPAWNABLE_LABEL_SUFFIX}" in r.text
    assert 'data-unspawnable="fermi"' in r.text
    # 起動できる名前と human には印が付かない。
    assert f"Bohr{decisions.UNSPAWNABLE_LABEL_SUFFIX}" not in r.text
    assert f"human{decisions.UNSPAWNABLE_LABEL_SUFFIX}" not in r.text
    # 警告文 (サーバが描く) と、判定の時点 (msg-2075 advisory)。
    assert WARNING in r.text
    assert "この判断材料の作成時点" in r.text
    assert decisions.SPAWNABILITY_UNKNOWN_NOTICE not in r.text


@pytest.mark.asyncio
async def test_no_verdict_shows_notice_only():
    await _put_material()
    r = await _page(_adapter())
    assert decisions.SPAWNABILITY_UNKNOWN_NOTICE in r.text
    assert decisions.UNSPAWNABLE_LABEL_SUFFIX not in r.text


@pytest.mark.asyncio
async def test_another_threads_verdict_does_not_reach_this_page():
    await _put_material(thread=OTHER, spawn_blocked=BLOCKED)
    await _put_material()
    r = await _page(_adapter())
    assert decisions.UNSPAWNABLE_LABEL_SUFFIX not in r.text
    assert decisions.SPAWNABILITY_UNKNOWN_NOTICE in r.text


@pytest.mark.asyncio
async def test_default_target_is_not_changed_by_the_verdict():
    """既定の宛先は設定だけで決まる (msg-2076 D2 の変更)。"""
    await _put_material()
    without = await _page(_adapter())
    await _put_material(spawn_blocked={"bohr": "web_ai_chat"})
    with_ = await _page(_adapter())

    def selected(html: str) -> list[str]:
        import re
        sel = html.split('id="np-select"', 1)[1].split("</select>", 1)[0]
        return re.findall(r'<option value="([^"]*)"[^>]*\bselected\b', sel)

    before = selected(without.text)
    assert before == selected(with_.text)
    # 判定が既定の名前 (直前に作業した Bohr) を指していても、既定は動かない。
    assert before == ["Bohr"]


# --- 送信時の確認 ----------------------------------------------------------


@pytest.mark.asyncio
async def test_select_unspawnable_without_ack_is_refused_with_checkbox():
    await _put_material(spawn_blocked=BLOCKED)
    r, adapter = await _post("Fermi")
    assert r.status_code == 400
    adapter.post_message.assert_not_called()
    assert WARNING in r.text
    assert 'name="_ack_unspawnable" value="fermi"' in r.text
    assert "決めました。" in r.text  # D-31: 入力は残る


@pytest.mark.asyncio
async def test_select_unspawnable_with_matching_ack_is_posted():
    await _put_material(spawn_blocked=BLOCKED)
    r, adapter = await _post("Fermi", ack="fermi")
    assert r.status_code == 303
    assert adapter.post_message.call_args.kwargs["next_participant"] == "Fermi"


@pytest.mark.asyncio
async def test_ack_for_another_target_does_not_carry_over():
    """Fermi を確認した後に別の起動できない名前へ変えると確認し直し
    (Einstein msg-2073 obj 1)。"""
    await _put_material(spawn_blocked=BLOCKED)
    r, adapter = await _post("Einstein", ack="fermi")
    assert r.status_code == 400
    adapter.post_message.assert_not_called()
    assert 'name="_ack_unspawnable" value="einstein"' in r.text
    r, adapter = await _post("Einstein", ack="einstein")
    assert r.status_code == 303


@pytest.mark.asyncio
async def test_body_last_next_line_needs_ack_and_rebinds_on_edit():
    await _put_material(spawn_blocked=BLOCKED)
    r, adapter = await _post("", freeform="Fermi に任せる。\n\nNEXT: Fermi")
    assert r.status_code == 400
    adapter.post_message.assert_not_called()
    assert 'name="_ack_unspawnable" value="fermi"' in r.text
    # 本文の宛先を書き換えると、前の確認では通らない。
    r, adapter = await _post("", freeform="やはり。\n\nNEXT: Einstein", ack="fermi")
    assert r.status_code == 400
    adapter.post_message.assert_not_called()
    r, adapter = await _post("", freeform="Fermi に任せる。\n\nNEXT: Fermi", ack="fermi")
    assert r.status_code == 303


@pytest.mark.asyncio
async def test_mid_body_line_alone_needs_no_ack():
    await _put_material(spawn_blocked=BLOCKED)
    r, adapter = await _post(
        "", freeform="前は NEXT: Fermi と書いた。\nNEXT: Fermi\n\nNEXT: Heisenberg"
    )
    assert r.status_code == 303
    r, adapter = await _post("Heisenberg", freeform="NEXT: Fermi は使わない")
    assert r.status_code == 303


@pytest.mark.asyncio
async def test_spawnable_target_and_human_need_no_ack():
    await _put_material(spawn_blocked={**BLOCKED, "human": "none"})
    r, _ = await _post("Heisenberg")
    assert r.status_code == 303
    r, _ = await _post("human")
    assert r.status_code == 303


@pytest.mark.asyncio
async def test_no_verdict_needs_no_ack():
    await _put_material()
    r, _ = await _post("Fermi")
    assert r.status_code == 303


# --- 純関数 ----------------------------------------------------------------


def test_spawn_blocked_of_normalises_keys_and_separates_none_from_empty():
    assert decisions.spawn_blocked_of({"spawn_blocked": {"Fermi": "x"}}) == {"fermi": "x"}
    assert decisions.spawn_blocked_of({"spawn_blocked": {}}) == {}
    assert decisions.spawn_blocked_of({}) is None
    assert decisions.spawn_blocked_of(None) is None


def test_spawn_blocked_of_keeps_duet_app_value_while_normalising_key():
    """R-2a (d): only the key is normalised; the ``duet_app`` value survives."""
    assert decisions.spawn_blocked_of({"spawn_blocked": {"Noether": "duet_app"}}) == {
        "noether": "duet_app"
    }


def test_ack_matches_by_normalised_key():
    refusal, key = decisions.unspawnable_ack_refusal(
        spawn_blocked={"fermi": "web_ai_chat"},
        next_participant="FERMI", body="", ack=" Fermi ",
    )
    assert refusal is None and key == "fermi"


@pytest.mark.asyncio
async def test_not_waiting_form_marks_unspawnable_option_too():
    """「書き足す」フォームも同じ部品を描く (送信の確認は同じハンドラ)。"""
    await _put_material(spawn_blocked=BLOCKED)
    # 材料の後にスレッドが進んだ (head が材料と違う) = 人の番ではない。
    r = await _page(_adapter({"msg_id": "msg-2", "author": "Bohr",
                              "content": "working", "next_participant": "Heisenberg"},
                             head="msg-2"))
    assert r.status_code == 200
    assert 'id="nw-np-select"' in r.text
    assert f"Fermi{decisions.UNSPAWNABLE_LABEL_SUFFIX}" in r.text


# --- 本文の途中の NEXT: 行の警告は初回描画で出る (PR #154 gate round 1 obj 1) ---


class _MentionParser(HTMLParser):
    """class に decision-spawn-mention を持つ要素の (hidden か, 本文) を集める。

    整形 (改行・字下げ・属性順) に依存せずに表示状態を読む (PR #154 gate round 2)。
    """

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[bool, str]] = []
        self._buf: list[str] | None = None
        self._hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if "decision-spawn-mention" in (a.get("class") or "").split():
            self._buf = []
            self._hidden = "hidden" in a

    def handle_data(self, data: str) -> None:
        if self._buf is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._buf is not None:
            self.found.append((self._hidden, "".join(self._buf).strip()))
            self._buf = None


def _mention_elements(page: str) -> list[tuple[bool, str]]:
    parser = _MentionParser()
    parser.feed(page)
    return parser.found


@pytest.mark.asyncio
async def test_mid_body_line_warning_is_rendered_by_the_server():
    """入力を触らずに読む・送る人にも、本文の途中の行への警告が見える。

    入力の変化を待たない: サーバが描いた HTML に、hidden でない
    警告文が入っている。宛先 Einstein (起動できない) を確認なしで送って 400
    で描き直された画面で、本文の途中の NEXT: Fermi に警告が付く。
    """
    await _put_material(spawn_blocked=BLOCKED)
    r, adapter = await _post(
        "Einstein", freeform="前の案。\nNEXT: Fermi\n\nEinstein に任せる。"
    )
    assert r.status_code == 400
    adapter.post_message.assert_not_called()
    text = decisions.unspawnable_mention_text(["fermi"])
    assert text in r.text
    mentions = _mention_elements(r.text)
    assert mentions, "warning element missing"
    assert any(not hidden and body == text for hidden, body in mentions)


@pytest.mark.asyncio
async def test_mid_body_line_warning_is_hidden_when_nothing_to_warn():
    await _put_material(spawn_blocked=BLOCKED)
    r = await _page(_adapter())
    assert r.status_code == 200
    mentions = _mention_elements(r.text)
    assert mentions, "warning element missing"
    assert all(hidden and body == "" for hidden, body in mentions)


def test_unspawnable_mentions_skip_effective_human_and_duplicates():
    blocked = {"fermi": "web_ai_chat", "einstein": "web_ai_chat", "human": "none"}
    body = "NEXT: Fermi\nNEXT: fermi\nNEXT: human\n文中の NEXT: Einstein\nNEXT: Einstein"
    # 実効宛先は select の Heisenberg: 単独行の Fermi と Einstein を警告する。
    assert decisions.unspawnable_mentions(
        spawn_blocked=blocked, next_participant="Heisenberg", body=body
    ) == ["fermi", "einstein"]
    # select が空: 最後の単独行 Einstein が実効宛先 ∴ 警告するのは Fermi だけ。
    assert decisions.unspawnable_mentions(
        spawn_blocked=blocked, next_participant="", body=body
    ) == ["fermi"]
    assert decisions.unspawnable_mentions(
        spawn_blocked=None, next_participant="", body=body
    ) == []


# --- 本文由来の実効宛先も、サーバの描画で確認を出す (PR #154 gate round 3) ---


class _AckParser(HTMLParser):
    """decision-spawn-ack の (hidden か, checkbox の value, disabled か) を集める。"""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[bool, str, bool]] = []
        self._hidden: bool | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if "decision-spawn-ack" in (a.get("class") or "").split():
            self._hidden = "hidden" in a
        elif (
            self._hidden is not None
            and tag == "input"
            and a.get("type") == "checkbox"
        ):
            self.found.append((self._hidden, a.get("value") or "", "disabled" in a))
            self._hidden = None


def _ack_elements(page: str) -> list[tuple[bool, str, bool]]:
    parser = _AckParser()
    parser.feed(page)
    return parser.found


def test_body_derived_target_gets_the_ack_on_server_render():
    """select が空 (宛先を送らない) で本文の最後の単独行が NEXT: Fermi なら、
    Fermi が実効宛先 ∴ サーバの描画で確認の対象にする。"""
    ctx = decisions.spawnability_context(
        {"spawn_blocked": {"fermi": "web_ai_chat"}}, ["Bohr", "Fermi"],
        decisions.NO_TARGET_VALUE, body="決めました。\nNEXT: Fermi",
    )
    assert ctx["ack_target"] == "fermi"
    # 実効宛先は確認で扱う ∴ 途中の行の警告には重ねない。
    assert ctx["spawn_mention_text"] == ""
    # select に起動できる宛先があれば、本文の行は実効宛先ではない。
    ctx = decisions.spawnability_context(
        {"spawn_blocked": {"fermi": "web_ai_chat"}}, ["Bohr", "Fermi"],
        "Bohr", body="NEXT: Fermi",
    )
    assert ctx["ack_target"] == ""


@pytest.mark.asyncio
async def test_body_derived_target_ack_is_rendered_visible_and_enabled():
    """選択なし + 本文 NEXT: Fermi を確認付きで送り、投稿が失敗して描き直された
    画面 (拒否の確認対象を持たない経路) でも、確認がサーバの HTML に出ている。"""
    await _put_material(spawn_blocked=BLOCKED)
    adapter = _adapter()
    adapter.post_message = AsyncMock(
        return_value={"error_type": "Upstream", "error": "boom"}
    )
    data = {
        "type": "decide", "author": "human", "_decision_form": "1",
        "content": "(自由記述のみ)", "_freeform": "決めました。\nNEXT: Fermi",
        "next_participant": "", "_ack_unspawnable": "fermi",
    }
    with (
        patch.object(chatroom_tools, "_check_role_allowed", _gate()),
        patch.object(chatroom_tools, "_check_next_participant",
                     AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        r = await _client_call(
            "POST", f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=data
        )
    assert r.status_code == 400
    acks = _ack_elements(r.text)
    assert acks, "ack element missing"
    assert (False, "fermi", False) in acks
