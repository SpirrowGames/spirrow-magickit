"""Chatroom ページ (再設計 ④, ``web/chatroom_view.py``)。

外との境目だけを差し替える: Conclair は ``chatroom_view._adapter``、Prismind の
identity は ``decisions._resolve_identity``。本文の分解・Markdown・テンプレート・
投稿の gate (``chatroom_writes``) は本物を通す。
"""

from __future__ import annotations

import asyncio
import re
from html.parser import HTMLParser
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.main import create_app
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import chatroom_view, decisions
from magickit.web.chatroom_view import render_markdown, split_body

PROJECT = "spirrow-magickit"
PAYLOAD = '<script>alert("x")</script>'


# --- 制御行の取り出し ------------------------------------------------------------


def test_trailing_control_lines_become_chips_and_leave_the_body():
    body = (
        "結論です。\n\n"
        "HUMAN-TASK: 投稿 1 を出す\n"
        "TIER-C-CHECK: none\n"
        "NEXT: human\n\n"
        "<!-- source: tools=3 · tier=x -->\n"
        "<!-- attest: tier=naysayer -->"
    )
    parsed = split_body(body)
    assert parsed.controls == [
        ("HUMAN-TASK", "投稿 1 を出す"),
        ("TIER-C-CHECK", "none"),
        ("NEXT", "human"),
    ]
    assert parsed.markdown == "結論です。"
    assert "<!--" not in parsed.markdown


def test_same_string_in_the_body_stays_in_the_body():
    body = (
        "前回は NEXT: Bohr と書きました。\n"
        "NEXT: Einstein\n"  # 途中の単独行: 末尾のまとまりではない
        "ここから本文の続き。\n\n"
        "NEXT: Bohr"
    )
    parsed = split_body(body)
    assert parsed.controls == [("NEXT", "Bohr")]
    assert "前回は NEXT: Bohr と書きました。" in parsed.markdown
    assert "NEXT: Einstein" in parsed.markdown
    assert parsed.markdown.endswith("ここから本文の続き。")


def test_control_lines_inside_a_trailing_code_block_are_not_extracted():
    body = "例です。\n\n```\nTIER-C: yes\nNEXT: human\n```"
    parsed = split_body(body)
    assert parsed.controls == []
    assert "NEXT: human" in parsed.markdown
    html = render_markdown(parsed.markdown)
    assert "<pre><code>" in html and "NEXT: human" in html


def test_unclosed_code_block_at_the_end_is_not_mined_for_controls():
    body = "途中で切れた例\n\n```yaml\nkey: 1\nSTOP: done"
    parsed = split_body(body)
    assert parsed.controls == []
    assert parsed.markdown.endswith("STOP: done")


def test_only_known_keys_are_controls():
    """``R4:`` や ``NOTE:`` で終わる本文を欠けさせない。"""
    parsed = split_body("要求の一覧\n\nR4: 完了情報\nNOTE: 未確認")
    assert parsed.controls == []
    assert parsed.markdown.endswith("NOTE: 未確認")


def test_quoted_control_line_is_body():
    parsed = split_body("引用します\n\n> NEXT: human")
    assert parsed.controls == []


def test_next_prefers_the_structured_field_then_the_trailing_line():
    assert (
        chatroom_view.next_of({"next_participant": "Heisenberg", "content": "NEXT: Bohr"})
        == "Heisenberg"
    )
    assert chatroom_view.next_of({"next_participant": None, "content": "x\n\nNEXT: Bohr"}) == "Bohr"
    # 本文の途中の NEXT は次の担当ではない
    assert chatroom_view.next_of({"content": "NEXT: Bohr\n\n続き"}) is None


# --- objections の折りたたみ ------------------------------------------------------

OBJECTIONS = """principles_version: 2

指摘があります。

<details><summary>objections</summary>

<!-- mindwire:objections v1 -->
```json
[
  {"class":"correctness","where":"D4","evidence":"上書きする","fix_min":"ETag","fix_cut":"止める","fix_weight":"large"},
  {"class":"docs","where":"C4","evidence":"明記が要る"}
]
```

</details>

NEXT: Bohr

<!-- source: tools=0 -->"""


