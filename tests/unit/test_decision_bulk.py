"""まとめて承認 (判例による一次対応 単位 3、設計 §D)。

- 画面: やることの判断のうち「前例どおり送る」を出せるものだけを、送られる本文つきで並べる。
  チェックは既定で付いていない。
- 送信: チェックしたものだけを、1 件ずつ ``post_message`` (判断ページのフォームと同じルート
  関数) に通す。検査 (I-20 など) はそこで 1 件ごとに走り、拒否されたものは理由を出して残りは送る。
- 送る直前に、表示したときから動いていないか (head・材料の指紋) を 1 件ずつ確かめる。
  同じ POST を 2 度送っても 2 度目は送らない。
- おかしな form は何も送らずに 400。
"""

from __future__ import annotations

import html as html_lib
import re
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import board
from magickit.web import decision_bulk as bulk
from magickit.web import decision_precedents as dp
from magickit.web import decisions as decisions_module
from magickit.web import escalation_labels as el
from magickit.web import precedent_search as ps

PROJECT = "spirrow-magickit"
AUTHORS = frozenset({"bohr", "einstein", "heisenberg", "fermi"})
CHOICES = ["Bohr", "Einstein", "Heisenberg"]
OPTIONS = [
    {"id": "A", "label": "merge する", "gain": "早い", "loss": "なし"},
    {"id": "B", "label": "待つ", "gain": "安全", "loss": "遅い"},
]
PR_REF = "SpirrowGames/spirrow-magickit#166"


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


def esc(msg_id: str) -> dict[str, Any]:
    return m(msg_id, "Einstein", "判断をお願いします。\n\nNEXT: human")


def r6_note(msg_id: str) -> dict[str, Any]:
    return m(
        msg_id,
        "pr-gate-relay",
        f"PR-gate admission (pre-gate CI wait) — {PR_REF}\n\n"
        "ADMISSION: already_reviewed (rule=R6)\n\nThe gate was NOT fired.\n\nNEXT: human",
    )


class World:
    """スレッド・材料・ヒントの置き場。adapter とヒントの mock はここを読む。"""

    def __init__(self, materials, isolate) -> None:
        self.threads: dict[str, list[dict[str, Any]]] = {}
        self.hints: dict[str, dp.PrecedentHint] = {}
        self.materials = materials
        self.isolate = isolate
        self.posted: list[dict[str, Any]] = []

    def adapter(self):
        world = self

        async def get_thread(*, project, thread_id, mode="full"):
            messages = world.threads.get(thread_id)
            if messages is None:
                return {"error_type": "NotFound", "error": thread_id}
            meta = {
                "status": "active",
                "title": thread_id,
                "last_msg_id": messages[-1]["msg_id"],
                "msg_count": len(messages),
            }
            return {"thread": meta, "messages": list(messages)}

        async def post_message(**kw):
            world.posted.append(kw)
            msg_id = f"msg-ans{len(world.posted)}"
            world.threads[kw["thread_id"]].append(m(msg_id, "human", kw["content"]))
            return {"msg": {"msg_id": msg_id}}

        adapter = AsyncMock()
        adapter.get_thread = AsyncMock(side_effect=get_thread)
        adapter.post_message = AsyncMock(side_effect=post_message)
        adapter.close = AsyncMock()
        return adapter

    async def add(self, thread_id: str, messages, hint_kw: dict[str, Any] | None, **mat_kw):
        self.threads[thread_id] = list(messages)
        values = {
            "signature": None,
            "question": f"{thread_id} を merge してよいか",
            "options": OPTIONS,
            "recommendation": "A",
            "recommendation_reason": None,
            "unknowns": None,
        }
        values.update(mat_kw)
        head = messages[-1]["msg_id"]
        await self.materials().put_material(
            project=PROJECT, thread_id=thread_id, head_msg_id=head, **values
        )
        mat = await self.materials().get_material(project=PROJECT, thread_id=thread_id)
        if hint_kw is None:
            return mat
        hint = dp.PrecedentHint(
            head_msg_id=head, material_fp=dp.material_fingerprint(mat), **hint_kw
        )
        self.hints[thread_id] = hint
        await self.isolate.store.put(
            project=PROJECT,
            thread_id=thread_id,
            head_msg_id=head,
            material_fp=hint.material_fp,
            kind=hint.kind,
            hint=hint.payload(),
            outcome=hint.outcome,
            error=hint.error,
            tier=hint.tier,
        )
        return mat

    def cards(self) -> list[board.Card]:
        return [
            board.Card(
                key=f"decision:{PROJECT}:{t}",
                kind="decision",
                title=t,
                href=f"/dashboard/decisions/{PROJECT}/{t}",
                project=PROJECT,
                thread_id=t,
                head_msg_id=messages[-1]["msg_id"],
                has_material=True,
            )
            for t, messages in self.threads.items()
        ]


