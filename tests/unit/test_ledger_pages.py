"""Projects と Tasks (再設計 ③, ``web/ledger.py``)。

外との境目だけを差し替える: Conclair は ``stops_view.read_loops``、
Prismind は ``read_registered`` / ``list_tasks_impl``。判定 (``ops.classify``)
と並べ方は本物を通す。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from magickit.config import Settings
from magickit.core.project_archive import ProjectArchiveStore
from magickit.web import ledger, ops

NOW = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
PAYLOAD = '<script>alert("x")</script>'


def _row(
    project: str,
    *,
    idle_minutes: float | None = 5,
    status: str = "running",
    threads: int = 12,
    messages: int = 300,
    open_threads: int = 2,
) -> ops.ProjectOps:
    row = ops.ProjectOps(
        project=project, thread_count=threads, message_count=messages, open_threads=open_threads
    )
    row.status = status
    row.idle_seconds = idle_minutes * 60 if idle_minutes is not None else None
    row.heartbeat_at = NOW - timedelta(minutes=idle_minutes) if idle_minutes is not None else None
    row.idle_text = f"{int(idle_minutes)}分前" if idle_minutes is not None else "不明"
    return row


def _task(task_id: str, status: str = "not_started", **kw: Any) -> dict[str, Any]:
    task = {
        "task_id": task_id,
        "name": f"task {task_id}",
        "status": status,
        "priority": "medium",
        "category": "design",
        "blocked_by": [],
        "notes": f"notes of {task_id}",
        "completed_at": None,
        "phase": "p1",
    }
    task.update(kw)
    return task


def _ledger(tasks: list[dict[str, Any]], recommended: dict | None = None, **kw) -> dict:
    stats = {"total": len(tasks), "completed": 0, "in_progress": 0, "blocked": 0, "not_started": 0}
    for t in tasks:
        stats[t["status"]] += 1
    return {
        "success": True,
        "tasks": tasks,
        "recommended": recommended,
        "stats": stats,
        "current_phase": kw.get("current_phase", "p1"),
        "project": kw.get("project", ""),
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Conclair / Prismind の返事をテストごとに決められる口。"""
    ledger.clear_caches()
    settings = Settings(db_path=str(tmp_path / "magickit.db"))
    state: dict[str, Any] = {
        "loops": [],
        "loops_error": None,
        "registered": {},
        "registered_error": None,
        "ledgers": {},
        "calls": [],
    }

    async def fake_read_loops(_settings, *, now):
        return (None if state["loops_error"] else state["loops"]), state["loops_error"]

    async def fake_registered(_settings):
        if state["registered_error"]:
            return None, state["registered_error"]
        return state["registered"], None

    async def fake_list_tasks(*, settings, project, **_kw):
        state["calls"].append(project)
        value = state["ledgers"].get(project, _ledger([]))
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(ledger.stops_view, "read_loops", fake_read_loops)
    monkeypatch.setattr(ledger, "read_registered", fake_registered)
    monkeypatch.setattr(ledger, "list_tasks_impl", fake_list_tasks)
    monkeypatch.setattr(ledger, "get_settings", lambda: settings)
    state["settings"] = settings
    yield state
    ledger.clear_caches()


@pytest.fixture
def client(env) -> TestClient:
    app = FastAPI()
    app.include_router(ledger.router)
    return TestClient(app)


# --- Projects -------------------------------------------------------------------


def test_connected_card_shows_state_counts_ledger_and_links_to_the_chatroom(env, client):
    env["loops"] = [_row("spirrow-magickit", threads=14, messages=220, open_threads=3)]
    env["registered"] = {"spirrow-magickit": "Spirrow Magickit"}
    env["ledgers"]["spirrow-magickit"] = _ledger(
        [_task("T1", "completed"), _task("T2", "completed"), _task("T3"), _task("T4")]
    )

    html = client.get("/dashboard/projects/_body").text

    assert 'href="/dashboard/chatroom?project=spirrow-magickit"' in html
    assert '<span class="badge badge-ok">稼働中</span>' in html
    assert "open <strong>3</strong>" in html and "スレッド 14" in html and "発言 220" in html
    assert "タスク 2 / 4 完了" in html
    assert 'style="width: 50.0%"' in html