def test_objections_block_is_folded_and_counted():
    parsed = split_body(OBJECTIONS)
    assert len(parsed.objections) == 1
    assert parsed.objections[0].count == 2
    assert parsed.objections[0].items[0]["where"] == "D4"
    assert "objections" not in parsed.markdown
    assert "```" not in parsed.markdown
    assert parsed.controls == [("NEXT", "Bohr")]


def test_empty_objections_block_counts_zero():
    body = OBJECTIONS.replace(
        OBJECTIONS[OBJECTIONS.index("[\n") : OBJECTIONS.index("]\n```") + 1], "[]"
    )
    parsed = split_body(body)
    assert parsed.objections[0].count == 0


def test_unreadable_objections_keep_the_raw_text():
    parsed = split_body(OBJECTIONS.replace('"docs"', "docs"))
    assert parsed.objections[0].items is None
    assert parsed.objections[0].count is None
    assert "mindwire:objections" in parsed.objections[0].raw


def test_objections_text_inside_a_code_block_is_not_folded():
    body = (
        "書き方の例:\n\n````\n<details><summary>objections</summary>\n"
        "```json\n[]\n```\n</details>\n````"
    )
    parsed = split_body(body)
    assert parsed.objections == []
    assert "<details>" in parsed.markdown


# --- Markdown の安全な表示 ------------------------------------------------------------


def test_markdown_escapes_raw_html_and_scripts():
    html = str(render_markdown(f"本文 {PAYLOAD}\n\n<img src=x onerror=alert(1)>\n\n<b>太字</b>"))
    assert "<script" not in html
    assert "&lt;script&gt;" in html
    assert "<img" not in html
    assert "<b>" not in html


def test_markdown_drops_dangerous_links_and_does_not_load_images():
    html = str(
        render_markdown(
            "[a](javascript:alert(1)) [b](vbscript:x) [c](data:text/html;base64,PHNjcmlwdD4=)"
            " ![i](https://example.com/t.png) [ok](https://example.com/)"
        )
    )
    assert "javascript:" not in html.split("[a]")[0]
    assert 'href="javascript' not in html
    assert 'href="vbscript' not in html
    assert 'href="data:' not in html
    assert "<img" not in html
    assert '<a href="https://example.com/" rel="noopener noreferrer" target="_blank">ok</a>' in html


def test_markdown_renders_the_safe_parts():
    html = str(
        render_markdown("## 見出し\n\n- **太字** と `code`\n\n| a | b |\n|---|---|\n| 1 | 2 |")
    )
    assert "<h2>見出し</h2>" in html
    assert "<strong>太字</strong>" in html
    assert "<code>code</code>" in html
    assert "<table>" in html


# --- ページ (Conclair を差し替える) ----------------------------------------------------


def _msg(
    n: int, author: str = "Bohr", role: str | None = "proposer", content: str = "", **kw: Any
) -> dict:
    msg = {
        "project": PROJECT,
        "msg_id": f"msg-{n}",
        "thread_id": kw.pop("thread_id", "T-a"),
        "author": author,
        "timestamp": f"2026-12-05T05:{n % 60:02d}:00Z",
        "type": kw.pop("type", "report"),
        "content": content or f"本文 {n}",
        "reply_to": None,
        "role": role,
        "next_participant": None,
        "embodiment": None,
    }
    msg.update(kw)
    return msg


def _thread(thread_id: str, title: str, last: int, count: int, status: str = "active") -> dict:
    return {
        "project": PROJECT,
        "thread_id": thread_id,
        "title": title,
        "owner": "Fermi",
        "status": status,
        "last_msg_id": f"msg-{last}",
        "msg_count": count,
        "last_activity_at": "2026-12-05T05:39:02Z",
    }