def precedent_kw(**kw: Any) -> dict[str, Any]:
    row = {
        "id": 7,
        "project": PROJECT,
        "thread_id": "T-old",
        "decide_msg_id": "msg-9",
        "status": "standing",
        "scope": "project",
        "principle": "CI 緑なら進める",
    }
    match = ps.PrecedentMatch(
        precedent=row,
        option_id="A",
        draft_freeform="前例どおり merge してよい。",
        quote="CI 緑なら進める",
    )
    base = {
        "kind": dp.KIND_PRECEDENT,
        "outcome": ps.OUTCOME_HITS,
        "match": match.summary(),
        "option_id": "A",
        "draft_freeform": "前例どおり merge してよい。",
    }
    base.update(kw)
    return base


def r6_kw() -> dict[str, Any]:
    return {
        "kind": dp.KIND_TEMPLATE,
        "outcome": dp.TEMPLATE_ALREADY_REVIEWED,
        "template": dp.TEMPLATE_ALREADY_REVIEWED,
        "draft_freeform": f"NEXT: pr-review {PR_REF}",
        "recipient": "",
        "pr_ref": PR_REF,
    }


@pytest.fixture
def world(isolate_decision_precedents, isolated_material_store, isolated_precedent_store):
    w = World(isolated_material_store, isolate_decision_precedents)

    async def get_hint(project, thread_id, material, messages, thread_meta):
        return w.hints.get(thread_id)

    isolate_decision_precedents.get_hint.side_effect = get_hint
    w.precedents = isolated_precedent_store
    adapter = w.adapter()
    gate = AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role=None))
    with (
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
        patch.object(chatroom_tools, "_check_role_allowed", gate),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(
            board,
            "collect_cached",
            AsyncMock(
                side_effect=lambda settings, fresh=False: {
                    "items": w.cards(),
                    "notices": list(getattr(w, "notices", [])),
                }
            ),
        ),
    ):
        w.conclair = adapter
        yield w


async def request(method: str, path: str, **kw: Any) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://testserver",
        follow_redirects=False,
    ) as client:
        return await client.request(method, path, **kw)


def hidden_rows(text: str) -> dict[str, str]:
    return {
        name: html_lib.unescape(value)
        for name, value in re.findall(
            r'<input type="hidden" name="([a-z]+\d+)" value="([^"]*)">', text
        )
    }


def bodies(text: str) -> list[str]:
    return [
        html_lib.unescape(b) for b in re.findall(r'<pre class="bulk-body">(.*?)</pre>', text, re.S)
    ]


# ===========================================================================
# 画面
# ===========================================================================


