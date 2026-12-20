"""PR 一覧 (``/dashboard/prs``): what is sitting open across the org.

Two tables, each row linking to the PR on GitHub:

- **マージ待ち** — the next action is a human clicking merge. The PR is
  neither conflicting nor a draft, and at least one of these holds:

  - *gate 済*: the independent naysayer's APPROVE stands at the current
    head **and** the base is a protected branch
    (``GITHUB_PROTECTED_BASE_BRANCHES``, default ``main``) or unknown —
    see "gate 済 into an unprotected base" below;
  - *release*: its head is a release branch (``prs_release_heads``) of
    the same repository, e.g. ``develop`` → ``main``;
  - *依頼*: it is assigned to a login in ``prs_merge_assignees``.
- **停滞** — no update for ``prs_stale_hours``. Drafts included: a draft
  nobody touched is still a thing somebody forgot.

How this differs from the board's マージ lane
---------------------------------------------

The board asks "what is waiting for me right now" and reads a fixed
allowlist of repos, because every card there costs a chatroom ledger
lookup. This page asks "what is sitting open", which is a question about
the whole org — a PR in a repo nobody put on a list is exactly the one
that gets forgotten (measured 2026-09-29: two 17-day-old PRs in
``UeRestartCommand*`` that no Magickit surface showed).

So the live set comes from **one search** (``org:<org> is:pr is:open``),
not a per-repo list. The search payload already carries created/updated
times and the draft flag, which is everything the 停滞 table needs.

The gate 済 judgement is **not reimplemented**: it calls
:func:`magickit.core.pr_watch.collect_pr_snapshots` on the repos the
search found, the same function the board uses. Two implementations of
"approved at head" would drift, and a PR would show 済 here and 未 there.
It runs on its own :class:`~magickit.core.pr_watch.PrWatchState`: that
function prunes its caches down to the repos it was just given, so
sharing the board's state would have each caller evict the other's
entries every cycle.

PRs the gate does not cover
---------------------------

The first version listed gate 済 only, which left out every PR that was
never going to get a gate verdict. Measured 2026-09-30: of 44
``develop`` → ``main`` release PRs merged since 2026-08-25 (playproof /
voxelworld / lexora), 35 had no APPROVE from the gate. Their content had
been gated PR by PR on the way into ``develop``. Each one waited for a
human merge and the page showed none of them.

Two signals, both read from payloads the page already fetches, so they
cost no extra API call:

- **release** — the head branch is in ``prs_release_heads`` and lives in
  the base repository (a fork's ``develop`` is somebody else's branch).
  The branch names ride on the ``pr_watch`` snapshot, from the
  ``list_pull_requests`` payload.
- **依頼** — an assignee in ``prs_merge_assignees``, from the search
  payload. This is how a PR outside any gate says "a human should merge
  this".

Why assignee and not a review request: repos under the ``humans``
ruleset request that team's review on every PR the moment it opens, and
``review-requested:<login>`` matches team requests too. Measured
2026-09-30: it matched mindwire #359 while the gate's verdict on that
head was CHANGES_REQUESTED. A mark that every PR carries is not a
request. Nothing assigns a PR on its own.

Neither signal says the gate passed. The row names its reason so that
"listed because somebody asked" is never read as "gate 済".

gate 済 into an unprotected base
--------------------------------

An APPROVE on a PR into ``develop`` is not a human's merge click: the
loop merges into unprotected bases itself. Listing it as gate 済 put
SpirrowGames/Spirrow-VoxelWorld#359 (base ``develop``) on the human's
merge list (2026-10-28). So gate 済 is given only when the base is in
:func:`magickit.mcp.github_dispatch.human_merge_bases` — the same
set the dispatcher refuses AI merges into, so "the AI may not merge
this" and "a human merges this" cannot disagree. An unknown base is
fail-closed into gate 済: the dispatcher refuses to merge it too, so it
stays a human's job.

Every open, non-draft PR into a known, unprotected base is read again and
classified by :mod:`magickit.core.develop_pr_classify` (thread
``T-pr-page-splits-loop-and-ownerless-waits``; reads in
:mod:`magickit.web.develop_prs`): who owns it (``mindwire pr-ownership``),
the gate's verdict identified by review id, GitHub's rollup and
mergeability at the current head. All kinds but "owned" are listed in one
*保護されていない base 宛ての PR の要対応* alert above the tables. An approval
from anyone counted as "the loop's merge" before; it no longer does.

``loop_merge`` is now the ``merge`` kind only, so the ループ merge 停滞
card (``prs_stale_hours``, 要調査) states its fixed reason only where it
holds. In stage 1 no gate review can be identified (the gate's ledger
records no review id yet), so ``merge`` and ``changes`` are not reached
and the card does not appear; stage 2 is tracked on the same thread.

Cost is bounded by caching the whole result for ``prs_refresh_seconds``.
The page polls more often than that; a poll inside the window re-renders
the cached result, so ages keep moving without spending API calls.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from magickit.config import Settings, get_settings
from magickit.core import develop_pr_classify, pr_watch
# The dispatcher's protected set, read here so "what the AI cannot merge"
# and "what a human must merge" are one fact (module docstring). Imported
# at module level so the web -> mcp dependency is visible; github_dispatch
# imports nothing from magickit.web, so there is no cycle.
from magickit.mcp.github_dispatch import human_merge_bases
from magickit.utils.logging import get_logger
from magickit.web import develop_prs
from magickit.web.deps import parse_ts, templates

logger = get_logger(__name__)

router = APIRouter()

_NO_STORE = "no-store"

#: Search pages read per refresh. 100 per page is GitHub's maximum; three
#: pages is far above today's live set (8 PRs outside the excluded repo).
#: Hitting the ceiling is reported, not truncated silently.
_MAX_SEARCH_PAGES = 3
_SEARCH_PER_PAGE = 100

_REPO_API_PREFIX = "https://api.github.com/repos/"

#: The page's own watcher state (see module docstring for why not the
#: board's).
_WATCH_STATE = pr_watch.PrWatchState()

#: ``(monotonic fetched_at, overview)`` of the last successful read.
_CACHE: tuple[float, Overview] | None = None
_LOCK = asyncio.Lock()


@dataclass(frozen=True)
class PrRow:
    """One open PR as the search returned it."""

    owner: str
    repo: str
    number: int
    title: str
    html_url: str
    author: str
    created_at: str
    updated_at: str
    draft: bool
    assignees: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.owner, self.repo, self.number)


@dataclass(frozen=True)
class MergeReason:
    """One reason a row is in マージ待ち. ``kind`` is the CSS hook."""

    kind: str
    label: str


@dataclass
class Overview:
    """Everything one GitHub read produced. Rendered as-is."""

    checked_at: datetime
    rows: list[PrRow]
    approved: set[tuple[str, str, int]]
    notices: list[str]
    #: Every PR ``pr_watch`` returned, approved or not: neither a draft
    #: nor conflicting. An assignee only counts inside this set.
    mergeable: set[tuple[str, str, int]] = field(default_factory=set)
    #: Release PRs among ``mergeable``, with their ``head → base`` text.
    release: dict[tuple[str, str, int], str] = field(default_factory=dict)
    #: Every non-draft PR into a known, unprotected base, classified.
    develop: dict[tuple[str, str, int], develop_prs.DevelopRead] = field(default_factory=dict)
    #: PRs whose base could not be read, so whether they belong in
    #: ``develop`` is unknown. Counted in a notice, never guessed.
    develop_base_unread: int = 0

    @property
    def loop_merge(self) -> set[tuple[str, str, int]]:
        """PRs into a known, unprotected base classified ``merge`` by
        :mod:`magickit.core.develop_pr_classify` (gate APPROVE identified by
        review id, rollup SUCCESS, clean, no owner). Derived from
        ``develop``, so the list and the stuck card share one source.
        Empty in stage 1: no gate review can be identified yet."""
        return {
            k for k, v in self.develop.items()
            if v.classification.kind == develop_pr_classify.KIND_MERGE
        }


@dataclass(frozen=True)
class LoopMergeItem:
    """One row of the ループの merge 待ち alert (view-only).

    ``stale`` is judged in :func:`build_context` with the 停滞 table's own
    cutoff, so the template only reads it. Kept off :class:`PrRow` on
    purpose: a row is what the search returned, and the gate state is
    not part of that.
    """

    row: PrRow
    stale: bool

    @property
    def stuck_reason(self) -> str:
        """Why the loop has not merged it, as far as the read can say."""
        return LOOP_MERGE_STUCK_REASON


@dataclass(frozen=True)
class DevelopItem:
    """One row of the 保護されていない base 宛ての PR の要対応 list (view-only)."""

    row: PrRow
    base: str
    classification: develop_pr_classify.Classification
    stale: bool

    @property
    def stuck_reason(self) -> str:
        return LOOP_MERGE_STUCK_REASON


#: Shown per row kind in the list. ``owned`` never reaches the list.
DEVELOP_KIND_LABELS = {
    develop_pr_classify.KIND_HOLD: "hold",
    develop_pr_classify.KIND_HANDED: "人に引き渡し済み",
    develop_pr_classify.KIND_CONFLICT: "conflict",
    develop_pr_classify.KIND_CHANGES: "changes",
    develop_pr_classify.KIND_MERGE: "merge",
}


#: The 要調査 line's reason, shared by ``/dashboard/prs`` and the inbox's
#: ループ merge 停滞 card (:mod:`magickit.web.board`).
#:
#: It names no cause because the read has none to name. The two causes it
#: could state from a snapshot never reach ``loop_merge``: a push after the
#: gate makes the approval stale (``artifact_approved`` is judged at the
#: current head — ``tests/unit/test_pr_watch.py::
#: test_approve_at_earlier_head_does_not_count``), and a conflicting PR is
#: no snapshot at all (``tests/unit/test_pr_watch.py::
#: test_conflicting_pr_is_dropped_and_counted_in_a_notice``). What is left
#: is "approved, open, mergeable, and not merged", and the reason for that
#: is being investigated in mindwire, not guessed here.
LOOP_MERGE_STUCK_REASON = (
    "理由不明 — gate は現在の head を承認済みで conflict もありません。"
    "spirrow-mindwire/T-enforce-develop-branch-flow-all-repos の項目 4 で調査中"
)


def excluded_repo_names(org: str, entries: list[str]) -> list[str]:
    """Normalise ``prs_exclude_repos`` to bare repo names inside ``org``.

    ``owner/repo`` for another owner cannot be excluded from an ``org:``
    search (it was never in it), so it is dropped with a warning rather
    than turned into a qualifier that silently does nothing.
    """
    names: list[str] = []
    for raw in entries:
        text = str(raw or "").strip()
        if not text:
            continue
        owner, sep, repo = text.rpartition("/")
        if sep and owner.lower() != org.lower():
            logger.warning("prs: exclude entry outside org ignored", entry=raw, org=org)
            continue
        if repo and repo not in names:
            names.append(repo)
    return names


def build_query(org: str, excluded: list[str]) -> str:
    """The one search that defines the page's live set."""
    parts = [f"org:{org}", "is:pr", "is:open"]
    parts.extend(f"-repo:{org}/{name}" for name in excluded)
    return " ".join(parts)


