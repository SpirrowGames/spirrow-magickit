"""Projects (``/dashboard/projects``) と Tasks (``/dashboard/tasks``)。

再設計 ③ (2026-12) で中身を差し替えた。以前の 2 ページは Magickit 自前の
SQLite (workspace / project / 実行キュー) を出していたが、そこにあるのは
初期の「Default Project」と、2026-01〜05 の試験用タスクだけで、実際の開発は
使っていない。実際に使っているのは次の 2 つ:

- **Conclair のプロジェクト** (チャットルーム)。状態の判定は稼働状況ページと
  同じ ``ops.classify`` (``stops_view.read_loops`` 経由) ∴ 件数・バッジが
  ページ間で食い違わない。
- **Prismind のタスク台帳** (T### のタスク)。読み方は MCP の ``list_tasks``
  と同じ ``list_tasks_impl`` をそのまま呼ぶ (並べ方・「次の候補」の選び方を
  2 つ持たない)。

**表示だけ。** 台帳にも Conclair にも書き込まない。書くのは「Projects の
一覧から隠す」表示の設定だけで、それは ``core/project_archive`` が持つ。

**読めないものは空にしない。** Prismind に届かなければ「台帳を読めません
でした」と書き、0 件とは言わない。台帳が無い (Prismind に登録が無い) と、
台帳はあるがタスクが 0 件、も別の言い方にする。後者 2 つは ``list_tasks``
の返り値では区別できない (未登録の project でも ``success`` で 0 件が返る)
∴ 「台帳がある」は Prismind の ``list_projects`` に載っているかで判定する。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Cookie, Form, Request
from fastapi.responses import HTMLResponse

from magickit.adapters.prismind import PrismindAdapter
from magickit.config import Settings, get_settings
from magickit.core.project_archive import ProjectArchiveStore
from magickit.mcp.tools.project import _parse_list_result
from magickit.mcp.tools.task import _find_recommended_task, list_tasks_impl
from magickit.utils.logging import get_logger
from magickit.utils.user import get_current_user
from magickit.web import stops_view
from magickit.web.deps import templates

logger = get_logger(__name__)

router = APIRouter(tags=["ledger"])

#: Prismind への 1 回の問い合わせの上限 (秒)。adapter 側の timeout は
#: 書き込みの実作業向けに 360 秒あり、それを継ぐとページが固まる。
LEDGER_TIMEOUT = 20.0

#: 台帳を読み直す間隔 (秒)。間の描き直しはキャッシュを使う。失敗はキャッシュしない。
TASKS_CACHE_SECONDS = 60.0
REGISTERED_CACHE_SECONDS = 300.0

#: Projects ページで台帳を同時に読む数。1 件ずつ MCP の往復になるので絞る。
LEDGER_CONCURRENCY = 4
# Tasks で最後に開いたプロジェクト。ブラウザごとに覚える (見る人ごとに違ってよい表示の設定なので
# Magickit の DB には持たない)。1 年。
TASKS_PROJECT_COOKIE = "magickit_tasks_project"
TASKS_PROJECT_COOKIE_MAX_AGE = 365 * 24 * 3600

#: 稼働状況と同じ言い方 (ops_table.html の badge_labels と揃える)。
STATE_LABELS = {
    "running": ("稼働中", "badge-ok"),
    "stalled": ("動きなし", "badge-warn"),
    "held": ("HOLD", "badge-neutral"),
    "unknown": ("不明", "badge-warn"),
}

#: category → 日本語。台帳の category は自由文 ∴ 知らない値はそのまま出す。
CATEGORY_LABELS = {
    "design": "設計",
    "spec": "仕様",
    "implementation": "実装",
    "impl": "実装",
    "feature": "機能",
    "test": "テスト",
    "testing": "テスト",
    "bug": "不具合",
    "fix": "修正",
    "refactor": "整理",
    "docs": "文書",
    "doc": "文書",
    "documentation": "文書",
    "research": "調査",
    "investigation": "調査",
    "asset": "アセット",
    "decision": "判断",
    "infra": "基盤",
    "ops": "運用",
    "chore": "雑務",
    "frontend": "フロントエンド",
    "backend": "バックエンド",
    "api": "API",
    "release": "リリース",
}

PRIORITY_LABELS = {
    "high": ("高", "badge-high"),
    "medium": ("中", "badge-neutral"),
    "low": ("低", "badge-low"),
}

TASK_STATUS_LABELS = {
    "in_progress": ("進行中", "badge-progress"),
    "not_started": ("未着手", "badge-neutral"),
    "completed": ("完了", "badge-ok"),
    "blocked": ("ブロック", "badge-blocked"),
}

#: タブ → そこに入る status。ブロックは「まだ進められない」∴ 未着手に入れる
#: (状態のバッジで区別する)。
TABS = (
    ("in_progress", "進行中", ("in_progress",)),
    ("not_started", "未着手", ("not_started", "blocked")),
    ("completed", "完了", ("completed",)),
)

_TASKS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_REGISTERED_CACHE: tuple[float, dict[str, str]] | None = None


def category_label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "—"
    return CATEGORY_LABELS.get(text.lower(), text)


# --- reading the ledger ------------------------------------------------------


async def read_registered(settings: Settings) -> tuple[dict[str, str] | None, str | None]:
    """台帳を持つプロジェクト (``project`` → 表示名)。読めなければ ``(None, 理由)``。

    Prismind 側で archived のものは含めない (``list_projects`` の既定と同じ)。
    """
    global _REGISTERED_CACHE
    now = time.monotonic()
    if _REGISTERED_CACHE and now - _REGISTERED_CACHE[0] < REGISTERED_CACHE_SECONDS:
        return _REGISTERED_CACHE[1], None

    adapter = PrismindAdapter(sse_url=settings.prismind_url, timeout=settings.prismind_timeout)
    try:
        raw = await asyncio.wait_for(
            adapter.list_projects(user=get_current_user()), timeout=LEDGER_TIMEOUT
        )
        items = _parse_list_result(raw)
    except TimeoutError:
        return None, f"Prismind が {LEDGER_TIMEOUT:.0f} 秒以内に答えませんでした"
    except Exception as e:  # noqa: BLE001 - render the failure, not a 500
        logger.warning("ledger: list_projects failed", error=str(e))
        return None, f"Prismind に届きません ({e})"

    # _parse_list_result は読めない応答を [{"result": ...}] に包んで返す。
    # それしか無いときは「台帳が 1 つも無い」とは言わない。
    entries = [i for i in items if isinstance(i, dict) and set(i) != {"result"}]
    if items and not entries:
        return None, "Prismind の応答を読めませんでした"

    registered: dict[str, str] = {}
    for item in entries:
        if item.get("status") == "archived":
            continue
        project = str(item.get("project_id") or item.get("project") or "").strip()
        if project:
            registered[project] = str(item.get("name") or project)
    _REGISTERED_CACHE = (now, registered)
    return registered, None


async def read_tasks(settings: Settings, project: str) -> dict[str, Any]:
    """``list_tasks(project=...)`` と同じ結果。失敗は ``{"success": False, "error"}``。"""
    now = time.monotonic()
    cached = _TASKS_CACHE.get(project)
    if cached and now - cached[0] < TASKS_CACHE_SECONDS:
        return cached[1]
    try:
        result = await asyncio.wait_for(
            list_tasks_impl(settings=settings, project=project), timeout=LEDGER_TIMEOUT
        )
    except TimeoutError:
        return {
            "success": False,
            "error": f"Prismind が {LEDGER_TIMEOUT:.0f} 秒以内に答えませんでした",
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("ledger: list_tasks failed", project=project, error=str(e))
        return {"success": False, "error": str(e)}
    if result.get("success"):
        _TASKS_CACHE[project] = (now, result)
    return result


def clear_caches() -> None:
    """テスト用。"""
    global _REGISTERED_CACHE
    _REGISTERED_CACHE = None
    _TASKS_CACHE.clear()


def _stats(tasks: list[dict[str, Any]]) -> dict[str, int]:
    stats = {"total": len(tasks), "completed": 0, "in_progress": 0, "not_started": 0, "blocked": 0}
    for task in tasks:
        status = task.get("status")
        stats[status if status in stats else "not_started"] += 1
    return stats


def _percent(part: int, total: int) -> float:
    return round(part * 100.0 / total, 1) if total else 0.0


# --- Projects -------------------------------------------------------------------


def _ledger_summary(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if result is None:
        return None
    if not result.get("success"):
        return {"error": result.get("error") or "読めませんでした"}
    stats = result.get("stats") or {}
    total = int(stats.get("total", 0) or 0)
    done = int(stats.get("completed", 0) or 0)
    return {"total": total, "completed": done, "percent": _percent(done, total)}


async def collect_projects(settings: Settings, *, now: datetime | None = None) -> dict[str, Any]:
    """Projects ページ 1 枚ぶんの context。"""
    now = now or datetime.now(UTC)
    (loops, loops_error), (registered, ledger_error) = await asyncio.gather(
        stops_view.read_loops(settings, now=now), read_registered(settings)
    )

    archived: dict[str, dict[str, Any]] = {}
    notices: list[str] = []
    try:
        archived = await ProjectArchiveStore(settings.db_path).read()
    except Exception as e:  # noqa: BLE001
        notices.append(f"アーカイブの設定を読めません ({e})。隠したプロジェクトも一覧に出ています")

    rows_by_project = {row.project: row for row in (loops or [])}
    names = set(rows_by_project) | set(registered or {})

    connected = []
    others = []
    hidden = []
    for project in sorted(names):
        row = rows_by_project.get(project)
        entry = {
            "project": project,
            "display_name": (registered or {}).get(project),
            "row": row,
            "has_ledger": registered is not None and project in registered,
            "has_chatroom": row is not None,
        }
        if project in archived:
            entry["archived"] = archived[project]
            hidden.append(entry)
        elif row is not None and row.status != "unmanaged":
            label, badge = STATE_LABELS.get(row.status, (row.status, "badge-neutral"))
            entry.update(state_label=label, state_badge=badge)
            connected.append(entry)
        else:
            others.append(entry)

    # 台帳は「つながっている」カードの分だけ読む (1 件ずつ MCP の往復になる)。
    sem = asyncio.Semaphore(LEDGER_CONCURRENCY)

    async def ledger_for(entry: dict[str, Any]) -> None:
        if not entry["has_ledger"]:
            entry["ledger"] = None
            return
        async with sem:
            entry["ledger"] = _ledger_summary(await read_tasks(settings, entry["project"]))

    await asyncio.gather(*(ledger_for(e) for e in connected))

    # 最後の動きが新しい順 (読めないものは最後)。
    def recent_first(entry: dict[str, Any]) -> float:
        row = entry["row"]
        if row is None or row.idle_seconds is None:
            return float("inf")
        return row.idle_seconds

    connected.sort(key=recent_first)
    others.sort(key=recent_first)

    return {
        "connected": connected,
        "others": others,
        "hidden": hidden,
        "loops_error": loops_error,
        "ledger_error": ledger_error,
        "notices": notices,
        "checked_at": now,
    }


# --- Tasks --------------------------------------------------------------------


def _task_row(task: dict[str, Any], completed_ids: set[str], known_ids: set[str]) -> dict[str, Any]:
    status = str(task.get("status") or "not_started")
    priority = str(task.get("priority") or "").lower()
    deps = []
    for dep in task.get("blocked_by") or []:
        dep = str(dep)
        deps.append({"id": dep, "done": dep in completed_ids, "known": dep in known_ids})
    status_label, status_badge = TASK_STATUS_LABELS.get(status, (status, "badge-neutral"))
    priority_label, priority_badge = PRIORITY_LABELS.get(priority, (priority or "—", "badge-low"))
    return {
        "id": str(task.get("task_id") or ""),
        "name": str(task.get("name") or ""),
        "phase": str(task.get("phase") or ""),
        "category": category_label(task.get("category")),
        "category_raw": str(task.get("category") or ""),
        "priority_label": priority_label,
        "priority_badge": priority_badge,
        "status": status,
        "status_label": status_label,
        "status_badge": status_badge,
        "deps": deps,
        "notes": str(task.get("notes") or ""),
        "completed_at": task.get("completed_at"),
        "recommended": bool(task.get("recommended")),
    }


async def _busiest_project(settings: Settings, names: list[str]) -> str | None:
    """進行中のタスクが一番多いプロジェクト。同数なら ``names`` の順 (名前順) で先。

    読めなかった台帳は数えない。全部 0 件 / 全部読めないときは None。
    1 件 1 往復なので同時 ``LEDGER_CONCURRENCY`` 件まで。結果は ``read_tasks`` の
    キャッシュに残るので、続けて開くプロジェクトの分はもう一度は取りに行かない。
    """
    sem = asyncio.Semaphore(LEDGER_CONCURRENCY)

    async def in_progress(name: str) -> int:
        async with sem:
            result = await read_tasks(settings, name)
        if not result.get("success"):
            return -1
        return sum(1 for t in result.get("tasks") or [] if t.get("status") == "in_progress")

    counts = await asyncio.gather(*(in_progress(n) for n in names))
    best = max(range(len(names)), key=lambda i: (counts[i], -i), default=None)
    if best is None or counts[best] <= 0:
        return None
    return names[best]


async def collect_tasks(
    settings: Settings,
    *,
    project: str = "",
    phase: str = "",
    tab: str = "",
    remembered: str = "",
    focus: str = "",
) -> dict[str, Any]:
    """Tasks ページの中身。project / phase / tab は URL のまま受け、知らない値は既定に倒す。

    開くプロジェクト: URL の ``project`` > 最後に開いたもの (``remembered``、cookie)
    > 進行中のタスクが一番多いもの > 名前順の先頭。``project_source`` にどれだったかを残す。
    """
    registered, registered_error = await read_registered(settings)
    options = sorted((registered or {}).items(), key=lambda kv: kv[0].lower())
    source = "url" if project else ""
    if not project and remembered and (registered is None or remembered in registered):
        # 一覧が読めないときも、覚えているものは開いてみる (読めなければそう出る)。
        project, source = remembered, "remembered"
    if not project and options:
        busiest = await _busiest_project(settings, [name for name, _ in options])
        project, source = (busiest, "busiest") if busiest else (options[0][0], "first")

    base: dict[str, Any] = {
        "project": project,
        "project_source": source,
        "phase": "",
        "tab": "",
        "project_options": options,
        "registered_error": registered_error,
        "phases": [],
        "state": None,
    }
    if not project:
        # 一覧が読めない、または台帳が 1 つも無い。
        base["state"] = "unreadable" if registered_error else "no_projects"
        base["error"] = registered_error
        return base
    if registered is not None and project not in registered:
        base["state"] = "no_ledger"
        return base

    result = await read_tasks(settings, project)
    if not result.get("success"):
        base["state"] = "unreadable"
        base["error"] = result.get("error") or "読めませんでした"
        return base

    all_tasks = list(result.get("tasks") or [])
    phases: list[str] = []
    for task in all_tasks:
        name = str(task.get("phase") or "")
        if name and name not in phases:
            phases.append(name)
    if phase not in phases:
        phase = ""
    tasks = [t for t in all_tasks if not phase or t.get("phase") == phase]

    # 「次の候補」は list_tasks(phase=...) と同じ選び方を、選んだフェーズの中でやる。
    recommended = _find_recommended_task(tasks) if phase else result.get("recommended")

    stats = _stats(tasks)
    completed_ids = {str(t.get("task_id")) for t in all_tasks if t.get("status") == "completed"}
    known_ids = {str(t.get("task_id")) for t in all_tasks}
    rows = [_task_row(t, completed_ids, known_ids) for t in tasks]

    by_tab = {key: [r for r in rows if r["status"] in statuses] for key, _, statuses in TABS}
    # ブロック中は未着手タブの一番上 (並びは保つ安定ソート)。
    by_tab["not_started"].sort(key=lambda r: r["status"] != "blocked")
    # 完了は新しく終わった順 (completed_at が無いものは "" で最後に来る)。
    by_tab["completed"].sort(key=lambda r: str(r["completed_at"] or ""), reverse=True)
    if tab not in by_tab:
        tab = "in_progress" if by_tab["in_progress"] else "not_started"

    segments = [
        ("completed", "完了", stats["completed"]),
        ("in_progress", "進行中", stats["in_progress"]),
        ("not_started", "未着手", stats["not_started"]),
        ("blocked", "ブロック", stats["blocked"]),
    ]
    return {
        **base,
        "state": "empty" if not all_tasks else "ok",
        "phase": phase,
        "phases": phases,
        "current_phase": result.get("current_phase") or "",
        "tab": tab,
        # 凡例「ブロック N」から来たとき、最初のブロック中の行へ移る。
        "focus": "blocked" if focus == "blocked" and tab == "not_started" else "",
        "tabs": [(key, label, len(by_tab[key])) for key, label, _ in TABS],
        "rows": by_tab[tab],
        "stats": stats,
        "percent": _percent(stats["completed"], stats["total"]),
        "segments": [
            (key, label, count, _percent(count, stats["total"])) for key, label, count in segments
        ],
        "recommended": (
            {
                "id": recommended.get("task_id"),
                "name": recommended.get("name"),
                "priority_label": PRIORITY_LABELS.get(
                    str(recommended.get("priority") or "").lower(), ("—", "badge-low")
                ),
            }
            if recommended
            else None
        ),
    }


# --- routes ---------------------------------------------------------------------


@router.get("/dashboard/projects", response_class=HTMLResponse)
async def projects_page(request: Request) -> HTMLResponse:
    """Projects。中身は fragment から来る (Conclair / Prismind が遅くても枠は出る)。"""
    return templates.TemplateResponse(request, "projects.html", {"active_page": "projects"})


@router.get("/dashboard/projects/_body", response_class=HTMLResponse)
async def projects_body(request: Request) -> HTMLResponse:
    context = await collect_projects(get_settings())
    return templates.TemplateResponse(request, "partials/projects_body.html", context)


@router.post("/dashboard/projects/_archive", response_class=HTMLResponse)
async def projects_archive(
    request: Request,
    project: str = Form(...),
    undo: str = Form(""),
    actor: str = Form(""),
) -> HTMLResponse:
    """一覧から隠す / 戻す。データは消さない (``core/project_archive``)。"""
    settings = get_settings()
    flash_error = None
    store = ProjectArchiveStore(settings.db_path)
    try:
        if undo == "1":
            await store.restore(project)
        else:
            await store.archive(project, actor=actor.strip() or None)
    except Exception as e:  # noqa: BLE001 - keep the page and say why
        logger.warning("Project archive write failed", project=project, error=str(e))
        flash_error = f"アーカイブの設定を書けませんでした ({e})"
    context = await collect_projects(settings)
    context["flash_error"] = flash_error
    return templates.TemplateResponse(request, "partials/projects_body.html", context)


@router.get("/dashboard/tasks", response_class=HTMLResponse)
async def tasks_page(
    request: Request, project: str = "", phase: str = "", tab: str = ""
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "tasks.html",
        {"active_page": "tasks", "project": project, "phase": phase, "tab": tab},
    )


@router.get("/dashboard/tasks/_body", response_class=HTMLResponse)
async def tasks_body(
    request: Request,
    project: str = "",
    phase: str = "",
    tab: str = "",
    focus: str = "",
    remembered: str = Cookie("", alias=TASKS_PROJECT_COOKIE),
) -> HTMLResponse:
    context = await collect_tasks(
        get_settings(),
        project=project,
        phase=phase,
        tab=tab,
        remembered=remembered,
        focus=focus,
    )
    response = templates.TemplateResponse(request, "partials/tasks_body.html", context)
    # 台帳を開けたプロジェクトだけ覚える (無い名前・読めない一覧の名前は覚えない)。
    if context["state"] in ("ok", "empty") and context["project"] != remembered:
        response.set_cookie(
            TASKS_PROJECT_COOKIE,
            context["project"],
            max_age=TASKS_PROJECT_COOKIE_MAX_AGE,
            path="/dashboard/tasks",
            samesite="lax",
            httponly=True,
        )
    return response


__all__ = ["router", "collect_projects", "collect_tasks", "category_label"]