@pytest.mark.asyncio
async def test_the_page_lists_only_cards_the_precedent_applies_to(world):
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    await world.add("T-b", [esc("msg-5")], None)
    await world.add(
        "T-c",
        [esc("msg-7"), r6_note("msg-8")],
        r6_kw(),
        stop_reason="human",
        human_stop="already_reviewed",
        human_stop_pr_ref=PR_REF,
    )

    r = await request("GET", bulk.PAGE_PATH)

    assert r.status_code == 200, r.text
    text = r.text
    assert (
        "T-a" in text and "T-c" in text and "/dashboard/decisions/spirrow-magickit/T-b" not in text
    )
    assert "P-7" in text and "CI 緑なら進める" in text and "定型文" in text
    rows = hidden_rows(text)
    assert rows["t0"] == "T-a" and rows["h0"] == "msg-2" and rows["n0"] == "Heisenberg"
    assert rows["t1"] == "T-c" and rows["n1"] == ""
    # 画面の本文は post_message が合成するものと同じ関数で作る。
    assert bodies(text) == [
        bulk.compose_body(rows["c0"], rows["f0"], rows["n0"]),
        bulk.compose_body(rows["c1"], rows["f1"], rows["n1"]),
    ]
    assert "A: merge する" in bodies(text)[0] and "NEXT: Heisenberg" in bodies(text)[0]
    assert bodies(text)[1] == f"NEXT: pr-review {PR_REF}"
    # チェックは既定で付いていない。
    assert re.findall(r'<input type="checkbox" name="pick" value="\d+"( checked)?>', text) == [
        "",
        "",
    ]
    assert world.conclair.post_message.await_count == 0


@pytest.mark.asyncio
async def test_a_hint_that_cannot_be_applied_is_not_listed(world):
    # 候補に無い宛先は外れ、宛先も NEXT 行も無い ∴ 判断ページでもボタンが出ない。
    await world.add(
        "T-a",
        [esc("msg-2")],
        precedent_kw(option_id=None, recipient="Nobody", draft_freeform="進めてよい"),
    )
    r = await request("GET", bulk.PAGE_PATH)
    assert r.status_code == 200
    assert "いま前例どおりに送れる判断はありません" in r.text
    assert bodies(r.text) == []


@pytest.mark.asyncio
async def test_an_unreadable_part_of_the_inbox_is_said(world):
    world.notices = ["Conclair を読めません"]
    r = await request("GET", bulk.PAGE_PATH)
    assert "やることの一部を読めませんでした（Conclair を読めません）" in r.text


@pytest.mark.asyncio
async def test_the_inbox_links_to_the_page(world):
    r = await request("GET", "/dashboard/decisions")
    assert r.status_code == 200 and f'href="{bulk.PAGE_PATH}"' in r.text


# ===========================================================================
# 送信
# ===========================================================================


async def shown_form(picks: list[int]) -> dict[str, Any]:
    text = (await request("GET", bulk.PAGE_PATH)).text
    form: dict[str, Any] = dict(hidden_rows(text))
    form["pick"] = [str(i) for i in picks]
    return form


@pytest.mark.asyncio
async def test_only_the_picked_rows_are_sent_through_post_message(world):
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    await world.add(
        "T-c",
        [esc("msg-7"), r6_note("msg-8")],
        r6_kw(),
        stop_reason="human",
        human_stop="already_reviewed",
        human_stop_pr_ref=PR_REF,
    )
    form = await shown_form([0])
    shown_body = bulk.compose_body(form["c0"], form["f0"], form["n0"])

    r = await request("POST", bulk.PAGE_PATH, data=form)

    assert r.status_code == 200, r.text
    [sent] = world.posted
    assert sent["thread_id"] == "T-a" and sent["author"] == "human" and sent["type"] == "decide"
    assert sent["content"] == shown_body
    assert sent["next_participant"] == "Heisenberg"
    assert "送りました（msg-ans1）" in r.text and "T-c" not in r.text
    # 「前例どおり送る」と同じく判例として残り、提案どおりだったと記録される。
    [row] = await world.precedents().list_precedents()
    assert row["thread_id"] == "T-a" and row["status"] == "raw" and row["scope"] == "project"
    assert row["hint_kind"] == dp.KIND_PRECEDENT and row["hint_followed"] is True


@pytest.mark.asyncio
async def test_a_thread_that_moved_after_it_was_shown_is_not_sent(world):
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    await world.add("T-b", [m("msg-4", "Heisenberg", "実装"), esc("msg-5")], precedent_kw())
    form = await shown_form([0, 1])
    world.threads["T-a"].append(m("msg-3", "Einstein", "追記"))

    r = await request("POST", bulk.PAGE_PATH, data=form)

    assert [p["thread_id"] for p in world.posted] == ["T-b"]
    assert "送りませんでした。表示した後にスレッドが進みました（msg-2 → msg-3）。" in r.text