class FakeConclair:
    def __init__(self) -> None:
        self.threads = {
            "T-a": (
                _thread("T-a", f"人の番 {PAYLOAD}", 45, 45),
                [_msg(i) for i in range(1, 45)]
                + [
                    _msg(
                        45,
                        author="Einstein",
                        role="naysayer",
                        content=OBJECTIONS.replace("NEXT: Bohr", "NEXT: human"),
                    )
                ],
            ),
            "T-b": (
                _thread("T-b", "Bohr の番", 3, 1),
                [_msg(3, thread_id="T-b", content="x\n\nNEXT: Bohr")],
            ),
        }
        self.closed = [_thread("T-z", "閉じた", 9, 9, status="resolved")]
        self.get_calls = 0
        self.get_ids: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.delay = 0.0
        self.fail = False

    async def list_project_summaries(self) -> dict:
        if self.fail:
            raise httpx.ConnectError("refused")
        return {
            "items": [
                {"project": "old", "last_activity_at": "2026-01-01T00:00:00Z"},
                {"project": PROJECT, "last_activity_at": "2026-12-05T05:39:02Z"},
            ]
        }

    async def list_threads(
        self, *, project: str, status_filter=None, limit: int = 100, **_: Any
    ) -> dict:
        if self.fail:
            return {"error_type": "Unreachable", "error": "down"}
        if status_filter and "resolved" in status_filter:
            return {"items": self.closed, "total": 1}
        items = [meta for meta, _ in self.threads.values()]
        return {"items": items, "total": len(items)}

    async def get_thread(self, *, project: str, thread_id: str, mode: str = "full") -> dict:
        self.get_calls += 1
        self.get_ids.append(thread_id)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
        finally:
            self.in_flight -= 1
        if thread_id not in self.threads:
            return {"error_type": "ThreadNotFound", "error": thread_id}
        meta, messages = self.threads[thread_id]
        return {"thread": meta, "messages": messages, "mode": mode}

    async def close(self) -> None:
        return None


def _lookup(roles: tuple[str, ...], klass: str | None = None) -> chatroom_tools._IdentityLookup:
    return chatroom_tools._IdentityLookup(
        unavailable_reason=None, found=True, allowed_roles=roles, independence_class=klass
    )


#: name -> (allowed_roles, independence_class)。Fermi と Curie は independence_class=human
#: (Curie はどの設定にも無い名前: 「人」の判定が名前の直書きでないことを確かめる)。
IDENTITIES = {
    "human": (("human",), "human"),
    "Bohr": (("proposer",), "main-chain"),
    "Heisenberg": (("implementer", "integrator"), "main-chain"),
    "Einstein": (("naysayer",), "independent"),
    "Fermi": (("proposer", "reviewer", "human"), "human"),
    "Curie": (("proposer",), "human"),
}
UNAVAILABLE: set[str] = set()


async def _resolve(name: str):
    if name in UNAVAILABLE:
        return chatroom_tools._IdentityLookup(
            unavailable_reason="prismind down", found=False, allowed_roles=()
        )
    if name in IDENTITIES:
        return _lookup(*IDENTITIES[name])
    return chatroom_tools._IdentityLookup(
        unavailable_reason=None, found=False, allowed_roles=(), independence_class=None
    )


@pytest.fixture
def conclair():
    chatroom_tools.configure(Settings())
    chatroom_view.clear_caches()
    fake = FakeConclair()
    with (
        patch.object(chatroom_view, "_adapter", return_value=fake),
        patch.object(decisions, "_resolve_identity", side_effect=_resolve),
        patch.object(chatroom_view, "_lookup_next_identity", side_effect=_resolve),
    ):
        yield fake
    UNAVAILABLE.clear()
    chatroom_tools._settings = None
    chatroom_view.clear_caches()


async def _get(path: str, **kw: Any) -> httpx.Response:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        return await client.get(path, **kw)


async def _post(path: str, data: dict[str, str]) -> httpx.Response:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        return await client.post(path, data=data)