async def _search_page(query: str, page: int) -> Any:
    """One ``search_pull_requests`` round trip; the decoded payload or None."""
    from magickit.mcp.github_dispatch import _mcp_call, _resolve_pat  # noqa: PLC0415

    pat = _resolve_pat("GITHUB_MCP_PAT_IMPLEMENTER")
    result = await _mcp_call(
        "tools/call",
        {
            "name": "search_pull_requests",
            "arguments": {
                "query": query,
                "perPage": _SEARCH_PER_PAGE,
                "page": page,
                "sort": "updated",
                "order": "asc",
            },
        },
        pat,
    )
    return pr_watch._first_json_payload(result)


def _row_from_item(item: dict[str, Any]) -> PrRow | None:
    repo_url = str(item.get("repository_url") or "")
    if not repo_url.startswith(_REPO_API_PREFIX):
        return None
    owner, _, repo = repo_url[len(_REPO_API_PREFIX):].partition("/")
    number = item.get("number")
    if not owner or not repo or not isinstance(number, int):
        return None
    user = item.get("user") if isinstance(item.get("user"), dict) else {}
    assignees = item.get("assignees") if isinstance(item.get("assignees"), list) else []
    return PrRow(
        owner=owner,
        repo=repo,
        number=number,
        title=str(item.get("title") or ""),
        html_url=str(item.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{number}"),
        author=str(user.get("login") or ""),
        created_at=str(item.get("created_at") or ""),
        updated_at=str(item.get("updated_at") or ""),
        draft=item.get("draft") is True,
        assignees=tuple(
            a["login"]
            for a in assignees
            if isinstance(a, dict) and isinstance(a.get("login"), str) and a["login"]
        ),
    )


async def search_open_prs(
    query: str, *, search_page: Any = None
) -> tuple[list[PrRow] | None, list[str]]:
    """Every open PR matching ``query``, or ``None`` when GitHub could not be read.

    ``None`` and ``[]`` are different answers and the page says different
    things for them: "no open PRs" versus "could not ask". A payload that is
    not a search result (an error envelope such as ``{"message": ...}``)
    counts as could-not-ask, for the same reason as
    :func:`magickit.core.pr_watch._fetch_open_prs`.
    """
    search_page = search_page or _search_page
    rows: list[PrRow] = []
    notices: list[str] = []
    total = 0
    for page in range(1, _MAX_SEARCH_PAGES + 1):
        try:
            payload = await search_page(query, page)
        except Exception as exc:  # noqa: BLE001 - 読めなかったと言う
            logger.warning("prs: search failed", query=query, page=page, err=str(exc))
            return None, [f"GitHub の PR 検索に失敗しました ({exc})"]
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            detail = payload.get("message") if isinstance(payload, dict) else None
            logger.warning("prs: search unrecognized payload", query=query, page=page)
            return None, [
                "GitHub の PR 検索が結果を返しませんでした"
                + (f" ({detail})" if detail else "")
            ]
        total = int(payload.get("total_count") or 0)
        rows.extend(r for r in (_row_from_item(i) for i in items if isinstance(i, dict)) if r)
        if len(items) < _SEARCH_PER_PAGE or len(rows) >= total:
            break
    if payload.get("incomplete_results") is True:
        notices.append("GitHub の検索がタイムアウトし、結果が欠けている可能性があります")
    if total > len(rows):
        notices.append(
            f"open な PR {total} 件のうち {len(rows)} 件だけを表示しています"
            f"（検索の上限 {_MAX_SEARCH_PAGES * _SEARCH_PER_PAGE} 件）"
        )
    return rows, notices


def release_prs(
    snapshots: list[pr_watch.PrSnapshot], release_heads: list[str]
) -> dict[tuple[str, str, int], str]:
    """The snapshots whose head is a release branch of the base repository.

    Branch names match exactly (git refs are case-sensitive). A snapshot
    that does not say where its head lives is not a match.
    """
    heads = {str(h or "").strip() for h in release_heads} - {""}
    return {
        pr_watch.pr_key(s): f"{s.head_ref} → {s.base_ref or '?'}"
        for s in snapshots
        if s.head_in_base_repo and s.head_ref in heads
    }


def split_approved(
    snapshots: list[pr_watch.PrSnapshot],
) -> tuple[set[tuple[str, str, int]], set[tuple[str, str, int]]]:
    """``(approved, loop_merge)``: approved PRs split by who merges them.

    ``approved`` (gate 済, a human's click): the base is protected, or the
    snapshot does not say what it is — fail-closed, because the
    dispatcher refuses to merge an unknown base too. ``loop_merge``: the
    base is known and unprotected, so the loop merges it. The protected
    set is the dispatcher's own (see module docstring).
    """
    protected = human_merge_bases()
    approved: set[tuple[str, str, int]] = set()
    loop_merge: set[tuple[str, str, int]] = set()
    for s in snapshots:
        if not s.artifact_approved:
            continue
        if s.base_ref and s.base_ref not in protected:
            loop_merge.add(pr_watch.pr_key(s))
        else:
            approved.add(pr_watch.pr_key(s))
    return approved, loop_merge


class _SearchFailedError(Exception):
    """The search itself failed: there is no live set to show."""

    def __init__(self, notices: list[str]) -> None:
        super().__init__("; ".join(notices))
        self.notices = notices


async def read_overview(
    settings: Settings,
    *,
    search_page: Any = None,
    collect_snapshots: Any = None,
    state: pr_watch.PrWatchState | None = None,
    develop_reads: Any = None,
) -> Overview:
    """One full GitHub read.

    Raises :class:`_SearchFailedError` when the search itself failed. An
    ``Overview`` with no rows would render as "0 件", which is the one
    thing a failed read must not say.

    A failure of the gate judgement alone does not fail the read: the
    停滞 table needs only the search, so it is still shown, with a notice
    that the マージ待ち table is unknown rather than empty.
    """
    excluded = excluded_repo_names(settings.prs_org, settings.prs_exclude_repos)
    rows, notices = await search_open_prs(
        build_query(settings.prs_org, excluded), search_page=search_page
    )
    if rows is None:
        raise _SearchFailedError(notices)

    repos = sorted({(r.owner, r.repo) for r in rows if not r.draft})
    approved: set[tuple[str, str, int]] = set()
    mergeable: set[tuple[str, str, int]] = set()
    release: dict[tuple[str, str, int], str] = {}
    if repos:
        collect_snapshots = collect_snapshots or pr_watch.collect_pr_snapshots
        try:
            snapshots, watch_notices, _failed = await collect_snapshots(
                repos, state or _WATCH_STATE
            )
        except Exception as exc:  # noqa: BLE001 - 停滞の表は出す
            logger.warning("prs: pr_watch failed", err=str(exc))
            notices.append(f"gate の判定を読めません。マージ待ちの表は空ではなく不明です ({exc})")
        else:
            notices.extend(watch_notices)
            # split_approved's loop_merge is "anyone's APPROVE at head", the
            # judgement this list replaces (T-pr-page-splits-loop-and-
            # ownerless-waits); only its protected half is kept.
            approved, _any_approve = split_approved(snapshots)
            mergeable = {pr_watch.pr_key(s) for s in snapshots}
            release = release_prs(snapshots, settings.prs_release_heads)
            capped = sum(1 for s in snapshots if s.rate_capped and not s.artifact_approved)
            if capped:
                notices.append(
                    f"{capped} 件は rate-cap で review を読み直せていません"
                    "（gate 済でもマージ待ちに載っていない可能性があります）"
                )

    develop: dict[tuple[str, str, int], develop_prs.DevelopRead] = {}
    base_unread = 0
    targets = [(r.owner, r.repo, r.number, r.created_at) for r in rows if not r.draft]
    if targets:
        develop_reads = develop_reads or _default_develop_reads
        try:
            items, base_unread = await develop_reads(targets, settings)
        except Exception as exc:  # noqa: BLE001 - 他の表は出す
            logger.warning("prs: develop reads failed", err=str(exc))
            notices.append(f"保護されていない base 宛ての PR を読めません ({exc})")
        else:
            develop = {i.key: i for i in items}
            notices.extend(ownership_notices(items))
        if base_unread:
            notices.append(
                f"{base_unread} 件は PR を読めず、保護されていない base 宛てかどうか判定できません"
            )
    return Overview(
        checked_at=datetime.now(timezone.utc),
        rows=rows,
        approved=approved,
        notices=notices,
        mergeable=mergeable,
        release=release,
        develop=develop,
        develop_base_unread=base_unread,
    )


def ownership_notices(items: list[develop_prs.DevelopRead]) -> list[str]:
    """One page-top line per ownership state that holds rows, else none.

    T-pr-page-ownership-command-not-wired stage A (Bohr msg-3443): "未設定"
    and "読み取りに失敗" are told apart, so sixteen rows all reading
    読み取り失敗 for one shared cause show that cause once. The rows' own
    reasons are unchanged (fail-closed). Pinned by
    ``tests/unit/test_prs_page.py::test_ownership_notice_*``.
    """
    unconfigured = sum(1 for i in items if i.ownership == develop_prs.OWNERSHIP_UNCONFIGURED)
    failed = sum(1 for i in items if i.ownership == develop_prs.OWNERSHIP_FAILED)
    out: list[str] = []
    if unconfigured:
        out.append(
            "ownership の読み取り経路が未設定です（prs.ownership_command / "
            f"prs.ownership_projects）。{unconfigured} 件は hold（読み取り失敗）です"
        )
    if failed:
        out.append(
            f"ownership の読み取りに失敗しました（設定済みの pr-ownership コマンド）。"
            f"{failed} 件は hold（読み取り失敗）です"
        )
    return out


async def _default_develop_reads(
    targets: list[tuple[str, str, int, str]], settings: Settings
) -> tuple[list[develop_prs.DevelopRead], int]:
    """The real reads (:mod:`magickit.web.develop_prs`); tests replace this."""
    from magickit.adapters.chatroom import ChatroomAdapter  # noqa: PLC0415

    adapter = ChatroomAdapter(base_url=settings.conclair_url, timeout=settings.conclair_timeout)
    try:
        readers = develop_prs.default_readers(
            adapter, settings.prs_ownership_command, settings.prs_ownership_projects
        )
        return await develop_prs.read_all(
            targets, readers=readers, protected=human_merge_bases()
        )
    finally:
        await adapter.close()


async def get_overview(settings: Settings) -> tuple[Overview | None, list[str]]:
    """The cached read, refreshed at most every ``prs_refresh_seconds``.

    A failed read is not cached: the next poll retries, which costs one
    search call a minute while GitHub is down — cheaper than showing a
    stale failure for five minutes after it recovers.
    """
    global _CACHE
    async with _LOCK:
        now = time.monotonic()
        if _CACHE is not None and now - _CACHE[0] < settings.prs_refresh_seconds:
            return _CACHE[1], []
        try:
            overview = await read_overview(settings)
        except _SearchFailedError as exc:
            return None, exc.notices
        _CACHE = (now, overview)
        return overview, []


def merge_reasons(
    row: PrRow, overview: Overview, merge_assignees: set[str]
) -> list[MergeReason]:
    """Every reason ``row`` is waiting for a merge click. Empty = it is not.

    gate 済 reads ``overview.approved`` only, which holds approved PRs
    whose base is a human's merge (``GITHUB_PROTECTED_BASE_BRANCHES``, plus
    ``main`` whatever the variable says) or unknown. An approved PR into ``develop`` is the loop's
    merge (``overview.loop_merge``) and gets no gate 済 here.

    ``merge_assignees`` is lower-cased: GitHub logins are
    case-insensitive.
    """
    reasons: list[MergeReason] = []
    if row.key in overview.approved:
        reasons.append(MergeReason("gate", "gate 済"))
    if row.key in overview.release:
        reasons.append(MergeReason("release", f"release {overview.release[row.key]}"))
    if row.key in overview.mergeable:
        asked = [a for a in row.assignees if a.lower() in merge_assignees]
        if asked:
            reasons.append(MergeReason("asked", "依頼 → " + ", ".join(asked)))
    return reasons


#: 「止まっている」の表で注意の色にする日数 (最終更新からの経過)。表示だけの区切り。
LONG_STALE_DAYS = 7


def build_context(
    overview: Overview | None,
    failure_notices: list[str],
    settings: Settings,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Split the read into the two tables. Pure — tests call it directly."""
    now = now or datetime.now(timezone.utc)
    excluded = excluded_repo_names(settings.prs_org, settings.prs_exclude_repos)
    base: dict[str, Any] = {
        "org": settings.prs_org,
        "excluded": excluded,
        "stale_hours": settings.prs_stale_hours,
        "stale_label": _hours_label(settings.prs_stale_hours),
        "long_stale_days": LONG_STALE_DAYS,
        # The protected bases as configured (GITHUB_PROTECTED_BASE_BRANCHES),
        # so the loop-merge heading names the real set instead of assuming
        # the default ``main``.
        "protected_label": ", ".join(sorted(human_merge_bases())),
        "release_heads": [h for h in settings.prs_release_heads if str(h or "").strip()],
        "merge_assignees": [a for a in settings.prs_merge_assignees if str(a or "").strip()],
    }
    if overview is None:
        return {**base, "unavailable": True, "notices": failure_notices,
                "merge_ready": [], "merge_reasons": {}, "stale": [],
                "loop_merge": [], "develop": [], "total": 0,
                "checked_at": None}

    cutoff = now - timedelta(hours=settings.prs_stale_hours)
    assignees = {str(a or "").strip().lower() for a in settings.prs_merge_assignees} - {""}
    reasons = {
        r.key: found
        for r in overview.rows
        if (found := merge_reasons(r, overview, assignees))
    }
    merge_ready = sorted(
        (r for r in overview.rows if r.key in reasons),
        key=lambda r: r.updated_at,
    )
    stale = sorted(
        (
            r for r in overview.rows
            if (ts := parse_ts(r.updated_at)) is not None and ts <= cutoff
        ),
        key=lambda r: r.updated_at,
    )
    loop_merge = loop_merge_items(overview, cutoff)
    develop = develop_items(overview, cutoff)
    return {
        **base,
        "unavailable": False,
        "notices": overview.notices,
        "merge_ready": merge_ready,
        "merge_reasons": reasons,
        "stale": stale,
        "loop_merge": loop_merge,
        "develop": develop,
        "develop_labels": DEVELOP_KIND_LABELS,
        "total": len(overview.rows),
        "checked_at": overview.checked_at,
    }


def loop_merge_items(overview: Overview, cutoff: datetime) -> list[LoopMergeItem]:
    """The ループの merge 待ち rows, oldest first, ``stale`` judged at ``cutoff``.

    One function so the PR page's 要調査 and the inbox's ループ merge 停滞
    card (:func:`magickit.web.board._collect_loop_merge_stuck`) cannot
    disagree about which PR is stuck.
    """
    return [
        LoopMergeItem(
            row=r,
            stale=(ts := parse_ts(r.updated_at)) is not None and ts <= cutoff,
        )
        for r in sorted(
            # A draft is nobody's merge yet, the loop's included: listing
            # it would blame the loop ("要調査") for a PR it must not merge.
            (r for r in overview.rows if not r.draft and r.key in overview.loop_merge),
            key=lambda r: r.updated_at,
        )
    ]


def develop_items(overview: Overview, cutoff: datetime) -> list[DevelopItem]:
    """The 要対応 list: every classified PR except ``owned``, oldest first.

    Pinned by ``tests/unit/test_prs_page.py::
    test_develop_list_shows_every_kind_but_owned``.
    """
    out: list[DevelopItem] = []
    for r in sorted(overview.rows, key=lambda r: r.updated_at):
        got = overview.develop.get(r.key)
        if got is None or r.draft or got.classification.kind == develop_pr_classify.KIND_OWNED:
            continue
        ts = parse_ts(r.updated_at)
        out.append(DevelopItem(r, got.base, got.classification,
                               ts is not None and ts <= cutoff))
    return out


def _hours_label(hours: float) -> str:
    if hours >= 24 and hours % 24 == 0:
        return f"{int(hours // 24)}日"
    return f"{hours:g}時間"


# --- routes ----------------------------------------------------------------


@router.get("/dashboard/prs", response_class=HTMLResponse)
async def prs_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "prs.html",
        {
            "active_page": "prs",
            "stale_label": _hours_label(settings.prs_stale_hours),
        },
        headers={"Cache-Control": _NO_STORE},
    )


@router.get("/dashboard/prs/_tables", response_class=HTMLResponse)
async def prs_fragment(request: Request) -> HTMLResponse:
    settings = get_settings()
    overview, failure_notices = await get_overview(settings)
    return templates.TemplateResponse(
        request,
        "partials/prs_tables.html",
        build_context(overview, failure_notices, settings),
        headers={"Cache-Control": _NO_STORE},
    )