@pytest.mark.asyncio
async def test_a_material_replaced_under_the_same_head_is_not_sent(world):
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    form = await shown_form([0])
    await world.materials().put_material(
        project=PROJECT,
        thread_id="T-a",
        head_msg_id="msg-2",
        signature=None,
        question="別の問い",
        options=OPTIONS,
        recommendation="B",
        recommendation_reason=None,
        unknowns=None,
    )
    r = await request("POST", bulk.PAGE_PATH, data=form)
    assert world.posted == []
    assert "表示した後に判断材料が差し替えられました" in r.text


@pytest.mark.asyncio
async def test_sending_the_same_form_twice_sends_once(world):
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    form = await shown_form([0])
    await request("POST", bulk.PAGE_PATH, data=form)
    r = await request("POST", bulk.PAGE_PATH, data=form)
    assert len(world.posted) == 1
    assert "表示した後にスレッドが進みました（msg-2 → msg-ans1）" in r.text


@pytest.mark.asyncio
async def test_post_message_checks_each_row_and_the_rest_are_still_sent(world):
    """手で組んだ行 (宛先も NEXT 行も無い) は post_message の I-20 が拒否する。"""
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    await world.add("T-b", [m("msg-4", "Heisenberg", "実装"), esc("msg-5")], precedent_kw())
    form = await shown_form([0, 1])
    form["n0"] = ""
    form["f0"] = "宛先なし"

    r = await request("POST", bulk.PAGE_PATH, data=form)

    assert [p["thread_id"] for p in world.posted] == ["T-b"]
    text = html_lib.unescape(r.text)
    assert "spirrow-magickit / T-a:" in text and "送れませんでした。" in text
    assert "NEXT" in text.split("spirrow-magickit / T-a:")[1].split("spirrow-magickit / T-b:")[0]
    assert "送りました（msg-ans1）" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate",
    [
        lambda f: f.update(pick=["5"]),
        lambda f: f.update(pick=["x"]),
        lambda f: f.update(pick=["0", "0"]),
        lambda f: f.update(pick=[]),
        lambda f: f.update(t0="../etc"),
        lambda f: f.pop("fp0"),
        lambda f: f.update(pick=[str(i) for i in range(bulk.MAX_ITEMS + 1)]),
    ],
)
async def test_a_malformed_form_sends_nothing(world, mutate):
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    form = await shown_form([0])
    mutate(form)
    r = await request("POST", bulk.PAGE_PATH, data=form)
    assert r.status_code == 400
    assert world.posted == []


@pytest.mark.asyncio
async def test_the_same_thread_twice_is_refused(world):
    await world.add("T-a", [m("msg-1", "Heisenberg", "実装"), esc("msg-2")], precedent_kw())
    form = await shown_form([0])
    form.update({k.replace("0", "1"): v for k, v in form.items() if k[-1] == "0"})
    form["pick"] = ["0", "1"]
    r = await request("POST", bulk.PAGE_PATH, data=form)
    assert r.status_code == 400 and world.posted == []


def test_the_templates_do_not_unescape():
    from pathlib import Path

    for name in ("decision_bulk.html", "partials/precedent_hint_source.html"):
        text = (Path("src/magickit/templates") / name).read_text(encoding="utf-8")
        assert "|safe" not in text and "autoescape false" not in text


@pytest.mark.asyncio
async def test_the_r6_template_is_sent_with_no_recipient(world):
    await world.add(
        "T-c",
        [esc("msg-7"), r6_note("msg-8")],
        r6_kw(),
        stop_reason="human",
        human_stop="already_reviewed",
        human_stop_pr_ref=PR_REF,
    )
    form = await shown_form([0])
    r = await request("POST", bulk.PAGE_PATH, data=form)
    [sent] = world.posted
    assert sent["content"] == f"NEXT: pr-review {PR_REF}"
    assert not sent.get("next_participant")
    assert "送りました（msg-ans1）" in r.text
    [row] = await world.precedents().list_precedents()
    assert row["hint_kind"] == dp.KIND_TEMPLATE and row["hint_followed"] is True
