"""develop 運用に合わせた PR の分類と、ループ merge 停滞のカード。

Thread spirrow-magickit/T-pr-page-misses-develop-merges (Bohr msg-2380 / msg-2387,
and Einstein's go on msg-2387):

- D1: a PR into ``main`` is a human's merge whatever
  ``GITHUB_PROTECTED_BASE_BRANCHES`` says, on the PR page and in the
  dispatcher's merge refusal alike (``human_merge_bases``).
- D2: a PR the loop has not merged past ``prs_stale_hours`` is a 人手タスク
  card in the inbox, read through ``prs.get_overview`` itself — so the card
  appears and leaves without anybody opening ``/dashboard/prs`` — and an
  unread PR list is said, not hidden.
- D3: the merge-wait card of a parked thread leaves once the thread moves on
  past the parked head (the cognilens T-llm-wiki-integrate-page shape: parked
  at the gate's msg-018, then the relay's merge notice and ``STOP: done``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from magickit.core.pr_watch import PrSnapshot
from magickit.mcp import github_dispatch
from magickit.mcp.github_dispatch import (
    _IMPLEMENTER_PAT_ENV,
    _PROTECTED_BASE_ENV,
    _execute_operation,
    human_merge_bases,
)
from magickit.core import develop_pr_classify as dpc
from magickit.web import board, develop_prs, prs
from tests.unit.test_board import (
    NOW,
    _adapter,
    _collect,
    _no_deploys,
    _settings,
    _thread,
)
from tests.unit.test_board_parked import _row, _sync
from tests.unit.test_github_dispatch import _called_op_names, _make_mcp

#: The real seam, bound before tests/unit/conftest.py's autouse stub runs.
_REAL_LOOP_MERGE_OVERVIEW = board._loop_merge_overview

OWNER = "SpirrowGames"


# --- D1 --------------------------------------------------------------------


def test_main_is_human_merge_even_when_env_omits_it(monkeypatch):
    monkeypatch.setenv(_PROTECTED_BASE_ENV, "develop")
    assert human_merge_bases() == frozenset({"develop", "main"})

    snap = PrSnapshot(
        owner=OWNER, repo="r", number=1, title="t", html_url="u", head_sha="abc",
        updated_at="2026-09-02T00:00:00Z", artifact_approved=True,
        head_ref="feature/x", base_ref="main", head_in_base_repo=True,
    )
    approved, loop_merge = prs.split_approved([snap])
    assert approved == {(OWNER, "r", 1)}
    assert loop_merge == set()


def test_env_can_still_add_bases(monkeypatch):
    monkeypatch.setenv(_PROTECTED_BASE_ENV, "release")
    assert human_merge_bases() == frozenset({"release", "main"})


async def test_dispatcher_refuses_main_when_env_omits_it(monkeypatch):
    monkeypatch.setenv(_IMPLEMENTER_PAT_ENV, "impl")
    monkeypatch.setenv(_PROTECTED_BASE_ENV, "develop")
    mock = _make_mcp(base_ref="main")
    monkeypatch.setattr(github_dispatch, "_mcp_call", mock)

    res = await _execute_operation(
        "merge_pull_request", {"owner": "o", "repo": "r", "pullNumber": 1}
    )

    assert res["blocked_by"] == "policy"
    assert res["base_ref"] == "main"
    assert "merge_pull_request" not in _called_op_names(mock)


# --- D2 --------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(repo: str, number: int, *, hours_ago: float, draft: bool = False) -> prs.PrRow:
    return prs.PrRow(
        owner=OWNER,
        repo=repo,
        number=number,
        title=f"{repo} change {number}",
        html_url=f"https://github.com/{OWNER}/{repo}/pull/{number}",
        author="a",
        created_at=_iso(NOW - timedelta(hours=hours_ago)),
        updated_at=_iso(NOW - timedelta(hours=hours_ago)),
        draft=draft,
    )


def _overview(rows: list[prs.PrRow], loop_merge: set | None = None) -> prs.Overview:
    merge_keys = {r.key for r in rows} if loop_merge is None else loop_merge
    return prs.Overview(
        checked_at=NOW,
        rows=rows,
        approved=set(),
        notices=[],
        develop={k: develop_prs.DevelopRead(k, "develop", dpc.Classification(dpc.KIND_MERGE),
                                 develop_prs.OWNERSHIP_OK)
                 for k in merge_keys},
    )


class _Reads:
    """``prs.read_overview`` stand-in: returns the queued overviews in turn."""

    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls = 0

    async def __call__(self, settings: Any) -> prs.Overview:
        self.calls += 1
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, BaseException):
            raise result
        return result


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t


@pytest.fixture
def real_overview(monkeypatch):
    """The inbox reads the PR page's own cache, from empty, on a fake clock."""
    monkeypatch.setattr(board, "_loop_merge_overview", _REAL_LOOP_MERGE_OVERVIEW)
    monkeypatch.setattr(prs, "_CACHE", None)
    clock = _Clock()
    monkeypatch.setattr(prs, "time", clock)
    return clock


