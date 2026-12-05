"""Chatroom を Magickit の中で読む・書くページ (``/dashboard/chatroom``, 再設計 ④).

Conclair の ``/ui`` (``chatroom_proxy`` が中継する別アプリ) を置き換えるのではなく、
**同じデータを Magickit の見た目で出す**。``/ui`` は残してあり、各スレッドから
「Conclair UI で開く」で行ける。

読み書きの経路は既存のものだけを使う:

- 読む: :class:`~magickit.adapters.chatroom.ChatroomAdapter` (``list_threads`` /
  ``get_thread`` / ``list_project_summaries``)。MCP の ``chatroom_*`` と同じ adapter。
- 書く: フォームは ``POST /ui/projects/{p}/threads/{t}/messages`` に送る。これは
  ``chatroom_writes`` が proxy より先に受け、MCP ツールと同じ gate (embodiment /
  role / close / naysayer / next_participant) を通してから Conclair に書く。
  **ここには gate を書かない** (2 つ目の実装は食い違う)。拒否は同じハンドラが
  返す ``alert-error`` の断片で、それをそのまま投稿欄の下に出す。

本文の扱い (:func:`split_body`):

- 末尾の制御行 (``NEXT:`` ``TIER-C:`` ``HUMAN-TASK:`` ``STOP:`` …) は本文から外して
  チップにする。**末尾のまとまりだけ**で、本文の途中・コードブロックの中に同じ
  文字列があっても触らない。
- ``<details><summary>objections</summary>`` の JSON ブロックは「指摘 N 件」に畳む。
- 行まるごとの HTML コメント (``<!-- source: ... -->`` など) は表示しない。
- 残りは Markdown として描く。**HTML は通さない** (``html=False``: 生の HTML は
  文字としてエスケープされる)。リンクは markdown-it の検査で ``javascript:`` などを
  落とし、画像は描かない (外部への読み込みを起こさない)。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Cookie, Request
from fastapi.responses import HTMLResponse
from markdown_it import MarkdownIt
from markupsafe import Markup

from magickit.adapters.chatroom import ChatroomAdapter
from magickit.config import Settings, get_settings
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.utils.logging import get_logger
from magickit.web import decisions
from magickit.web.deps import parse_ts, templates

logger = get_logger(__name__)

router = APIRouter(tags=["chatroom-view"])

# --- 本文の分解 ---------------------------------------------------------------

#: 末尾から外してチップにする制御行のキー。**知っているものだけ**: 汎用の
#: ``[A-Z]+:`` にすると、本文の最後の行が ``R4: ...`` や ``NOTE: ...`` のときに
#: 本文が欠ける。足すときはここに足す。
CONTROL_KEYS = (
    "NEXT",
    "STOP",
    "TIER-C",
    "TIER-C-CHECK",
    "HUMAN-TASK",
    "VERDICT",
    "DECIDED",
    "BLOCKED-ON",
)
_CONTROL_RE = re.compile(
    r"^(?P<key>"
    + "|".join(re.escape(k) for k in sorted(CONTROL_KEYS, key=len, reverse=True))
    + r"):(?:[ \t]+(?P<value>.*?))?[ \t]*$"
)
_COMMENT_LINE_RE = re.compile(r"^\s*<!--.*-->\s*$")
_FENCE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})")
_OBJ_OPEN_RE = re.compile(
    r"^\s*<details>\s*(?:<summary>\s*objections\s*</summary>\s*)?$", re.IGNORECASE
)
_OBJ_SUMMARY_RE = re.compile(r"^\s*<summary>\s*objections\s*</summary>\s*$", re.IGNORECASE)
_OBJ_CLOSE_RE = re.compile(r"^\s*</details>\s*$", re.IGNORECASE)


@dataclass
class Objections:
    """畳んだ objections ブロック。``items`` が読めなければ ``None`` で、``raw`` を出す。"""

    items: list[dict[str, Any]] | None
    raw: str

    @property
    def count(self) -> int | None:
        return None if self.items is None else len(self.items)


@dataclass
class ParsedBody:
    """1 通の本文を表示用に分けたもの。"""

    markdown: str
    controls: list[tuple[str, str]] = field(default_factory=list)
    objections: list[Objections] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)


def _fence_states(lines: list[str]) -> list[bool]:
    """各行が「コードフェンスの中 (開き・閉じの行を含む)」かどうか。

    CommonMark の規則どおり、閉じは同じ文字で開きと同じ長さ以上の行。
    """
    inside: list[bool] = []
    open_fence: str | None = None
    for line in lines:
        match = _FENCE_RE.match(line)
        if open_fence is None:
            if match:
                open_fence = match.group("fence")
                inside.append(True)
            else:
                inside.append(False)
            continue
        inside.append(True)
        if match:
            fence = match.group("fence")
            rest = line.strip()[len(fence) :]
            if fence[0] == open_fence[0] and len(fence) >= len(open_fence) and not rest.strip():
                open_fence = None
    return inside


def _parse_objections(block: list[str]) -> Objections:
    """``<details>`` の中の最初の json フェンスを読む。読めなければ items=None。"""
    raw = "\n".join(block)
    body: list[str] = []
    capturing = False
    for line in block:
        match = _FENCE_RE.match(line)
        if match and not capturing:
            capturing = True
            continue
        if match and capturing:
            break
        if capturing:
            body.append(line)
    try:
        data = json.loads("\n".join(body)) if body else None
    except ValueError:
        data = None
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        return Objections(items=data, raw=raw)
    return Objections(items=None, raw=raw)


def split_body(content: str | None) -> ParsedBody:
    """本文を「Markdown・末尾の制御行・objections・コメント」に分ける。

    - 制御行は**末尾のまとまり**だけ (空行・行まるごとのコメントは挟まってよい)。
      本文の途中やコードフェンスの中にある ``NEXT: x`` は本文のまま残す。
    - objections は ``<details>`` から ``</details>`` まで (フェンスの外の行で判定)。
    - 行まるごとの HTML コメントはフェンスの外なら外す。
    """
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    fenced = _fence_states(lines)

    # 1. objections ブロック
    drop = [False] * len(lines)
    objections: list[Objections] = []
    i = 0
    while i < len(lines):
        if fenced[i] or not _OBJ_OPEN_RE.match(lines[i]):
            i += 1
            continue
        has_summary = "objections" in lines[i].lower()
        start = i
        j = i + 1
        if not has_summary:
            if j < len(lines) and _OBJ_SUMMARY_RE.match(lines[j]):
                has_summary = True
                j += 1
            else:
                i += 1
                continue
        end = None
        while j < len(lines):
            if not fenced[j] and _OBJ_CLOSE_RE.match(lines[j]):
                end = j
                break
            j += 1
        if end is None:
            # 閉じが無い: 畳まずに本文のまま出す (どこまでが指摘か分からない)。
            i += 1
            continue
        objections.append(_parse_objections(lines[start : end + 1]))
        for k in range(start, end + 1):
            drop[k] = True
        i = end + 1

    # 2. 末尾の制御行 (後ろから)
    controls: list[tuple[str, str]] = []
    comments: list[str] = []
    k = len(lines) - 1
    while k >= 0:
        line = lines[k]
        if drop[k] or not line.strip():
            k -= 1
            continue
        if fenced[k]:
            break
        if _COMMENT_LINE_RE.match(line):
            drop[k] = True
            k -= 1
            continue
        match = _CONTROL_RE.match(line)
        if not match:
            break
        controls.append((match.group("key"), (match.group("value") or "").strip()))
        drop[k] = True
        k -= 1
    controls.reverse()

    # 3. 残りの行まるごとのコメント
    for idx, line in enumerate(lines):
        if not drop[idx] and not fenced[idx] and _COMMENT_LINE_RE.match(line):
            drop[idx] = True
    for idx, line in enumerate(lines):
        if drop[idx] and _COMMENT_LINE_RE.match(line) and not fenced[idx]:
            comments.append(line.strip())

    kept = [line for idx, line in enumerate(lines) if not drop[idx]]
    return ParsedBody(
        markdown="\n".join(kept).strip("\n"),
        controls=controls,
        objections=objections,
        comments=comments,
    )


def _build_markdown() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "linkify": False, "breaks": True})
    md.enable(["table", "strikethrough"])
    # 画像は描かない: 本文の URL を開くたびに外へ読みに行くことになる。
    md.disable("image")

    def link_open(self, tokens, idx, options, env):  # type: ignore[no-untyped-def]
        tokens[idx].attrSet("rel", "noopener noreferrer")
        tokens[idx].attrSet("target", "_blank")
        return self.renderToken(tokens, idx, options, env)

    md.add_render_rule("link_open", link_open)
    return md


_MD = _build_markdown()


def render_markdown(text: str) -> Markup:
    """安全な部分だけの Markdown → HTML。生の HTML はエスケープされて文字になる。"""
    return Markup(_MD.render(text or ""))


# --- 発言の表示用の形 ------------------------------------------------------------

#: 頭文字の丸の色を決める役割。どれでもない著者 (gate などの中継) は relay。
_ROLE_TONES = ("proposer", "implementer", "naysayer", "human")


def role_tone(msg: dict[str, Any]) -> str:
    role = str(msg.get("role") or "").strip().lower()
    if role in _ROLE_TONES:
        return role
    if str(msg.get("author") or "") in chatroom_tools.HUMAN_IDENTITY_NAMES:
        return "human"
    return "relay"


def next_of(msg: dict[str, Any], parsed: ParsedBody | None = None) -> str | None:
    """その発言の次の担当。構造化 field が先、無ければ末尾の ``NEXT:`` 行。"""
    structured = str(msg.get("next_participant") or "").strip()
    if structured:
        return structured
    parsed = parsed or split_body(msg.get("content"))
    for key, value in reversed(parsed.controls):
        if key == "NEXT" and value:
            return value.split()[0]
    return None


def view_message(msg: dict[str, Any]) -> dict[str, Any]:
    parsed = split_body(msg.get("content"))
    return {
        "msg_id": str(msg.get("msg_id") or ""),
        "author": str(msg.get("author") or "?"),
        "role": str(msg.get("role") or ""),
        "tone": role_tone(msg),
        "type": str(msg.get("type") or ""),
        "timestamp": msg.get("timestamp"),
        "reply_to": msg.get("reply_to"),
        "closes_thread": msg.get("closes_thread"),
        "html": render_markdown(parsed.markdown),
        "controls": parsed.controls,
        "objections": parsed.objections,
        "next": next_of(msg, parsed),
    }


# --- 読み取り ---------------------------------------------------------------------

#: 1 回に出す発言の数 (古いものは「前の N 件を表示」)。
PAGE_SIZE = 20

FILTERS = (
    ("open", "open"),
    ("mine", "自分宛て"),
    ("closed", "閉じた"),
)
OPEN_STATUSES = ["active", "awaiting_reply", "parked"]
CLOSED_STATUSES = ["resolved", "superseded"]
#: 一覧に並べる上限。閉じたスレッドは最近動いた順の先頭だけ。
OPEN_LIMIT = 300
CLOSED_LIMIT = 100
#: 「自分宛て」の自分 = このページを使う人。投稿者の既定も同じ。
ME = chatroom_tools.HUMAN_IDENTITY_NAMES[0]

PROJECT_COOKIE = "magickit_chatroom_project"
PROJECT_COOKIE_MAX_AGE = 365 * 24 * 3600

STATUS_LABELS = {
    "active": ("active", "badge-ok"),
    "awaiting_reply": ("awaiting_reply", "badge-warn"),
    "parked": ("parked", "badge-neutral"),
    "resolved": ("resolved", "badge-neutral"),
    "superseded": ("superseded", "badge-neutral"),
}

MSG_TYPES = ("report", "question", "answer", "handoff", "ack", "decide")
EMBODIMENTS = ("terminal_coding_agent", "web_ai_chat", "unknown")

#: スレッド 1 本の読み取り結果。``last_msg_id`` が同じ間は読み直さない
#: (一覧の NEXT を出すために open のスレッドを全部読むので)。
_THREAD_CACHE: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
_THREAD_CACHE_MAX = 600
#: 一覧の NEXT を読むときの並列数と全体の締め切り (秒)。
_NEXT_CONCURRENCY = 6
_NEXT_BUDGET_S = 8.0


def _adapter(settings: Settings | None = None) -> ChatroomAdapter:
    settings = settings or get_settings()
    return ChatroomAdapter(base_url=settings.conclair_url, timeout=settings.conclair_timeout)


def clear_caches() -> None:
    _THREAD_CACHE.clear()


def _is_error(result: Any) -> bool:
    return not isinstance(result, dict) or "error_type" in result


def _error_text(result: Any) -> str:
    if isinstance(result, dict):
        return f"{result.get('error_type', '?')}: {result.get('error', '')}"
    return str(result)


async def _get_thread(
    adapter: ChatroomAdapter, project: str, thread_id: str, last_msg_id: str | None = None
) -> dict[str, Any]:
    """スレッドを読む。``last_msg_id`` が分かっていて変わっていなければキャッシュ。"""
    key = (project, thread_id)
    cached = _THREAD_CACHE.get(key)
    if cached and last_msg_id and cached[0] == last_msg_id:
        return cached[1]
    try:
        result = await adapter.get_thread(project=project, thread_id=thread_id, mode="full")
    except Exception as e:  # noqa: BLE001 - 読めなかったと出す
        return {"error_type": "Unreachable", "error": str(e)}
    if not _is_error(result):
        latest = str((result.get("thread") or {}).get("last_msg_id") or "")
        if latest:
            if len(_THREAD_CACHE) >= _THREAD_CACHE_MAX:
                _THREAD_CACHE.pop(next(iter(_THREAD_CACHE)))
            _THREAD_CACHE[key] = (latest, result)
    return result


async def read_projects(settings: Settings) -> tuple[list[str], str | None]:
    """プロジェクト名 (最近動いた順)。読めなければ ``([], 理由)``。"""
    adapter = _adapter(settings)
    try:
        try:
            summaries = await adapter.list_project_summaries()
        except Exception as e:  # noqa: BLE001
            return [], f"Conclair に接続できません ({e})"
    finally:
        await adapter.close()
    if _is_error(summaries) or "items" not in summaries:
        return [], f"プロジェクト一覧を読めませんでした ({_error_text(summaries)})"
    items = [i for i in summaries["items"] if i.get("project")]
    items.sort(
        key=lambda i: (
            parse_ts(i.get("last_activity_at")) is not None,
            parse_ts(i.get("last_activity_at")) or 0,
        ),
        reverse=True,
    )
    return [str(i["project"]) for i in items], None


def pick_project(projects: list[str], requested: str, remembered: str) -> str:
    """URL の指定 > 最後に開いたもの > 最近動いたもの。一覧に無い名前は選ばない。"""
    for name in (requested, remembered):
        if name and name in projects:
            return name
    return projects[0] if projects else ""


async def _attach_next(
    adapter: ChatroomAdapter, project: str, threads: list[dict[str, Any]]
) -> int:
    """open のスレッドに最後の発言の NEXT を付ける。読めなかった本数を返す。"""
    sem = asyncio.Semaphore(_NEXT_CONCURRENCY)

    async def one(row: dict[str, Any]) -> None:
        async with sem:
            result = await _get_thread(adapter, project, row["thread_id"], row.get("last_msg_id"))
        if _is_error(result):
            return
        messages = result.get("messages") or []
        row["next"] = next_of(messages[-1]) if messages else None
        row["next_known"] = True

    for row in threads:
        row["next"] = None
        row["next_known"] = False
    tasks = [asyncio.create_task(one(row)) for row in threads]
    if tasks:
        _done, pending = await asyncio.wait(tasks, timeout=_NEXT_BUDGET_S)
        for task in pending:
            task.cancel()
    return sum(1 for row in threads if not row["next_known"])


async def collect_threads(settings: Settings, *, project: str, filter_: str) -> dict[str, Any]:
    """左の一覧。``filter_`` は open / mine / closed。"""
    filter_ = filter_ if filter_ in dict(FILTERS) else "open"
    out: dict[str, Any] = {
        "project": project,
        "filter": filter_,
        "filters": FILTERS,
        "threads": [],
        "error": None,
        "next_unknown": 0,
        "truncated": False,
        "me": ME,
        "counts": {},
    }
    if not project:
        return out
    adapter = _adapter(settings)
    try:
        statuses = CLOSED_STATUSES if filter_ == "closed" else OPEN_STATUSES
        limit = CLOSED_LIMIT if filter_ == "closed" else OPEN_LIMIT
        try:
            listed = await adapter.list_threads(
                project=project, status_filter=statuses, limit=limit
            )
        except Exception as e:  # noqa: BLE001
            listed = {"error_type": "Unreachable", "error": str(e)}
        if _is_error(listed):
            out["error"] = f"スレッド一覧を読めませんでした ({_error_text(listed)})"
            return out
        threads = [dict(t) for t in listed.get("items") or [] if t.get("thread_id")]
        out["truncated"] = int(listed.get("total") or 0) > len(threads)
        if filter_ != "closed":
            out["next_unknown"] = await _attach_next(adapter, project, threads)
            mine = [t for t in threads if (t.get("next") or "").lower() == ME]
            out["counts"] = {"open": len(threads), "mine": len(mine)}
            if filter_ == "mine":
                threads = mine
        else:
            out["counts"] = {"closed": int(listed.get("total") or len(threads))}
    finally:
        await adapter.close()
    out["threads"] = threads
    return out


@dataclass
class AuthorChoice:
    name: str
    roles: list[str]


async def author_choices() -> tuple[list[AuthorChoice], bool]:
    """投稿者に選べる identity。設定の候補のうち Prismind に登録があるものだけ。

    判断ページの「次の担当」と同じ出どころ・同じ照合 (``_lookup_identity``)。
    登録の確認ができなかった名前は出さない (fail-closed)。``human`` は確認が
    できなくても残す: 人がこのページから書く既定の名前で、gate も human を
    特別扱いする (embodiment 免除)。2 つ目の戻り値は「確認できない名前があった」。
    """
    names: list[str] = []
    for name in get_settings().decision_next_participant_choices:
        cleaned = str(name or "").strip()
        if cleaned and cleaned not in names:
            names.append(cleaned)
    if ME not in names:
        names.insert(0, ME)
    choices: list[AuthorChoice] = []
    unknown = False
    for name in names:
        try:
            lookup = await asyncio.wait_for(decisions._resolve_identity(name), timeout=1.5)
        except Exception:  # noqa: BLE001 - timeout / transport
            lookup = None
        if lookup is None or lookup.is_unavailable:
            unknown = True
            if name == ME:
                choices.append(AuthorChoice(ME, [chatroom_tools.HUMAN_ROLE]))
            continue
        if not lookup.found:
            continue
        choices.append(AuthorChoice(name, list(lookup.allowed_roles)))
    choices.sort(key=lambda c: c.name != ME)
    return choices, unknown


def _page_messages(
    messages: list[dict[str, Any]], before: str | None
) -> tuple[list[dict[str, Any]], int]:
    """``before`` より前の最後の PAGE_SIZE 件と、さらに前に残る件数。"""
    end = len(messages)
    if before:
        for idx, msg in enumerate(messages):
            if str(msg.get("msg_id")) == before:
                end = idx
                break
    start = max(0, end - PAGE_SIZE)
    return messages[start:end], start


async def collect_thread(
    settings: Settings, *, project: str, thread_id: str, with_form: bool = True
) -> dict[str, Any]:
    """右のスレッド。発言は最後の PAGE_SIZE 件。"""
    out: dict[str, Any] = {
        "project": project,
        "thread_id": thread_id,
        "error": None,
        "thread": {},
        "messages": [],
        "older": 0,
        "form": False,
        "form_note": "",
        "authors": [],
        "authors_unverified": False,
        "participants": [],
        "msg_types": MSG_TYPES,
        "embodiments": EMBODIMENTS,
        "mandatory_embodiment": chatroom_tools.MANDATORY_EMBODIMENT_MSG_TYPES,
        "human_names": chatroom_tools.HUMAN_IDENTITY_NAMES,
        "status_labels": STATUS_LABELS,
        "no_target_label": "宛先を送らない (本文の NEXT: 行に従う)",
        "conclair_url": decisions._thread_page_url(project, thread_id)
        if decisions._is_addressable_id(project) and decisions._is_addressable_id(thread_id)
        else None,
        "last_msg_id": "",
        "next": None,
    }
    adapter = _adapter(settings)
    try:
        result = await _get_thread(adapter, project, thread_id)
    finally:
        await adapter.close()
    if _is_error(result):
        out["error"] = f"スレッドを読めませんでした ({_error_text(result)})"
        return out
    messages = result.get("messages") or []
    out["thread"] = result.get("thread") or {}
    page, older = _page_messages(messages, None)
    out["messages"] = [view_message(m) for m in page]
    out["older"] = older
    if messages:
        out["last_msg_id"] = str(messages[-1].get("msg_id") or "")
        out["next"] = next_of(messages[-1])
    if not with_form:
        return out
    state = decisions._thread_write_state(out["thread"])
    if state != "open":
        out["form_note"] = (
            "このスレッドは閉じています。投稿できません。"
            if state == "closed"
            else "このスレッドの状態を判定できないため、投稿欄を出していません。"
        )
        return out
    authors, unverified = await author_choices()
    out["authors"] = authors
    out["authors_unverified"] = unverified
    # 次の担当は投稿者と同じく「登録のある名前」。
    out["participants"] = [a.name for a in authors]
    out["form"] = bool(authors)
    if not authors:
        out["form_note"] = "投稿者に使える identity を確認できませんでした。"
    return out


async def collect_older(
    settings: Settings, *, project: str, thread_id: str, before: str
) -> dict[str, Any]:
    adapter = _adapter(settings)
    try:
        result = await _get_thread(adapter, project, thread_id)
    finally:
        await adapter.close()
    if _is_error(result):
        return {
            "error": f"読めませんでした ({_error_text(result)})",
            "messages": [],
            "older": 0,
            "project": project,
            "thread_id": thread_id,
        }
    page, older = _page_messages(result.get("messages") or [], before)
    return {
        "error": None,
        "messages": [view_message(m) for m in page],
        "older": older,
        "project": project,
        "thread_id": thread_id,
    }


# --- routes -------------------------------------------------------------------------


@router.get("/dashboard/chatroom", response_class=HTMLResponse)
async def chatroom_page(
    request: Request,
    project: str = "",
    filter: str = "open",  # noqa: A002 - URL の名前
    thread: str = "",
    remembered: str = Cookie("", alias=PROJECT_COOKIE),
) -> HTMLResponse:
    settings = get_settings()
    projects, projects_error = await read_projects(settings)
    chosen = pick_project(projects, project, remembered)
    filter_ = filter if filter in dict(FILTERS) else "open"
    response = templates.TemplateResponse(
        request,
        "chatroom.html",
        {
            "active_page": "chatroom",
            "projects": projects,
            "projects_error": projects_error,
            "project": chosen,
            "filter": filter_,
            "thread_id": thread,
        },
    )
    if chosen and chosen != remembered:
        response.set_cookie(
            PROJECT_COOKIE,
            chosen,
            max_age=PROJECT_COOKIE_MAX_AGE,
            path="/dashboard/chatroom",
            samesite="lax",
            httponly=True,
        )
    return response


@router.get("/dashboard/chatroom/_threads", response_class=HTMLResponse)
async def chatroom_threads(
    request: Request,
    project: str = "",
    filter: str = "open",
    thread: str = "",  # noqa: A002
) -> HTMLResponse:
    context = await collect_threads(get_settings(), project=project, filter_=filter)
    context["selected"] = thread
    return templates.TemplateResponse(
        request,
        "partials/chatroom_threads.html",
        context,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/dashboard/chatroom/_thread", response_class=HTMLResponse)
async def chatroom_thread(request: Request, project: str = "", thread: str = "") -> HTMLResponse:
    context = await collect_thread(get_settings(), project=project, thread_id=thread)
    return templates.TemplateResponse(
        request,
        "partials/chatroom_thread.html",
        context,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/dashboard/chatroom/_messages", response_class=HTMLResponse)
async def chatroom_messages(request: Request, project: str = "", thread: str = "") -> HTMLResponse:
    """投稿のあとに発言だけを読み直す (投稿欄の書きかけ・選択を消さない)。"""
    context = await collect_thread(
        get_settings(), project=project, thread_id=thread, with_form=False
    )
    return templates.TemplateResponse(
        request,
        "partials/chatroom_messages.html",
        context,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/dashboard/chatroom/_older", response_class=HTMLResponse)
async def chatroom_older(
    request: Request, project: str = "", thread: str = "", before: str = ""
) -> HTMLResponse:
    context = await collect_older(get_settings(), project=project, thread_id=thread, before=before)
    return templates.TemplateResponse(
        request,
        "partials/chatroom_older.html",
        context,
        headers={"Cache-Control": "no-store"},
    )


__all__ = [
    "router",
    "split_body",
    "render_markdown",
    "next_of",
    "view_message",
    "collect_threads",
    "collect_thread",
    "clear_caches",
]
