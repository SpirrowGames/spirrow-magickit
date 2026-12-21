"""Reads behind the PR page's list of PRs into unprotected bases.

Thread ``spirrow-magickit/T-pr-page-splits-loop-and-ownerless-waits``. The
decision is pure and lives in :mod:`magickit.core.develop_pr_classify`;
this module does the I/O, one PR at a time, in the order the design fixed
(msg-2749 D2''):

1. ``pull_request_read(get)`` → base, head ``H``, ``mergeable_state``.
   A base that is unknown or protected (:func:`human_merge_bases`) ends
   the read: that PR is not on this list.
2. ``/reviews``.
3. ``statusCheckRollup`` of the PR's last commit (GitHub's own rollup,
   never recombined here — Obj-1-3).
4. The gate's ledger thread and its messages.
5. ``mindwire pr-ownership`` (:func:`run_ownership`).
6. ``pull_request_read(get)`` again → ``H'`` (Obj-2-2).

Every read is a :class:`~magickit.core.develop_pr_classify.Read`; nothing
is served from a cache, so a change on the same head is seen on the next
refresh (Obj-1-5). The whole list is cached with the page for
``prs_refresh_seconds``.

PRs are read four at a time (``asyncio.Semaphore(4)``). The only new
deadline is ``pr-ownership``'s 10 seconds per call. "About 30 seconds for
10 PRs" counts that CLI wait alone; GitHub and ledger reads, the second
head read and reaping come on top, and the refresh as a whole has no
bound of its own here (msg-2753, Obj-4-3).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from magickit.core import pr_watch
from magickit.core.develop_pr_classify import (
    Classification,
    GithubState,
    Ownership,
    Read,
    classify,
    gate_verdict_at_head,
    parse_ownership,
)
from magickit.mcp.pr_gate_ledger import PR_GATE_THREAD_OWNER
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: Per-call deadline for ``mindwire pr-ownership`` (msg-2751 D2''').
OWNERSHIP_TIMEOUT_SECONDS = 10.0
#: PRs read at once (msg-2749).
CONCURRENCY = 4

_SLUG = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")
_PROJECT = re.compile(r"^[\w.-]+$")
_LEDGER_OPEN_STATUSES = ("active", "awaiting_reply", "parked")
_LEDGER_CLOSED_STATUSES = ("resolved", "superseded")

_ROLLUP_QUERY = (
    "query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r)"
    "{pullRequest(number:$n){commits(last:1){nodes{commit"
    "{oid statusCheckRollup{state}}}}}}}"
)


# --- pr-ownership ---------------------------------------------------------


async def _reap(proc: Any) -> None:
    """Stop the child if it is still running, and wait for it.

    Only a child with no ``returncode`` is killed; a child that exits on
    its own between that check and ``kill()`` raises
    ``ProcessLookupError``, which is the race, not a failure. Pinned by
    ``tests/unit/test_develop_prs.py::test_ownership_normal_exit_is_not_killed``
    and ``::test_ownership_kill_race_is_tolerated``.
    """
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()


async def run_ownership(
    argv: Sequence[str],
    slug: str,
    projects: Sequence[str],
    *,
    timeout: float = OWNERSHIP_TIMEOUT_SECONDS,
    spawn: Callable[..., Awaitable[Any]] = asyncio.create_subprocess_exec,
) -> Read[Ownership]:
    """``<argv> --pr <slug> --projects <p1,p2>`` → its validated answer.

    No shell: ``argv`` is the configured command, the two arguments are
    appended after validation. Not started at all when the command or the
    project list is empty, or an argument does not validate. A non-zero
    exit, a timeout, or output that is not JSON is ``Read.failed()``; JSON
    that breaks #704's contract comes back as ``unread`` from
    :func:`parse_ownership`.

    A timeout fails this PR only. A cancellation from outside is not
    turned into a result: the child is reaped and the ``CancelledError``
    propagates. Pinned by ``tests/unit/test_develop_prs.py::
    test_ownership_timeout_reaps_and_fails`` and
    ``::test_ownership_cancel_reaps_and_propagates``.
    """
    if not argv or not projects or not _SLUG.match(slug):
        return Read.failed()
    if not all(_PROJECT.match(p) for p in projects):
        return Read.failed()
    try:
        proc = await spawn(
            *argv, "--pr", slug, "--projects", ",".join(projects),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except Exception as exc:  # noqa: BLE001 - not installed / not runnable
        logger.warning("develop_prs: pr-ownership did not start", err=str(exc))
        return Read.failed()
    try:
        try:
            out, _err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("develop_prs: pr-ownership timed out", pr=slug)
            return Read.failed()
    finally:
        await _reap(proc)
    if proc.returncode != 0:
        return Read.failed()
    try:
        payload = json.loads(out)
    except (ValueError, TypeError):
        return Read.failed()
    return Read.of(parse_ownership(payload))


# --- GitHub ---------------------------------------------------------------


async def _get_pr(owner: str, repo: str, number: int) -> dict[str, Any] | None:
    from magickit.mcp.github_dispatch import _mcp_call, _resolve_pat  # noqa: PLC0415

    try:
        result = await _mcp_call(
            "tools/call",
            {"name": "pull_request_read",
             "arguments": {"method": "get", "owner": owner, "repo": repo,
                           "pullNumber": number}},
            _resolve_pat("GITHUB_MCP_PAT_IMPLEMENTER"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("develop_prs: get failed", pr=f"{owner}/{repo}#{number}", err=str(exc))
        return None
    payload = pr_watch._first_json_payload(result)
    return payload if isinstance(payload, dict) and "head" in payload else None


async def _get_rollup(owner: str, repo: str, number: int) -> tuple[str, str | None] | None:
    """``(oid, statusCheckRollup.state or None)`` of the PR's last commit.

    github-mcp's toolsets carry no rollup, so this is one GraphQL call to
    ``api.github.com`` with the PAT magickit already hands github-mcp.
    """
    import httpx  # noqa: PLC0415
    from magickit.mcp.github_dispatch import _resolve_pat  # noqa: PLC0415

    try:
        token = _resolve_pat("GITHUB_MCP_PAT_IMPLEMENTER")
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                "https://api.github.com/graphql",
                headers={"Authorization": f"Bearer {token}"},
                json={"query": _ROLLUP_QUERY,
                      "variables": {"o": owner, "r": repo, "n": number}},
            )
        data = resp.json() if resp.status_code == 200 else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("develop_prs: rollup failed", pr=f"{owner}/{repo}#{number}", err=str(exc))
        return None
    return parse_rollup(data)


def parse_rollup(data: Any) -> tuple[str, str | None] | None:
    """The GraphQL answer → ``(oid, state)``; ``None`` when it is not one.

    A commit with no checks has ``statusCheckRollup: null``: that is a
    read (state ``None``, "CI が SUCCESS でない"), not a failure. The key
    being absent is a malformed answer, not that null: ``None`` (pinned by
    ``tests/unit/test_develop_prs.py::test_rollup_missing_key_is_not_explicit_null``).
    """
    try:
        if data.get("errors"):
            return None
        nodes = data["data"]["repository"]["pullRequest"]["commits"]["nodes"]
        commit = nodes[-1]["commit"]
        oid = commit["oid"]
        rollup = commit["statusCheckRollup"]
    except (AttributeError, KeyError, IndexError, TypeError):
        return None
    if not isinstance(oid, str) or not oid:
        return None
    if rollup is None:
        return oid, None
    state = rollup.get("state") if isinstance(rollup, dict) else None
    return (oid, state) if isinstance(state, str) else None


# --- ledger ---------------------------------------------------------------


def _is_error(result: Any) -> bool:
    return not isinstance(result, dict) or "error_type" in result


@dataclass(frozen=True)
class _PrRef:
    owner: str
    repo: str
    number: int
    created_at: str


class LedgerReader:
    """The gate ledger's messages for a PR; one listing per project per refresh.

    ``Read.of(None)`` only when absence is proven: not among the open
    ledgers (complete listing), and the closed listing's chronological
    fence or a full deep scan says it is not there. A listing that fails,
    or a scan that ends in ambiguity, is ``Read.failed()`` — never "no
    ledger" (Obj-3-4). Pinned by ``tests/unit/test_develop_prs.py::
    test_ledger_*``.
    """

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self._lists: dict[str, tuple[list[dict[str, Any]], dict[str, Any]] | None] = {}
        self._lock = asyncio.Lock()

    async def _listing(self, project: str) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        async with self._lock:
            if project in self._lists:
                return self._lists[project]
            got: tuple[list[dict[str, Any]], dict[str, Any]] | None = None
            try:
                opened = await self._adapter.list_threads(
                    project=project, owner=PR_GATE_THREAD_OWNER,
                    status_filter=list(_LEDGER_OPEN_STATUSES), limit=200,
                )
                closed = await self._adapter.list_threads(
                    project=project, owner=PR_GATE_THREAD_OWNER,
                    status_filter=list(_LEDGER_CLOSED_STATUSES),
                    limit=pr_watch._LIST_THREADS_PAGE_LIMIT, offset=0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("develop_prs: ledger listing failed", project=project, err=str(exc))
            else:
                items = opened.get("items") if not _is_error(opened) else None
                total = opened.get("total") if isinstance(opened, dict) else None
                # Complete only when every entry is a dict and an int
                # ``total`` equals the page length: a missing, malformed,
                # negative or contradictory total, or a malformed entry,
                # proves nothing (pinned by ``tests/unit/test_develop_prs.py::
                # test_ledger_open_listing_without_trustworthy_total_fails``
                # and ``::test_ledger_open_listing_inconsistent_fails``).
                complete = (
                    isinstance(items, list)
                    and all(isinstance(t, dict) for t in items)
                    and isinstance(total, int)
                    and not isinstance(total, bool)
                    and total == len(items)
                )
                closed_items = closed.get("items") if not _is_error(closed) else None
                if (
                    complete
                    and isinstance(closed_items, list)
                    and all(isinstance(t, dict) for t in closed_items)
                ):
                    got = (list(items), closed)
            self._lists[project] = got
            return got

    async def messages(self, pr: _PrRef) -> Read[list[dict[str, Any]] | None]:
        project = pr.repo.lower()
        listing = await self._listing(project)
        if listing is None:
            return Read.failed()
        opened, closed = listing
        closed_items = list(closed["items"])
        found = pr_watch.find_ledger_in_page(pr, opened) or pr_watch.find_ledger_in_page(
            pr, closed_items
        )
        if found is None:
            truncated = pr_watch.compute_was_truncated_per_pr([pr], closed)
            if not truncated.get(pr_watch.pr_key(pr), True):
                return Read.of(None)
            deep = await pr_watch.resolve_old_prs_by_deep_pagination(
                [pr], project, self._adapter.list_threads,
            )
            outcome = deep.get(pr_watch.pr_key(pr))
            if outcome is None or outcome.bounded_ambiguity:
                return Read.failed()
            if outcome.definitive_absence or outcome.found is None:
                return Read.of(None)
            found = outcome.found[1]
        thread_id = str(found.get("thread_id") or "")
        if not thread_id:
            return Read.failed()
        try:
            got = await self._adapter.get_thread(project=project, thread_id=thread_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("develop_prs: ledger read failed", thread=thread_id, err=str(exc))
            return Read.failed()
        msgs = got.get("messages") if not _is_error(got) else None
        if not isinstance(msgs, list):
            return Read.failed()
        return Read.of([m for m in msgs if isinstance(m, dict)])



# --- one PR -----------------------------------------------------------------


@dataclass(frozen=True)
class Readers:
    """The six reads, injectable for tests."""

    get_pr: Callable[[str, str, int], Awaitable[dict[str, Any] | None]]
    get_reviews: Callable[[str, str, int], Awaitable[list[dict[str, Any]] | None]]
    get_rollup: Callable[[str, str, int], Awaitable[tuple[str, str | None] | None]]
    ledger: Callable[[_PrRef], Awaitable[Read[list[dict[str, Any]] | None]]]
    ownership: Callable[[str], Awaitable[Read[Ownership]]]
    #: ``False`` when the ownership command or projects are unset: every
    #: listed PR is then a read failure, so the other reads are skipped
    #: (``tests/unit/test_develop_prs.py::test_unconfigured_ownership_skips_other_reads``).
    ownership_ready: bool = True


#: :attr:`DevelopRead.ownership` values (T-pr-page-ownership-command-not-wired,
#: stage A, Bohr msg-3443). ``unconfigured``: ``ownership_ready`` is false
#: (command or projects empty), so the command was never run. ``failed``: it
#: was configured and :func:`run_ownership` (or an injected reader) returned
#: ``Read.failed()`` -- any cause, the timeout included; the causes are not
#: repeated here (Einstein msg-3442 Obj-6-5). An ``unread`` answer from
#: :func:`parse_ownership` is a read, so it is ``ok``.
OwnershipState = Literal["ok", "unconfigured", "failed"]
OWNERSHIP_OK: OwnershipState = "ok"
OWNERSHIP_UNCONFIGURED: OwnershipState = "unconfigured"
OWNERSHIP_FAILED: OwnershipState = "failed"


@dataclass(frozen=True)
class DevelopRead:
    """One PR on the list: its base, how it was classified, and how its
    ownership read went (:data:`OWNERSHIP_OK` and siblings)."""

    key: tuple[str, str, int]
    base: str
    classification: Classification
    ownership: OwnershipState


#: :func:`read_one`'s answer for a PR whose base could not be read.
BASE_UNREAD = "base_unread"


def _opt(value: Any) -> Read[Any]:
    return Read.failed() if value is None else Read.of(value)


def _base_of(pr: dict[str, Any] | None) -> str | None:
    base = pr.get("base") if isinstance(pr, dict) else None
    ref = base.get("ref") if isinstance(base, dict) else None
    return ref if isinstance(ref, str) and ref else None


def _mergeable_of(pr: dict[str, Any] | None) -> Read[str]:
    """``mergeable_state`` as read: GitHub's own ``"unknown"`` is a read
    (未確定); absent, empty or not a string is a failed read (pinned by
    ``tests/unit/test_develop_prs.py::test_missing_mergeable_is_read_failure_not_owned``
    and ``::test_explicit_unknown_mergeable_is_a_read``)."""
    raw = pr.get("mergeable_state") if isinstance(pr, dict) else None
    return Read.of(raw) if isinstance(raw, str) and raw else Read.failed()


_ALL_FAILED = Read.failed()


def _head_of(pr: dict[str, Any] | None) -> str | None:
    head = pr.get("head") if isinstance(pr, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    return sha if isinstance(sha, str) and sha else None


async def read_one(
    owner: str, repo: str, number: int, created_at: str,
    *, readers: Readers, protected: frozenset[str],
) -> DevelopRead | str | None:
    """One PR: ``None`` when it is not on the list, :data:`BASE_UNREAD`
    when its base could not be read, else its :class:`DevelopRead`."""
    pr = await readers.get_pr(owner, repo, number)
    base = _base_of(pr)
    head = _head_of(pr)
    if base is None or head is None:
        return BASE_UNREAD
    if base in protected:
        return None
    key = (owner, repo, number)
    if not readers.ownership_ready:
        gh = GithubState(head, _ALL_FAILED, _ALL_FAILED, _ALL_FAILED)
        return DevelopRead(
            key, base,
            classify(gh, _ALL_FAILED, gate_verdict_at_head(_ALL_FAILED, _ALL_FAILED, head)),
            OWNERSHIP_UNCONFIGURED,
        )
    mergeable = _mergeable_of(pr)
    reviews = _opt(await readers.get_reviews(owner, repo, number))
    rollup = _opt(await readers.get_rollup(owner, repo, number))
    ledger = await readers.ledger(_PrRef(owner, repo, number, created_at))
    ownership = await readers.ownership(f"{owner}/{repo}#{number}")
    after = await readers.get_pr(owner, repo, number)
    base_after = _base_of(after)
    if base_after is not None and base_after != base and base_after in protected:
        # Retargeted to a protected base: not on this list (pinned by
        # ``tests/unit/test_develop_prs.py::
        # test_retarget_to_protected_base_without_push_is_not_listed``).
        return None
    # A base that changed or can no longer be read makes the whole read
    # unstable: it counts as a failed head re-read (read failure; pinned
    # by ``::test_changed_or_unreadable_second_base_is_read_failure``).
    head_after = _opt(_head_of(after)) if base_after == base else Read.failed()
    gate = gate_verdict_at_head(reviews, ledger, head)
    gh = GithubState(head, rollup, mergeable, head_after)
    return DevelopRead(
        key, base, classify(gh, ownership, gate),
        OWNERSHIP_OK if ownership.ok else OWNERSHIP_FAILED,
    )


async def read_all(
    prs: Sequence[tuple[str, str, int, str]],
    *, readers: Readers, protected: frozenset[str], concurrency: int = CONCURRENCY,
) -> tuple[list[DevelopRead], int]:
    """Read every ``(owner, repo, number, created_at)``; ``(items, base_unread)``.

    An unexpected error in one PR counts it as base-unread rather than
    sinking the page; a cancellation propagates.
    """
    sem = asyncio.Semaphore(concurrency)

    async def one(p: tuple[str, str, int, str]) -> DevelopRead | str | None:
        async with sem:
            try:
                return await read_one(*p, readers=readers, protected=protected)
            except Exception as exc:  # noqa: BLE001 - one PR, not the page
                logger.warning("develop_prs: read failed", pr=p[:3], err=str(exc))
                return BASE_UNREAD

    results = await asyncio.gather(*(one(p) for p in prs))
    items = [r for r in results if isinstance(r, DevelopRead)]
    return items, sum(1 for r in results if r == BASE_UNREAD)


def default_readers(adapter: Any, command: Sequence[str], projects: Sequence[str]) -> Readers:
    ledger = LedgerReader(adapter)
    cmd = list(command)
    proj = [p for p in (str(x).strip() for x in projects) if p]

    async def ownership(slug: str) -> Read[Ownership]:
        return await run_ownership(cmd, slug, proj)

    return Readers(
        get_pr=_get_pr,
        get_reviews=pr_watch._fetch_reviews,
        get_rollup=_get_rollup,
        ledger=ledger.messages,
        ownership=ownership,
        ownership_ready=bool(cmd and proj),
    )