@pytest.mark.asyncio
async def test_nav_points_to_the_new_page_and_marks_it_active(conclair):
    r = await _get("/dashboard/chatroom")
    assert r.status_code == 200
    assert 'href="/dashboard/chatroom" class="sidebar-link is-active"' in r.text
    assert 'href="/ui/"' not in r.text
    # 既定は最近動いたプロジェクト。覚えておく
    assert f'<option value="{PROJECT}" selected>' in r.text
    assert "magickit_chatroom_project" in r.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_page_says_why_when_conclair_is_down(conclair):
    conclair.fail = True
    r = await _get("/dashboard/chatroom")
    assert r.status_code == 200
    assert "Conclair に接続できません" in r.text


@pytest.mark.asyncio
async def test_thread_list_rows_and_filters(conclair):
    r = await _get(f"/dashboard/chatroom/_threads?project={PROJECT}&filter=open&thread=T-a")
    text = r.text
    assert "NEXT human" in text and "NEXT Bohr" in text
    assert 'class="chat-row is-selected"' in text
    assert "&lt;script&gt;" in text and "<script>alert" not in text
    assert "45 件" in text
    # チップの件数
    assert re.search(
        r'data-filter="mine"[^>]*>\s*自分宛て<span class="chat-filter-count">1</span>', text
    )

    mine = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}&filter=mine")).text
    assert "T-a" in mine and "T-b" not in mine

    closed = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}&filter=closed")).text
    assert "T-z" in closed and "resolved" in closed and "T-a" not in closed


@pytest.mark.asyncio
async def test_thread_list_is_not_reread_while_last_msg_is_unchanged(conclair):
    await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")
    first = conclair.get_calls
    await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")
    assert conclair.get_calls == first


@pytest.mark.asyncio
async def test_thread_list_error_is_not_an_empty_list(conclair):
    conclair.fail = True
    text = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")).text
    assert "スレッド一覧を読めませんでした" in text
    assert "ありません" not in text


@pytest.mark.asyncio
async def test_thread_pane_renders_messages_chips_and_folded_objections(conclair):
    text = (await _get(f"/dashboard/chatroom/_thread?project={PROJECT}&thread=T-a")).text
    # 見出し
    assert "owner <strong>Fermi</strong>" in text
    assert "45 件" in text
    assert 'class="next-chip is-me">NEXT human' in text
    assert "<script>alert" not in text
    # 最後の 20 件だけ。前は「前の 20 件を表示」
    assert 'id="msg-45"' in text and 'id="msg-26"' in text and 'id="msg-25"' not in text
    assert "前の 20 件を表示" in text and "ほかに 25 件" in text
    # 発言の形
    assert 'class="msg-avatar tone-naysayer"' in text
    assert 'class="role-badge tone-naysayer">naysayer' in text
    assert "<summary>指摘 2 件</summary>" in text
    assert '<span class="ctl-chip ctl-next"><span class="ctl-key">NEXT:</span> human</span>' in text
    assert "mindwire:objections" not in text
    assert "source: tools" not in text


@pytest.mark.asyncio
async def test_a_linked_older_message_is_in_the_first_window(conclair):
    """PR #150 gate round 1 Obj-1: リンクの ``#msg-N`` が最後の 20 件より前でも、
    最初の読み込みに含める (そこから最後まで)。さらに前はこれまでどおりボタンで。"""
    base = f"/dashboard/chatroom/_thread?project={PROJECT}&thread=T-a"
    text = (await _get(f"{base}&anchor=msg-10")).text
    assert 'id="msg-10"' in text and 'id="msg-45"' in text and 'id="msg-9"' not in text
    assert "前の 9 件を表示" in text and "ほかに 9 件" in text
    # 最後の 20 件に入っている・スレッドに無い・付いていない → いつもの 20 件
    for anchor in ("msg-30", "msg-999", ""):
        usual = (await _get(f"{base}&anchor={anchor}")).text
        assert 'id="msg-26"' in usual and 'id="msg-25"' not in usual, anchor


