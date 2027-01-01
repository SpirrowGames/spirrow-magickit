"""表示したカードと送信時のカードを照らす (T-conductor-transition-table-post-fields
設計 v2 Obj-1-1 / Einstein の go の A1)。

- J-fresh で描いた判断フォームは、表示した材料の ``head_msg_id`` と、材料の
  全項目から取った digest を hidden で運ぶ。
- 送信時、今の材料の digest・``head_msg_id``・スレッドの ``last_msg_id`` の
  どれか 1 つでも表示時と違えば、投稿せずに 400 で描き直す。
- スレッドの head が読めなければ、送らない (fail-to-stale)。
- 表示した版を運ばない送信 (J-stale / J-absent のフォーム等) は今までどおり。
"""

from __future__ import annotations

import re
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


@pytest.fixture(autouse=True)
def _configured():
    chatroom_tools.configure(Settings())
    yield
    chatroom_tools._settings = None


def _gate():
    return AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))


def _adapter(head: Any = "msg-1", raise_on_get: bool = False) -> AsyncMock:
    adapter = AsyncMock()
    if raise_on_get:
        adapter.get_thread = AsyncMock(side_effect=RuntimeError("down"))
    else:
        adapter.get_thread = AsyncMock(return_value={
            "thread": {"title": "T", "status": "active", "last_msg_id": head},
            "messages": [{"msg_id": "msg-1", "author": "Bohr",
                          "content": "please decide",
                          "next_participant": "human"}],
            "mode": "full",
        })
    adapter.post_message = AsyncMock(
        return_value={"msg": {"msg_id": "posted", "type": "decide"}}
    )
    adapter.close = AsyncMock()
    return adapter