@pytest.mark.parametrize(
    "status,label,badge",
    [("stalled", "動きなし", "badge-warn"), ("held", "HOLD", "badge-neutral")],
)
def test_state_badges_use_the_ops_wording(env, client, status, label, badge):
    env["loops"] = [_row("p", status=status)]

    html = client.get("/dashboard/projects/_body").text

    assert f'<span class="badge {badge}">{label}</span>' in html


def test_a_project_without_a_ledger_gets_no_bar_and_no_ledger_read(env, client):
    env["loops"] = [_row("chat-only")]
    env["registered"] = {}

    html = client.get("/dashboard/projects/_body").text

    assert "mini-bar" not in html
    assert "台帳" not in html.split("ループにつながっていない")[0].split("project-grid")[1]
    assert env["calls"] == []


def test_a_ledger_with_no_tasks_says_so(env, client):
    env["loops"] = [_row("p")]
    env["registered"] = {"p": "P"}

    html = client.get("/dashboard/projects/_body").text

    assert "台帳にタスクはありません" in html


def test_prismind_unreachable_is_said_not_shown_as_empty(env, client):
    env["loops"] = [_row("p")]
    env["registered_error"] = "Prismind に届きません (connect timeout)"

    html = client.get("/dashboard/projects/_body").text

    assert "タスク台帳を読めませんでした（Prismind に届きません (connect timeout)）" in html
    # カードは出る (Conclair は読めている)
    assert 'href="/dashboard/chatroom?project=p"' in html


def test_one_ledger_failing_marks_that_card_only(env, client):
    env["loops"] = [_row("a"), _row("b")]
    env["registered"] = {"a": "A", "b": "B"}
    env["ledgers"]["a"] = {"success": False, "error": "boom"}
    env["ledgers"]["b"] = _ledger([_task("T1", "completed")])

    html = client.get("/dashboard/projects/_body").text

    assert html.count("台帳を読めませんでした") == 1
    assert "タスク 1 / 1 完了" in html


def test_conclair_unreadable_is_said(env, client):
    env["loops_error"] = "conclair に接続できません (down)"
    env["registered"] = {"p": "P"}

    html = client.get("/dashboard/projects/_body").text

    assert "チャットルームを読めませんでした（conclair に接続できません (down)）" in html
    # どちらのセクションも「ありません」と言わず、件数も出さない
    assert "いまループにつながっているプロジェクトはありません" not in html
    assert "いまループにつながっていないプロジェクトはありません" not in html
    assert html.count('<span class="count">—</span>') == 2
    # チャットルームが読めないのに「チャットルームなし」とは言わない
    assert "チャットルームなし" not in html


def test_unconnected_and_ledger_only_projects_are_listed_one_per_row(env, client):
    env["loops"] = [_row("old-scratch", status="unmanaged", idle_minutes=60 * 24 * 40)]
    env["registered"] = {"x-operation": "X運用"}

    html = client.get("/dashboard/projects/_body").text

    assert '<table class="table others-table">' in html
    assert 'href="/dashboard/chatroom?project=old-scratch"' in html
    assert "チャットルームなし" in html  # x-operation
    assert html.count(">アーカイブ</button>") == 2


def test_cards_are_ordered_by_the_latest_move(env, client):
    env["loops"] = [_row("slow", idle_minutes=300), _row("fresh", idle_minutes=1)]

    html = client.get("/dashboard/projects/_body").text

    assert html.index("fresh") < html.index("slow")