@pytest.mark.asyncio
async def test_older_messages_load_in_pages(conclair):
    text = (
        await _get(f"/dashboard/chatroom/_older?project={PROJECT}&thread=T-a&before=msg-26")
    ).text
    assert 'id="msg-25"' in text and 'id="msg-6"' in text and 'id="msg-5"' not in text
    assert "前の 5 件を表示" in text
    last = (
        await _get(f"/dashboard/chatroom/_older?project={PROJECT}&thread=T-a&before=msg-6")
    ).text
    assert 'id="msg-1"' in last and "前の" not in last


@pytest.mark.asyncio
async def test_post_form_goes_through_the_gated_route_with_registered_identities(conclair):
    text = (await _get(f"/dashboard/chatroom/_thread?project={PROJECT}&thread=T-a")).text
    form = text[text.index('<form id="chat-post"') :]
    assert f'hx-post="/ui/projects/{PROJECT}/threads/T-a/messages"' in form
    assert 'hx-target="#chat-flash"' in form
    assert 'name="reply_to" value="msg-45"' in form
    # 投稿者: 登録のある名前だけ、human が先頭 (既定)
    authors = re.findall(r'<option value="([^"]+)" data-roles="([^"]*)"', form)
    assert authors[0] == ("human", "human")
    assert ("Heisenberg", "implementer,integrator") in authors
    # role human は identity human だけ (gate が必ず拒む役割は選択肢に出さない)
    assert ("Fermi", "proposer,reviewer") in authors
    # 種類に propose は無い (スレッドを開くときだけのもの)
    assert '<option value="propose"' not in form
    assert 'value="T-a" id="chat-closes"' in form