def _stuck(context) -> list[board.Card]:
    return [c for c in context["items"] if c.kind == board.KIND_LOOP_MERGE_STUCK]


async def test_card_appears_from_inbox_alone_with_an_empty_pr_cache(
    temp_db_path, monkeypatch, real_overview
):
    _no_deploys(monkeypatch)
    reads = _Reads(_overview([_pr("spirrow-lexora", 134, hours_ago=61)]))
    monkeypatch.setattr(prs, "read_overview", reads)

    context = await _collect(_adapter(), _settings(temp_db_path, prs_stale_hours=24))

    assert reads.calls == 1  # nobody opened /dashboard/prs; the inbox read it
    (card,) = _stuck(context)
    assert card.key == "loop_merge_stuck:SpirrowGames/spirrow-lexora#134"
    assert card.href == "https://github.com/SpirrowGames/spirrow-lexora/pull/134"
    assert card.inbox_type == board.INBOX_HUMAN_TASK
    assert card.kind_label == "ループ merge 停滞"
    assert card.note == prs.LOOP_MERGE_STUCK_REASON
    assert card.detail == "1日以上ループが merge していません"
    assert card.since == NOW - timedelta(hours=61)
    assert board.LOOP_MERGE_UNREAD_NOTICE not in context["notices"]


async def test_no_card_inside_the_threshold_or_for_a_draft(
    temp_db_path, monkeypatch, real_overview
):
    _no_deploys(monkeypatch)
    rows = [
        _pr("spirrow-cognilens", 8, hours_ago=13),
        _pr("spirrow-cognilens", 9, hours_ago=50, draft=True),
    ]
    monkeypatch.setattr(prs, "read_overview", _Reads(_overview(rows)))

    context = await _collect(_adapter(), _settings(temp_db_path, prs_stale_hours=24))

    assert _stuck(context) == []


async def test_an_approved_pr_outside_loop_merge_gets_no_card(
    temp_db_path, monkeypatch, real_overview
):
    # Only loop_merge rows: a PR into main (approved) or an unapproved one is
    # not the loop's merge, however old.
    _no_deploys(monkeypatch)
    rows = [_pr("r", 1, hours_ago=100)]
    monkeypatch.setattr(prs, "read_overview", _Reads(_overview(rows, loop_merge=set())))

    context = await _collect(_adapter(), _settings(temp_db_path, prs_stale_hours=24))

    assert _stuck(context) == []


async def test_expired_cache_is_reread_and_a_merged_pr_takes_its_card_away(
    temp_db_path, monkeypatch, real_overview
):
    _no_deploys(monkeypatch)
    stuck = _overview([_pr("spirrow-lexora", 134, hours_ago=61)])
    merged = _overview([])  # merged / closed: gone from the open search
    reads = _Reads(stuck, merged)
    monkeypatch.setattr(prs, "read_overview", reads)
    settings = _settings(temp_db_path, prs_stale_hours=24, prs_refresh_seconds=300)

    first = await _collect(_adapter(), settings)
    assert len(_stuck(first)) == 1

    real_overview.t += 299  # inside the window: the cache answers
    second = await _collect(_adapter(), settings)
    assert reads.calls == 1
    assert len(_stuck(second)) == 1

    real_overview.t += 2  # past the window: read again
    third = await _collect(_adapter(), settings)
    assert reads.calls == 2
    assert _stuck(third) == []
    done = {d.key: d for d in third["done"]}
    assert "ループ merge 待ちから外れました" in (
        done["loop_merge_stuck:SpirrowGames/spirrow-lexora#134"].reason
    )


async def test_unreadable_pr_list_says_so_and_shows_no_card(
    temp_db_path, monkeypatch, real_overview
):
    _no_deploys(monkeypatch)
    reads = _Reads(prs._SearchFailedError(["GitHub の PR 検索に失敗しました (boom)"]))
    monkeypatch.setattr(prs, "read_overview", reads)

    context = await _collect(_adapter(), _settings(temp_db_path))

    assert _stuck(context) == []
    assert board.LOOP_MERGE_UNREAD_NOTICE in context["notices"]