def test_archive_hides_and_restore_brings_back_without_touching_data(env, client):
    env["loops"] = [_row("old", status="unmanaged")]

    html = client.post("/dashboard/projects/_archive", data={"project": "old"}).text

    assert "アーカイブしたプロジェクト 1 件" in html
    assert "いまループにつながっていないプロジェクトはありません" in html

    html = client.post("/dashboard/projects/_archive", data={"project": "old", "undo": "1"}).text

    assert "アーカイブしたプロジェクト" not in html
    assert ">アーカイブ</button>" in html


@pytest.mark.asyncio
async def test_the_archive_store_only_records_and_forgets(tmp_path):
    store = ProjectArchiveStore(str(tmp_path / "m.db"))

    await store.archive("p", actor="takahito")
    await store.archive("p")  # 二度目も壊れない
    assert set(await store.read()) == {"p"}

    await store.restore("p")
    await store.restore("never-archived")  # 無いものを戻しても何も起きない
    assert await store.read() == {}


def test_project_names_are_escaped(env, client):
    env["loops"] = [_row(PAYLOAD), _row("u" + PAYLOAD, status="unmanaged")]

    html = client.get("/dashboard/projects/_body").text

    assert PAYLOAD not in html
    assert "&lt;script&gt;" in html


def test_the_page_shell_has_the_name_filter_and_does_not_touch_backends(env, client):
    html = client.get("/dashboard/projects").text

    assert 'id="project-filter"' in html
    assert 'hx-get="/dashboard/projects/_body"' in html
    assert env["calls"] == []


# --- Tasks --------------------------------------------------------------------


def _tasks_html(client, **params) -> str:
    return client.get("/dashboard/tasks/_body", params=params).text


def test_a_project_without_a_ledger_says_so(env, client):
    env["registered"] = {"other": "Other"}

    html = _tasks_html(client, project="chat-only")

    assert "chat-only</strong> はタスク台帳を持っていません" in html
    assert env["calls"] == []


def test_a_ledger_with_zero_tasks_says_so(env, client):
    env["registered"] = {"p": "P"}

    html = _tasks_html(client, project="p")

    assert "いま p の台帳にタスクはありません" in html