class _SelectOptionsParser(HTMLParser):
    """Collects the ``value`` of each ``<option>`` inside ``<select name=...>``."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name
        self._inside = False
        self.values: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "select" and a.get("name") == self._name:
            self._inside = True
        elif tag == "option" and self._inside:
            self.values.append(a.get("value") or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._inside = False


@pytest.mark.asyncio
async def test_post_form_offers_duet_app_embodiment(conclair):
    """R-2a (c), T-magickit-embodiment-duet-app: the embodiment select lists
    ``duet_app`` (from ``EMBODIMENTS``)."""
    text = (await _get(f"/dashboard/chatroom/_thread?project={PROJECT}&thread=T-a")).text
    form = text[text.index('<form id="chat-post"') :]
    # Parse the option elements rather than matching their serialisation, so an
    # added attribute (e.g. ``class``) does not read as a missing option.
    parser = _SelectOptionsParser("embodiment")
    parser.feed(form)
    assert parser.values == [
        "",
        "terminal_coding_agent",
        "web_ai_chat",
        "duet_app",
        "unknown",
    ]


@pytest.mark.asyncio
async def test_closed_thread_has_no_form(conclair):
    conclair.threads["T-a"][0]["status"] = "resolved"
    text = (await _get(f"/dashboard/chatroom/_thread?project={PROJECT}&thread=T-a")).text
    assert 'id="chat-post"' not in text
    assert "このスレッドは閉じています" in text


@pytest.mark.asyncio
async def test_missing_thread_says_so(conclair):
    text = (await _get(f"/dashboard/chatroom/_thread?project={PROJECT}&thread=T-nope")).text
    assert "スレッドを読めませんでした" in text and "ThreadNotFound" in text


# --- 拒否の理由が画面に出る -----------------------------------------------------------


@pytest.mark.asyncio
async def test_role_rejection_reason_reaches_the_flash_slot(conclair):
    adapter = AsyncMock()
    envelope = {"error_type": "RoleNotAllowed", "error": "Einstein may not claim role 'proposer'"}
    with (
        patch.object(
            chatroom_tools,
            "_check_role_allowed",
            AsyncMock(return_value=chatroom_tools._RoleDecision(error=envelope, role=None)),
        ),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        r = await _post(
            f"/ui/projects/{PROJECT}/threads/T-a/messages",
            {
                "type": "report",
                "author": "Einstein",
                "role": "proposer",
                "content": "x",
                "reply_to": "msg-45",
            },
        )
    assert r.status_code == 200
    assert 'class="alert alert-error"' in r.text
    assert "RoleNotAllowed" in r.text and "may not claim role" in r.text
    assert "HX-Trigger" not in r.headers  # 成功の合図を出さない ∴ 本文は消えない
    adapter.post_message.assert_not_called()


@pytest.mark.asyncio
async def test_decide_without_embodiment_is_refused_with_its_reason(conclair):
    adapter = AsyncMock()
    with patch.object(chatroom_tools, "_adapter", return_value=adapter):
        r = await _post(
            f"/ui/projects/{PROJECT}/threads/T-a/messages",
            {"type": "decide", "author": "Heisenberg", "role": "implementer", "content": "決定"},
        )
    assert "EmbodimentRequiredError" in r.text
    adapter.post_message.assert_not_called()


@pytest.mark.asyncio
async def test_accepted_post_signals_the_page(conclair):
    adapter = AsyncMock()
    adapter.post_message.return_value = {"msg": {"msg_id": "msg-46", "type": "report"}}
    with (
        patch.object(
            chatroom_tools,
            "_check_role_allowed",
            AsyncMock(return_value=chatroom_tools._RoleDecision(error=None, role="human")),
        ),
        patch.object(chatroom_tools, "_check_next_participant", AsyncMock(return_value=None)),
        patch.object(chatroom_tools, "_adapter", return_value=adapter),
    ):
        r = await _post(
            f"/ui/projects/{PROJECT}/threads/T-a/messages",
            {
                "type": "report",
                "author": "human",
                "role": "human",
                "content": "了解",
                "reply_to": "msg-45",
            },
        )
    assert r.headers.get("HX-Trigger") == "messagePosted"
    assert "msg-46" in r.text
    assert adapter.post_message.call_args.kwargs["reply_to"] == "msg-45"


def test_chatroom_js_shows_server_rejections_and_reloads_only_on_success():
    """拒否 (200 + alert-error) は hx-target にそのまま入る。JS は成功の合図でだけ本文を消す。"""
    from pathlib import Path

    js = (Path(chatroom_view.__file__).parent.parent / "static" / "js" / "chatroom.js").read_text(
        encoding="utf-8"
    )
    assert 'addEventListener("messagePosted"' in js
    assert "htmx:responseError" in js and "htmx:sendError" in js
    # 本文を消すのは messagePosted の中だけ
    assert js.count('getElementById("chat-content").value = ""') == 1


# --- 手直し: 制御行のキーの追加 -----------------------------------------------------


@pytest.mark.parametrize(
    "key", ["MERGE-WAIT", "CONTINUE", "ASK", "TIER-C-RESOLVED", "OPERATOR-TASK"]
)
def test_added_control_keys_are_extracted_only_at_the_end(key):
    tail = split_body(f"本文\n\n{key}: 値\nNEXT: Bohr")
    assert tail.controls == [(key, "値"), ("NEXT", "Bohr")]
    assert tail.markdown == "本文"
    middle = split_body(f"{key}: 途中の行\n\n本文の続き\n\nNEXT: Bohr")
    assert middle.controls == [("NEXT", "Bohr")]
    assert f"{key}: 途中の行" in middle.markdown


def test_tier_c_and_tier_c_resolved_are_different_keys():
    parsed = split_body("x\n\nTIER-C: yes\nTIER-C-RESOLVED: msg-9")
    assert parsed.controls == [("TIER-C", "yes"), ("TIER-C-RESOLVED", "msg-9")]


# --- 手直し: 「自分宛て」は人扱いの identity 全部 ---------------------------------


def _add_thread(fake: FakeConclair, tid: str, last: int, **msg_kw: Any) -> None:
    fake.threads[tid] = (
        _thread(tid, f"題 {tid}", last, 1),
        [_msg(last, thread_id=tid, **msg_kw)],
    )


@pytest.mark.asyncio
async def test_mine_includes_identities_recorded_as_human(conclair):
    _add_thread(conclair, "T-fermi", 50, content="x\n\nNEXT: Fermi")
    _add_thread(conclair, "T-curie", 51, content="x\n\nNEXT: Curie")
    _add_thread(conclair, "T-lower", 52, content="x\n\nNEXT: Human")
    mine = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}&filter=mine")).text
    for tid in ("T-a", "T-fermi", "T-curie", "T-lower"):
        assert f'data-thread="{tid}"' in mine
    assert 'data-thread="T-b"' not in mine  # NEXT Bohr (main-chain)
    assert 'class="next-chip is-me">NEXT Fermi' in mine
    assert re.search(r'自分宛て<span class="chat-filter-count">4</span>', mine)


@pytest.mark.asyncio
async def test_human_judgement_does_not_hardcode_names(conclair):
    """``Fermi`` という文字列はコードに無い。判定は identity 記録から来る。"""
    from pathlib import Path

    source = Path(chatroom_view.__file__).read_text(encoding="utf-8")
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    assert '"Fermi"' not in code and "'Fermi'" not in code


@pytest.mark.asyncio
async def test_unverifiable_next_target_is_reported_not_guessed(conclair):
    _add_thread(conclair, "T-fermi", 50, content="x\n\nNEXT: Fermi")
    UNAVAILABLE.add("Fermi")
    text = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}&filter=mine")).text
    assert 'data-thread="T-fermi"' not in text
    assert "Fermi が人かどうかを確認できませんでした" in text
    assert re.search(r'自分宛て<span class="chat-filter-count"[^>]*>1\+</span>', text)


@pytest.mark.asyncio
async def test_thread_pane_marks_a_human_recorded_next_as_mine(conclair):
    _add_thread(conclair, "T-fermi", 50, content="x\n\nNEXT: Fermi")
    text = (await _get(f"/dashboard/chatroom/_thread?project={PROJECT}&thread=T-fermi")).text
    assert 'class="next-chip is-me">NEXT Fermi' in text


# --- 手直し: 一覧の NEXT の取り方 --------------------------------------------------


def test_structured_next_participant_wins_over_the_body_line():
    msg = {"next_participant": "Fermi", "content": "x\n\nNEXT: Bohr"}
    assert chatroom_view.next_of(msg) == "Fermi"


@pytest.mark.asyncio
async def test_list_uses_structured_next_participant(conclair):
    _add_thread(conclair, "T-s", 60, content="x\n\nNEXT: Bohr", next_participant="Heisenberg")
    text = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")).text
    row = text[text.index('data-thread="T-s"') :]
    assert "NEXT Heisenberg" in row[:600]


def _many(fake: FakeConclair, n: int) -> list[str]:
    """最近動いた順に並ぶ n 本 (Conclair の一覧の順)。"""
    fake.threads.clear()
    ids = []
    for i in range(n):
        tid = f"T-{i:03d}"
        _add_thread(fake, tid, 1000 - i, content="x\n\nNEXT: Bohr")
        ids.append(tid)
    return ids


def _settings(**kw: Any) -> Settings:
    return Settings(**kw)


@pytest.mark.asyncio
async def test_cold_cache_reads_only_the_first_n_most_recent(conclair):
    ids = _many(conclair, 12)
    with patch.object(
        chatroom_view, "get_settings", return_value=_settings(chatroom_view_next_initial=5)
    ):
        text = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")).text
    assert conclair.get_ids == ids[:5]
    assert text.count("NEXT 未取得") == 7
    assert "7 本は NEXT を未取得です" in text
    # 未取得の行は、見えたときに 1 本だけ読む口を持つ
    assert (
        f'hx-get="/dashboard/chatroom/_next?project={PROJECT}&thread=T-011&last=msg-989"'
        in text
    )
    assert 'hx-trigger="revealed"' in text


@pytest.mark.asyncio
async def test_revealed_row_reads_one_thread_and_is_then_cached(conclair):
    _many(conclair, 12)
    with patch.object(
        chatroom_view, "get_settings", return_value=_settings(chatroom_view_next_initial=0)
    ):
        chip = (
            await _get(f"/dashboard/chatroom/_next?project={PROJECT}&thread=T-007&last=msg-993")
        ).text
        assert "NEXT Bohr" in chip and "未取得" not in chip
        assert conclair.get_ids == ["T-007"]
        text = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")).text
    assert conclair.get_ids == ["T-007"]  # 一覧は読み直さない
    assert text.count("NEXT 未取得") == 11


@pytest.mark.asyncio
async def test_next_chip_for_an_unreadable_thread_says_so(conclair):
    chip = (
        await _get(f"/dashboard/chatroom/_next?project={PROJECT}&thread=T-nope&last=msg-1")
    ).text
    assert "NEXT ?" in chip


@pytest.mark.asyncio
async def test_mine_filter_reads_every_thread(conclair):
    ids = _many(conclair, 12)
    _add_thread(conclair, "T-last", 1, content="x\n\nNEXT: human")
    with patch.object(
        chatroom_view, "get_settings", return_value=_settings(chatroom_view_next_initial=2)
    ):
        text = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}&filter=mine")).text
    assert sorted(conclair.get_ids) == sorted(ids + ["T-last"])
    assert 'data-thread="T-last"' in text
    assert "未取得" not in text


@pytest.mark.asyncio
async def test_concurrent_reads_are_capped(conclair):
    _many(conclair, 20)
    conclair.delay = 0.02
    settings = _settings(chatroom_view_next_initial=20, chatroom_view_next_concurrency=3)
    with patch.object(chatroom_view, "get_settings", return_value=settings):
        await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")
    assert conclair.get_calls == 20
    assert conclair.max_in_flight == 3


@pytest.mark.asyncio
async def test_reads_past_the_budget_are_left_pending(conclair):
    _many(conclair, 6)
    conclair.delay = 0.5
    settings = _settings(
        chatroom_view_next_initial=6,
        chatroom_view_next_concurrency=1,
        chatroom_view_next_budget_seconds=0.3,
    )
    with patch.object(chatroom_view, "get_settings", return_value=settings):
        text = (await _get(f"/dashboard/chatroom/_threads?project={PROJECT}")).text
    assert text.count("NEXT 未取得") == 6


def test_settings_come_from_yaml(tmp_path):
    from magickit import config as config_module

    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "chatroom_view:\n  next_concurrency: 2\n  next_initial: 15\n  next_budget_seconds: 3\n",
        encoding="utf-8",
    )
    loaded = config_module.Settings.from_yaml(str(cfg))
    assert loaded.chatroom_view_next_concurrency == 2
    assert loaded.chatroom_view_next_initial == 15
    assert loaded.chatroom_view_next_budget_seconds == 3


# --- 手直し: 稼働状況・Projects からのリンク ------------------------------------------


def test_ops_and_projects_link_into_the_new_page():
    from pathlib import Path

    root = Path(chatroom_view.__file__).parent.parent / "templates" / "partials"
    ops = (root / "ops_table.html").read_text(encoding="utf-8")
    projects = (root / "projects_body.html").read_text(encoding="utf-8")
    for text in (ops, projects):
        assert "/ui/" not in text
        assert "/dashboard/chatroom?project={{" in text
    assert "&thread={{ row.last_event.thread_id | urlencode }}" in ops


@pytest.mark.asyncio
async def test_a_thread_link_opens_with_that_thread_loaded(conclair):
    text = (await _get(f"/dashboard/chatroom?project={PROJECT}&thread=T-b")).text
    assert f'hx-get="/dashboard/chatroom/_thread?project={PROJECT}&thread=T-b"' in text
    assert '<input type="hidden" name="thread" value="T-b">' in text