async def _call(method: str, path: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        return await client.request(method, path, **kw)


async def _put_material(label: str = "A") -> None:
    body = {"head_msg_id": "msg-1", "question": "Q?",
            "options": [{"id": "a", "label": label}]}
    r = await _call("PUT", f"/v1/decisions/{PROJECT}/{THREAD}/material", json=body)
    assert r.status_code == 200, r.text


async def _shown_fields() -> dict[str, str]:
    with patch.object(chatroom_tools, "_adapter", return_value=_adapter()):
        r = await _call("GET", f"/dashboard/decisions/{PROJECT}/{THREAD}")
    assert r.status_code == 200
    fields = dict(re.findall(
        r'name="(_shown_head_msg_id|_shown_material_digest)" value="([^"]*)"',
        r.text,
    ))
    return fields


async def _post(adapter: AsyncMock, shown: dict[str, str]) -> httpx.Response:
    data = {
        "type": "decide", "author": "human", "_decision_form": "1",
        "content": "a: A", "_freeform": "", "next_participant": "Bohr",
        **shown,
    }
    with (
        patch.object(chatroom_tools, "_check_role_allowed", _gate()),
        patch.object(chatroom_tools, "_check_next_participant",
                     AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        return await _call(
            "POST", f"/ui/projects/{PROJECT}/threads/{THREAD}/messages", data=data
        )


def test_digest_changes_when_any_field_changes():
    base = {"head_msg_id": "msg-1", "signature": "s", "options": [{"id": "a"}],
            "question": "Q?", "stored_at": "t"}
    d0 = decisions.material_version_digest(base)
    assert d0 == decisions.material_version_digest(dict(base))
    for key, value in [("options", [{"id": "b"}]), ("signature", "s2"),
                       ("question", "Q2?"), ("stored_at", "t2"),
                       ("new_field", "x")]:
        assert decisions.material_version_digest({**base, key: value}) != d0, key
    assert decisions.material_version_digest(None) == ""


@pytest.mark.asyncio
async def test_fresh_page_carries_shown_version():
    await _put_material()
    shown = await _shown_fields()
    assert shown["_shown_head_msg_id"] == "msg-1"
    assert len(shown["_shown_material_digest"]) == 64


@pytest.mark.asyncio
async def test_unchanged_card_posts():
    await _put_material()
    shown = await _shown_fields()
    adapter = _adapter()
    r = await _post(adapter, shown)
    assert r.status_code in (302, 303), r.text
    adapter.post_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_material_overwritten_on_same_head_is_refused():
    await _put_material("A")
    shown = await _shown_fields()
    await _put_material("A changed")
    adapter = _adapter()
    r = await _post(adapter, shown)
    assert r.status_code == 400
    assert decisions.SHOWN_CARD_CHANGED_NOTICE in r.text
    adapter.post_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("head", ["msg-2", None, ""])
async def test_thread_head_moved_or_unknown_is_refused(head):
    await _put_material()
    shown = await _shown_fields()
    adapter = _adapter(head=head)
    r = await _post(adapter, shown)
    assert r.status_code == 400
    adapter.post_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_thread_head_unreadable_is_refused():
    await _put_material()
    shown = await _shown_fields()
    # Every get_thread raises, so the re-render page itself degrades too; what
    # this pins is only that an unreadable head never lets the post through.
    adapter = _adapter(raise_on_get=True)
    r = await _post(adapter, shown)
    assert r.status_code != 303
    adapter.post_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_shown_head_mismatch_is_refused():
    await _put_material()
    shown = await _shown_fields()
    shown["_shown_head_msg_id"] = "msg-0"
    adapter = _adapter()
    r = await _post(adapter, shown)
    assert r.status_code == 400
    adapter.post_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_without_shown_version_keeps_todays_behaviour():
    await _put_material("A")
    await _put_material("A changed")
    adapter = _adapter(head="msg-2")
    r = await _post(adapter, {})
    assert r.status_code in (302, 303), r.text
    adapter.post_message.assert_awaited_once()


# ---------------------------------------------------------------------------
# PR #232 gate round 1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overwrite_while_reading_head_is_refused():
    """#1: a same-head overwrite that lands while the head is being read.

    The head is read before the material, so the material compared is the
    overwritten one and the post is refused.
    """
    await _put_material("A")
    shown = await _shown_fields()
    adapter = _adapter()
    thread = await adapter.get_thread()

    async def overwrite_then_answer(**_kw):
        await decisions._get_material_store().put_material(
            project=PROJECT, thread_id=THREAD, head_msg_id="msg-1",
            signature=None, question="Q?",
            options=[{"id": "a", "label": "A changed"}],
            recommendation=None, recommendation_reason=None, unknowns=None,
        )
        return thread

    adapter.get_thread = AsyncMock(side_effect=overwrite_then_answer)
    r = await _post(adapter, shown)
    assert r.status_code == 400
    assert decisions.SHOWN_CARD_CHANGED_NOTICE in r.text
    adapter.post_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_value", ["unavailable", ["msg-1"], 1])
async def test_malformed_thread_value_is_refused(thread_value):
    """#2: a non-dict ``thread`` reads as an unknown head and refuses."""
    await _put_material()
    shown = await _shown_fields()
    adapter = _adapter()
    good = await adapter.get_thread()
    calls: list[int] = []

    async def malformed_first(**_kw):
        # Only the submit-time head read gets the malformed value; the
        # re-render after the refusal reads a normal thread.
        calls.append(1)
        return {"thread": thread_value, "messages": []} if len(calls) == 1 else good

    adapter.get_thread = AsyncMock(side_effect=malformed_first)
    r = await _post(adapter, shown)
    assert r.status_code == 400, r.text
    assert decisions.SHOWN_CARD_CHANGED_NOTICE in r.text
    adapter.post_message.assert_not_awaited()


# ---- #3: the "前例どおり送る" (proposal adoption) form ---------------------

from tests.unit.test_escalation_labels import (  # noqa: E402
    decision_post,
    fake_adapter,
    page_get,
    put_material,
)
from tests.unit.test_precedent_hints_web import (  # noqa: E402,F401
    _form,
    _proposal,
    _r6_card,
    stores,
)

_FORM_RE = re.compile(r"<form\b(?P<attrs>[^>]*)>(?P<body>.*?)</form>", re.S)
_SHOWN_RE = re.compile(
    r'name="(_shown_head_msg_id|_shown_material_digest)" value="([^"]*)"'
)


def _shown_per_form(html: str) -> dict[str, list[tuple[str, str]]]:
    forms: dict[str, list[tuple[str, str]]] = {}
    for m_ in _FORM_RE.finditer(html):
        attrs = m_.group("attrs")
        if 'id="precedent-send-form"' in attrs:
            key = "adoption"
        elif 'class="decision-form"' in attrs:
            key = "decision"
        else:
            continue
        forms[key] = _SHOWN_RE.findall(m_.group("body"))
    return forms


@pytest.mark.asyncio
async def test_each_form_carries_both_shown_fields(isolated_material_store, stores):
    msgs = await _r6_card(isolated_material_store)
    r = await page_get(fake_adapter(msgs))
    assert r.status_code == 200, r.text
    forms = _shown_per_form(r.text)
    assert set(forms) == {"adoption", "decision"}
    for key, fields in forms.items():
        names = sorted(name for name, _ in fields)
        assert names == ["_shown_head_msg_id", "_shown_material_digest"], key
        values = dict(fields)
        assert values["_shown_head_msg_id"] == "msg-2", key
        assert len(values["_shown_material_digest"]) == 64, key


@pytest.mark.asyncio
async def test_adoption_after_same_head_overwrite_is_refused(
    isolated_material_store, stores
):
    msgs = await _r6_card(isolated_material_store)
    r = await page_get(fake_adapter(msgs))
    shown = dict(_shown_per_form(r.text)["adoption"])
    p = await _proposal(msgs)
    # 同じ head (msg-2) に, 別の材料を上書きする
    await put_material(
        isolated_material_store, "msg-2", stop_reason="human",
        human_stop="already_reviewed",
        human_stop_pr_ref="SpirrowGames/spirrow-magickit#13",
    )
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, {**_form(p), **shown})
    assert r.status_code == 400, r.text
    assert decisions.SHOWN_CARD_CHANGED_NOTICE in r.text
    adapter.post_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_adoption_with_unchanged_card_posts(isolated_material_store, stores):
    msgs = await _r6_card(isolated_material_store)
    r = await page_get(fake_adapter(msgs))
    shown = dict(_shown_per_form(r.text)["adoption"])
    p = await _proposal(msgs)
    adapter = fake_adapter(msgs)
    r = await decision_post(adapter, {**_form(p), **shown})
    assert r.status_code == 303, r.text
    adapter.post_message.assert_awaited_once()