def test_prismind_unreachable_is_not_shown_as_zero(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = {"success": False, "error": "Failed to get tasks: connect timeout"}

    html = _tasks_html(client, project="p")

    assert "タスク台帳を読めませんでした（Failed to get tasks: connect timeout）" in html
    assert "0 件ではなく" in html
    assert "progress-card" not in html


def test_project_list_unreadable_is_not_no_projects(env, client):
    env["registered_error"] = "Prismind に届きません (down)"

    html = _tasks_html(client)

    assert "タスク台帳を読めませんでした（Prismind に届きません (down)）" in html
    assert "台帳を持つプロジェクトはありません" not in html
    # 中身の無いセレクトは出さない
    assert "task-pickers" not in html


def test_failures_are_not_cached(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = {"success": False, "error": "x"}
    _tasks_html(client, project="p")
    env["ledgers"]["p"] = _ledger([_task("T1")])

    html = _tasks_html(client, project="p")

    assert "読めませんでした" not in html
    assert env["calls"] == ["p", "p"]


def test_progress_card_rate_counts_and_stacked_bar(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger(
        [
            _task("T1", "completed"),
            _task("T2", "completed"),
            _task("T3", "completed"),
            _task("T4", "in_progress"),
            _task("T5", "blocked"),
            _task("T6"),
            _task("T7"),
            _task("T8"),
        ]
    )

    html = _tasks_html(client, project="p")

    assert '<p class="progress-rate">38<span>%</span></p>' in html
    assert "8 件中 3 件が完了" in html
    assert 'class="seg seg-completed" style="width: 37.5%"' in html
    assert 'class="seg seg-in_progress" style="width: 12.5%"' in html
    assert 'class="seg seg-blocked" style="width: 12.5%"' in html
    for label in ("完了", "進行中", "未着手", "ブロック"):
        assert f"{label} <strong>" in html


def test_next_pick_is_the_recommended_task(env, client):
    env["registered"] = {"p": "P"}
    rec = _task("T9", priority="high", name="次はこれ")
    env["ledgers"]["p"] = _ledger([_task("T1", "completed"), rec], recommended=rec)

    html = _tasks_html(client, project="p")

    pick = html[html.index('class="next-pick"') :]
    pick = pick[: pick.index("</p>")]
    assert "T9" in pick and "次はこれ" in pick and "badge-high" in pick and "高" in pick


def test_tabs_count_and_blocked_sits_with_not_started(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger(
        [_task("T1", "in_progress"), _task("T2", "blocked"), _task("T3"), _task("T4", "completed")]
    )

    html = _tasks_html(client, project="p", tab="not_started")

    tabs = re.findall(r'>\s*(進行中|未着手|完了) <span class="tab-count">(\d+)</span>', html)
    assert tabs == [("進行中", "1"), ("未着手", "2"), ("完了", "1")]
    assert 'data-task="T2"' in html and 'data-task="T3"' in html
    assert 'data-task="T1"' not in html
    assert '<span class="badge badge-blocked">ブロック</span>' in html


def test_default_tab_is_in_progress_when_there_is_any(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger([_task("T1", "in_progress"), _task("T2")])

    html = _tasks_html(client, project="p")

    assert 'data-task="T1"' in html and 'data-task="T2"' not in html


def test_empty_tab_says_so(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger([_task("T1")])

    html = _tasks_html(client, project="p", tab="completed")

    assert "いま完了のタスクはありません" in html


def test_row_columns_category_priority_and_dependencies(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger(
        [
            _task("T1", "completed"),
            _task("T2", "in_progress", category="bug", priority="high", blocked_by=["T1", "T3"]),
            _task("T3"),
            _task("T4", "in_progress", category="mystery", priority="low"),
        ]
    )

    html = _tasks_html(client, project="p")

    row = html[html.index('data-task="T2"') :]
    row = row[: row.index("</tr>")]
    assert ">不具合<" in row
    assert '<span class="badge badge-high">高</span>' in row
    # 完了済みのタスクを指す依存は注意の色、まだのものは普通
    assert re.search(r'class="badge badge-warn" title="完了済み[^"]*">T1<', row)
    assert re.search(r'class="badge badge-low">T3<', row)
    other = html[html.index('data-task="T4"') :]
    assert ">mystery<" in other[: other.index("</tr>")]


def test_notes_are_in_a_hidden_row_and_escaped(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger(
        [_task("T1", "in_progress", notes="1 行目\n" + PAYLOAD, name=PAYLOAD)]
    )

    html = _tasks_html(client, project="p")

    assert 'aria-controls="notes-1"' in html
    assert '<tr class="task-notes-row" id="notes-1" hidden>' in html
    assert PAYLOAD not in html
    assert "1 行目\n&lt;script&gt;" in html


def test_phase_filter_recomputes_progress_and_the_next_pick(env, client):
    env["registered"] = {"p": "P"}
    rec_all = _task("T1", phase="a", priority="high")
    env["ledgers"]["p"] = _ledger(
        [rec_all, _task("T2", phase="b"), _task("T3", "completed", phase="b")],
        recommended=rec_all,
    )

    html = _tasks_html(client, project="p", phase="b")

    assert "2 件中 1 件が完了" in html
    assert '<option value="b" selected>' in html
    pick = html[html.index('class="next-pick"') :]
    assert "T2" in pick[: pick.index("</p>")]


def test_an_unknown_phase_falls_back_to_all(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger([_task("T1"), _task("T2", phase="b")])

    html = _tasks_html(client, project="p", phase="nope")

    assert "2 件中 0 件が完了" in html


def test_tasks_table_scrolls_sideways_on_a_narrow_screen(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger([_task("T1", "in_progress")])

    html = _tasks_html(client, project="p")

    assert '<div class="table-wrap">' in html
    assert "table-stack" not in html


def test_the_old_execution_queue_is_not_on_the_page(env, client):
    """古い実行キュー (自前 SQLite の Test Task) はこのページから外した。"""
    html = client.get("/dashboard/tasks").text

    assert "/dashboard/_tasks" not in html
    assert "_task_stats" not in html
    assert "connectProjectWebSocket" not in html


# --- read_registered (Prismind の境目そのもの) ----------------------------------


@pytest.mark.asyncio
async def test_read_registered_says_when_prismind_is_unreachable(monkeypatch):
    ledger.clear_caches()

    class Down:
        def __init__(self, *_a, **_kw):
            pass

        async def list_projects(self, **_kw):
            raise httpx.ConnectError("down")

    monkeypatch.setattr(ledger, "prismind_adapter", Down)
    registered, error = await ledger.read_registered(Settings())

    assert registered is None
    assert "Prismind に届きません" in error


@pytest.mark.asyncio
async def test_read_registered_skips_prismind_archived_projects(monkeypatch):
    ledger.clear_caches()

    class Up:
        def __init__(self, *_a, **_kw):
            pass

        async def list_projects(self, **_kw):
            return [
                {"project": "a", "name": "A", "status": "active"},
                {"project": "b", "name": "B", "status": "archived"},
            ]

    monkeypatch.setattr(ledger, "prismind_adapter", Up)
    registered, error = await ledger.read_registered(Settings())

    assert error is None
    assert registered == {"a": "A"}
    ledger.clear_caches()


@pytest.mark.asyncio
async def test_read_registered_does_not_read_garbage_as_no_projects(monkeypatch):
    ledger.clear_caches()

    class Odd:
        def __init__(self, *_a, **_kw):
            pass

        async def list_projects(self, **_kw):
            return "not json"

    monkeypatch.setattr(ledger, "prismind_adapter", Odd)
    registered, error = await ledger.read_registered(Settings())

    assert registered is None
    assert error == "Prismind の応答を読めませんでした"


def test_category_labels():
    assert ledger.category_label("design") == "設計"
    assert ledger.category_label("TEST") == "テスト"
    assert ledger.category_label("bug") == "不具合"
    assert ledger.category_label("") == "—"
    assert ledger.category_label("art") == "art"


# --- 手直し: 開くプロジェクト (URL > 最後に開いたもの > 進行中が一番多いもの) -------------


def _three_ledgers(env):
    env["registered"] = {"alpha": "A", "beta": "B", "gamma": "G"}
    env["ledgers"]["alpha"] = _ledger([_task("A1", "in_progress")])
    env["ledgers"]["beta"] = _ledger([_task("B1", "in_progress"), _task("B2", "in_progress")])
    env["ledgers"]["gamma"] = _ledger([_task("G1")])


def _selected(html: str) -> str:
    return re.search(r'<option value="([^"]*)" selected>', html).group(1)


def test_without_memory_the_project_with_most_in_progress_opens(env, client):
    _three_ledgers(env)

    html = _tasks_html(client)

    assert _selected(html) == "beta"


def test_the_last_opened_project_is_remembered(env, client):
    _three_ledgers(env)

    _tasks_html(client, project="gamma")
    assert client.cookies.get(ledger.TASKS_PROJECT_COOKIE) == "gamma"

    html = _tasks_html(client)

    assert _selected(html) == "gamma"


def test_the_url_wins_over_the_memory(env, client):
    _three_ledgers(env)
    _tasks_html(client, project="gamma")

    html = _tasks_html(client, project="alpha")

    assert _selected(html) == "alpha"
    assert client.cookies.get(ledger.TASKS_PROJECT_COOKIE) == "alpha"


def test_a_remembered_project_without_a_ledger_is_ignored(env, client):
    _three_ledgers(env)
    client.cookies.set(ledger.TASKS_PROJECT_COOKIE, "gone", path="/dashboard/tasks")

    html = _tasks_html(client)

    assert _selected(html) == "beta"


def test_a_project_without_a_ledger_is_not_remembered(env, client):
    _three_ledgers(env)

    _tasks_html(client, project="chat-only")

    assert client.cookies.get(ledger.TASKS_PROJECT_COOKIE) is None


def test_an_unreadable_ledger_does_not_count_and_does_not_hide_the_rest(env, client):
    _three_ledgers(env)
    env["ledgers"]["beta"] = {"success": False, "error": "x"}

    html = _tasks_html(client)

    assert _selected(html) == "alpha"


def test_ties_go_by_name_and_all_zero_falls_back_to_the_first_name(env, client):
    env["registered"] = {"b": "B", "a": "A"}
    env["ledgers"]["a"] = _ledger([_task("A1", "in_progress")])
    env["ledgers"]["b"] = _ledger([_task("B1", "in_progress")])
    assert _selected(_tasks_html(client)) == "a"

    ledger.clear_caches()
    client.cookies.clear()
    env["ledgers"]["a"] = _ledger([_task("A1")])
    env["ledgers"]["b"] = _ledger([])
    assert _selected(_tasks_html(client)) == "a"


# --- 手直し: ブロック中 ----------------------------------------------------------


def _with_blocked(env):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger(
        [
            _task("T1", "in_progress"),
            _task("T2"),
            _task("T3", "blocked", blocked_by=["T1"]),
            _task("T4"),
            _task("T5", "blocked"),
        ]
    )


def test_blocked_tasks_lead_the_not_started_tab_with_a_badge(env, client):
    _with_blocked(env)

    html = _tasks_html(client, project="p", tab="not_started")

    order = re.findall(r'data-task="(T\d)"', html)
    assert order == ["T3", "T5", "T2", "T4"]
    row = html[html.index('data-task="T3"') :]
    row = row[: row.index("</tr>")]
    assert '<span class="badge badge-blocked">ブロック</span>' in row
    assert 'class="task-row is-blocked"' in html


def test_the_blocked_legend_jumps_to_the_not_started_tab(env, client):
    _with_blocked(env)

    html = _tasks_html(client, project="p")  # 進行中タブ

    legend = html[html.index('class="legend"') :]
    legend = legend[: legend.index("</ul>")]
    assert 'class="legend-link"' in legend
    assert "tab=not_started&focus=blocked" in legend

    jumped = _tasks_html(client, project="p", tab="not_started", focus="blocked")

    assert '<div class="table-wrap" data-focus="blocked">' in jumped
    active = re.search(r'class="tab is-active"[^>]*>\s*([^<\s]+)', jumped, re.S).group(1)
    assert active == "未着手"


def test_no_blocked_tasks_means_no_jump_link(env, client):
    env["registered"] = {"p": "P"}
    env["ledgers"]["p"] = _ledger([_task("T1")])

    html = _tasks_html(client, project="p")

    assert "legend-link" not in html


def test_focus_is_ignored_on_other_tabs(env, client):
    _with_blocked(env)

    html = _tasks_html(client, project="p", tab="completed", focus="blocked")

    assert "data-focus" not in html


def _luminance(hex_color: str) -> float:
    channels = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def test_the_blocked_badge_is_amber_and_readable():
    from pathlib import Path

    import magickit

    css = (Path(magickit.__file__).parent / "static/css/dashboard.css").read_text(encoding="utf-8")
    rule = re.search(r"\.badge-blocked \{([^}]*)\}", css).group(1)
    fg = re.search(r"(?<!-)color: (#[0-9A-Fa-f]{6})", rule).group(1)
    bg = re.search(r"background: (#[0-9A-Fa-f]{6})", rule).group(1)

    assert bg.upper() == "#F59E0B"
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    assert (hi + 0.05) / (lo + 0.05) >= 4.5
