"""サイドバーの「判例」— T-precedents-page-not-linked-from-dashboard。

正本: Bohr 設計 v1 (msg-3772) B-1〜B-3。起票は Fermi msg-3762。

固定すること:

- どのページのサイドバーにも ``/dashboard/precedents`` へのリンクが 1 つあり、
  判例のページ以外ではそれに ``aria-current`` が付かない (B-3 1)。
- 判例のページでは ``aria-current="page"`` が 1 つだけで、判例のリンクに付く (B-3 2)。
- ``/dashboard/_nav_counts`` は current が candidate の判例だけを数える。
  candidate から active に移った判例の旧い candidate 行は数えない。0 件と
  読めなかったときは空 (``0`` と書かない)。判例が読めなくても他の 2 つの
  バッジはそのまま返る (B-3 3)。
"""

from __future__ import annotations

import re

import httpx
import pytest

from magickit.core import discretion_precedents as dp
from magickit.main import create_app
from magickit.core import board_lanes
from magickit.web import board, nav, stops_view
from magickit.web import precedents as pw
from tests.unit.test_board import _FrozenClock, _no_deploys
from tests.unit.test_inbox import _ledger, _nav, _nav_adapter
from tests.unit.test_precedents_view import _candidate

PRECEDENTS_HREF = 'href="/dashboard/precedents"'


def _badge(html: str, badge_id: str) -> str:
    """``id`` で選んだバッジ ``<span>`` の文字。OOB で差し替わることも確かめる。

    属性の並び・空白・aria-label の文言には依存しない。
    """
    m = re.search(
        r'<span(?=\s)([^>]*\sid="' + re.escape(badge_id) + r'"[^>]*)>([^<]*)</span>',
        html,
    )
    assert m, f"badge {badge_id} not rendered"
    # 属性名は空白の直後で照合する（``data-id=`` / ``x-hx-swap-oob=`` を受け付けない）。
    assert re.search(r'\shx-swap-oob="true"', m.group(1))
    return m.group(2)


@pytest.fixture(autouse=True)
def _one_clock(monkeypatch):
    monkeypatch.setattr(board, "datetime", _FrozenClock)
    monkeypatch.setattr(board_lanes, "datetime", _FrozenClock)
    board._forget_cache()
    monkeypatch.setattr(stops_view, "_CACHE", None)
    yield
    board._forget_cache()


async def _get(path: str) -> str:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        r = await client.get(path)
    assert r.status_code == 200, r.text
    return r.text


def _precedents_link(html: str) -> str:
    """判例のリンクの ``<a ...>`` 開始タグ。"""
    assert html.count(PRECEDENTS_HREF) == 1
    start = html.rfind("<a ", 0, html.index(PRECEDENTS_HREF))
    return html[start : html.index(">", html.index(PRECEDENTS_HREF)) + 1]


@pytest.mark.parametrize("path", ["/dashboard/tasks", "/dashboard/decisions"])
async def test_every_page_links_the_precedents_page(monkeypatch, path):
    _no_deploys(monkeypatch)
    html = await _get(path)

    link = _precedents_link(html)
    assert 'class="sidebar-link"' in link
    assert "aria-current" not in link
    assert "<span>判例</span>" in html


async def test_the_precedents_page_marks_its_own_link(monkeypatch):
    _no_deploys(monkeypatch)
    html = await _get("/dashboard/precedents")

    assert html.count('aria-current="page"') == 1
    link = _precedents_link(html)
    assert 'aria-current="page"' in link
    assert "is-active" in link


async def test_the_precedents_badge_counts_current_candidates_only(
    temp_db_path, monkeypatch, isolated_precedent_stores
):
    """候補 2 件 + 有効 1 件 (rev 1 は candidate の旧行を持つ) → 2。"""
    store, _ = isolated_precedent_stores
    monkeypatch.setattr(pw, "_max_active", lambda: dp.DEFAULT_MAX_ACTIVE)
    _no_deploys(monkeypatch)
    await _candidate(store)
    await _candidate(store)
    approved = await _candidate(store)
    await pw.transition(
        precedent_id=approved["precedent_id"], expected_rev=1, to_status=dp.STATUS_ACTIVE,
        approver="takahito@example.com", approved_via="dashboard_tailnet",
    )
    history = await store.list_rows(history=True)
    assert [r["status"] for r in history if r["precedent_id"] == approved["precedent_id"]] == [
        dp.STATUS_CANDIDATE, dp.STATUS_ACTIVE,
    ]

    html = await _nav(temp_db_path, monkeypatch, _nav_adapter())

    assert _badge(html, "nav-count-precedents") == "2"
    _badge(html, "nav-count-todo")
    _badge(html, "nav-count-stops")


async def test_no_candidates_shows_no_precedents_badge(
    temp_db_path, monkeypatch, isolated_precedent_stores
):
    """空の store は例外ではなく 0 を返し、0 は空のバッジになる。

    ``_precedent_candidates`` は例外を None に変え、None も空に描画されるので、
    描画だけでは「読めた 0」と「読めなかった」を区別できない。先に 0 を確かめる。
    """
    store, _ = isolated_precedent_stores
    _no_deploys(monkeypatch)
    assert await store.count_current(dp.STATUS_CANDIDATE) == 0
    assert await nav._precedent_candidates() == 0

    html = await _nav(temp_db_path, monkeypatch, _nav_adapter())

    assert _badge(html, "nav-count-precedents") == ""


async def test_a_failing_precedent_store_blanks_only_its_badge(temp_db_path, monkeypatch):
    """判例が読めなくても、やること 1・停止 3 はそのまま出る (test_inbox と同じ種)。"""
    _no_deploys(monkeypatch)
    await _ledger(temp_db_path, ["thread:p/T-1", "pr:o/r#1"])

    class _Broken:
        async def count_current(self, status):
            raise RuntimeError("db gone")

    monkeypatch.setattr(pw, "_get_store", lambda: _Broken())
    from tests.unit.test_board import _put_material

    await _put_material(temp_db_path)
    html = await _nav(temp_db_path, monkeypatch, _nav_adapter())

    assert _badge(html, "nav-count-precedents") == ""
    assert _badge(html, "nav-count-todo") == "1"
    assert _badge(html, "nav-count-stops") == "3"