async def test_failed_refresh_does_not_move_a_stuck_card_to_done(
    temp_db_path, monkeypatch, real_overview
):
    """success -> failed refresh -> recovery (PR-gate round 1 on #165).

    A failed read proves nothing about the PR, so the card neither stays
    active nor appears as done with a "left merge waiting" reason. Once a
    read succeeds again the real state decides: still stuck brings the
    card back; merged moves it to done.
    """
    _no_deploys(monkeypatch)
    key = "loop_merge_stuck:SpirrowGames/spirrow-lexora#134"
    stuck = _overview([_pr("spirrow-lexora", 134, hours_ago=61)])
    failed = prs._SearchFailedError(["GitHub の PR 検索に失敗しました (boom)"])
    merged = _overview([])
    reads = _Reads(stuck, failed, stuck, failed, merged)
    monkeypatch.setattr(prs, "read_overview", reads)
    settings = _settings(temp_db_path, prs_stale_hours=24, prs_refresh_seconds=300)

    first = await _collect(_adapter(), settings)
    assert [c.key for c in _stuck(first)] == [key]

    real_overview.t += 301
    second = await _collect(_adapter(), settings)
    assert _stuck(second) == []
    assert board.LOOP_MERGE_UNREAD_NOTICE in second["notices"]
    assert key not in {d.key for d in second["done"]}

    # recovery, still stuck: the card is back and not in done
    real_overview.t += 301
    third = await _collect(_adapter(), settings)
    assert [c.key for c in _stuck(third)] == [key]
    assert key not in {d.key for d in third["done"]}

    # another failure, then recovery with the PR merged: now it is done
    real_overview.t += 301
    fourth = await _collect(_adapter(), settings)
    assert key not in {d.key for d in fourth["done"]}
    real_overview.t += 301
    fifth = await _collect(_adapter(), settings)
    assert reads.calls == 5
    assert _stuck(fifth) == []
    done = {d.key: d for d in fifth["done"]}
    assert "ループ merge 待ちから外れました" in done[key].reason


async def test_card_links_the_thread_that_names_the_pr(
    temp_db_path, monkeypatch, real_overview
):
    _no_deploys(monkeypatch)
    monkeypatch.setattr(
        prs, "read_overview",
        _Reads(_overview([_pr("spirrow-cognilens", 8, hours_ago=30)])),
    )
    await _sync(temp_db_path, "spirrow-cognilens", [_row("T-wiki", head="msg-018")])
    thread = _thread(
        "T-wiki", last_msg_id="msg-018",
        title="gate SpirrowGames/spirrow-cognilens#8",
    )
    adapter = _adapter(threads={"spirrow-cognilens": [thread]})

    context = await _collect(adapter, _settings(temp_db_path, prs_stale_hours=24))

    (card,) = _stuck(context)
    assert card.project == "spirrow-cognilens"
    assert card.thread_id == "T-wiki"
    assert [link.label for link in card.links] == ["GitHub PR #8", "chatroom スレッド"]


def test_pr_page_shows_the_same_reason_on_the_stuck_row(monkeypatch):
    overview = _overview(
        [_pr("spirrow-lexora", 134, hours_ago=61), _pr("spirrow-cognilens", 8, hours_ago=2)]
    )

    async def fake_get(settings):
        return overview, []

    monkeypatch.setattr(prs, "get_overview", fake_get)
    monkeypatch.setattr(prs, "datetime", _FrozenPrsClock)
    monkeypatch.setattr(prs, "get_settings", lambda: _settings(":memory:", prs_stale_hours=24))
    app = FastAPI()
    app.include_router(prs.router)

    html = TestClient(app).get("/dashboard/prs/_tables").text

    assert html.count("要調査") == 1
    assert html.count(prs.LOOP_MERGE_STUCK_REASON) == 1


class _FrozenPrsClock(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


# --- D3 --------------------------------------------------------------------


async def test_merge_wait_card_leaves_once_the_thread_moves_past_the_parked_head(
    temp_db_path, monkeypatch
):
    # cognilens T-llm-wiki-integrate-page, read 2026-12-09: parked at the
    # gate's msg-018 (MERGE-WAIT), then msg-019 (pr-event-relay: merged) and
    # msg-020 (STOP: done); status awaiting_reply, so not closed.
    _no_deploys(monkeypatch)
    await _sync(
        temp_db_path, "spirrow-cognilens",
        [_row("T-llm-wiki-integrate-page", head="msg-018", lane="merge_wait")],
    )
    key = "decision:spirrow-cognilens:T-llm-wiki-integrate-page"

    parked = _adapter(threads={"spirrow-cognilens": [
        _thread("T-llm-wiki-integrate-page", last_msg_id="msg-018", status="awaiting_reply")
    ]})
    before = await _collect(parked, _settings(temp_db_path))
    assert [c.inbox_type for c in before["items"] if c.key == key] == ["merge_wait"]

    moved = _adapter(threads={"spirrow-cognilens": [
        _thread("T-llm-wiki-integrate-page", last_msg_id="msg-020", status="awaiting_reply")
    ]})
    after = await _collect(moved, _settings(temp_db_path))
    assert key not in {c.key for c in after["items"]}
