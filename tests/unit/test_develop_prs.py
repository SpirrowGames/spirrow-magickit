"""Reads behind the unprotected-base PR list (T-pr-page-splits-loop-and-ownerless-waits)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from magickit.core import develop_pr_classify as c
from magickit.core.develop_pr_classify import Evidence, Ownership, Read
from magickit.web import develop_prs as d

H = "a" * 40
B = "b" * 40

# --- pr-ownership subprocess ---------------------------------------------


class FakeProc:
    def __init__(self, *, out: bytes = b"", rc: int = 0, hang: bool = False,
                 exits_before_kill: bool = False) -> None:
        self._out, self._rc, self._hang = out, rc, hang
        self._exits_before_kill = exits_before_kill
        self.returncode: int | None = None
        self.killed = 0
        self.waited = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            await asyncio.sleep(3600)
        self.returncode = self._rc
        return self._out, b""

    def kill(self) -> None:
        self.killed += 1
        if self._exits_before_kill:
            self.returncode = 0
            raise ProcessLookupError
        self.returncode = -9

    async def wait(self) -> int:
        self.waited += 1
        return self.returncode or 0


def _spawner(proc: FakeProc, calls: list | None = None):
    async def spawn(*argv: str, **_kw: Any) -> FakeProc:
        if calls is not None:
            calls.append(argv)
        return proc
    return spawn


_OK = json.dumps({"unread": False, "evidence": [
    {"thread": "T1", "route": "confirmed", "evidence_head": H}]}).encode()


async def test_ownership_normal_exit_is_not_killed() -> None:
    proc, calls = FakeProc(out=_OK), []
    got = await d.run_ownership(["mindwire", "pr-ownership"], "o/r#1", ["a", "b"],
                                spawn=_spawner(proc, calls))
    assert got == Read.of(Ownership(False, (Evidence("T1", "confirmed", H),)))
    assert proc.killed == 0
    assert calls == [("mindwire", "pr-ownership", "--pr", "o/r#1", "--projects", "a,b")]


async def test_ownership_timeout_reaps_and_fails() -> None:
    proc = FakeProc(hang=True)
    got = await d.run_ownership(["m"], "o/r#1", ["a"], timeout=0.01, spawn=_spawner(proc))
    assert got == Read.failed()
    assert (proc.killed, proc.waited) == (1, 1)


async def test_ownership_kill_race_is_tolerated() -> None:
    proc = FakeProc(hang=True, exits_before_kill=True)
    got = await d.run_ownership(["m"], "o/r#1", ["a"], timeout=0.01, spawn=_spawner(proc))
    assert got == Read.failed()
    assert (proc.killed, proc.waited) == (1, 1)


async def test_ownership_cancel_reaps_and_propagates() -> None:
    proc = FakeProc(hang=True)
    task = asyncio.create_task(d.run_ownership(["m"], "o/r#1", ["a"], spawn=_spawner(proc)))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (proc.killed, proc.waited) == (1, 1)


@pytest.mark.parametrize(
    "argv,slug,projects",
    [([], "o/r#1", ["a"]), (["m"], "o/r#1", []), (["m"], "o/r;rm#1", ["a"]),
     (["m"], "o/r#1", ["a b"])],
)
async def test_ownership_not_started_without_command_projects_or_valid_args(
    argv: list[str], slug: str, projects: list[str]
) -> None:
    calls: list = []
    got = await d.run_ownership(argv, slug, projects, spawn=_spawner(FakeProc(out=_OK), calls))
    assert got == Read.failed() and calls == []


@pytest.mark.parametrize("out,rc", [(b"not json", 0), (_OK, 1)])
async def test_ownership_bad_output_or_exit_fails(out: bytes, rc: int) -> None:
    got = await d.run_ownership(["m"], "o/r#1", ["a"], spawn=_spawner(FakeProc(out=out, rc=rc)))
    assert got == Read.failed()


async def test_ownership_contract_violation_is_unread() -> None:
    got = await d.run_ownership(["m"], "o/r#1", ["a"], spawn=_spawner(FakeProc(out=b"{}")))
    assert got == Read.of(c.OWNERSHIP_UNREAD)


async def test_ownership_spawn_failure_fails() -> None:
    async def spawn(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("mindwire")
    assert await d.run_ownership(["m"], "o/r#1", ["a"], spawn=spawn) == Read.failed()


# --- rollup ---------------------------------------------------------------


def _gql(oid: str, rollup: Any) -> dict:
    return {"data": {"repository": {"pullRequest": {"commits": {"nodes": [
        {"commit": {"oid": oid, "statusCheckRollup": rollup}}]}}}}}


def test_parse_rollup() -> None:
    assert d.parse_rollup(_gql(H, {"state": "SUCCESS"})) == (H, "SUCCESS")
    assert d.parse_rollup(_gql(H, None)) == (H, None)
    assert d.parse_rollup({"errors": [{"message": "x"}]}) is None
    assert d.parse_rollup(None) is None
    assert d.parse_rollup({"data": {"repository": None}}) is None


def test_rollup_missing_key_is_not_explicit_null() -> None:
    missing = {"data": {"repository": {"pullRequest": {"commits": {"nodes": [
        {"commit": {"oid": H}}]}}}}}
    assert d.parse_rollup(missing) is None
    assert d.parse_rollup(_gql(H, None)) == (H, None)


# --- ledger ---------------------------------------------------------------

_LEDGER = {"thread_id": "T-pr-review-r-1", "owner": "orchestrator",
           "tags": ["pr-review"], "title": "PR review: o/r#1"}


class FakeAdapter:
    def __init__(self, opened: Any, closed: Any, thread: Any = None) -> None:
        self.opened, self.closed, self.thread = opened, closed, thread
        self.list_calls = 0

    async def list_threads(self, *, project: str, status_filter: list[str], **kw: Any) -> Any:
        self.list_calls += 1
        if isinstance(self.opened, Exception):
            raise self.opened
        return self.opened if "active" in status_filter else self.closed

    async def get_thread(self, *, project: str, thread_id: str) -> Any:
        return self.thread


def _ref(n: int = 1, created: str = "2026-12-10T00:00:00Z") -> Any:
    return d._PrRef("o", "r", n, created)


@pytest.fixture(autouse=True)
def _title_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    from magickit.mcp import pr_gate_ledger

    real = pr_gate_ledger.parse_pr_ref
    title = _LEDGER["title"]

    def parse(t: str) -> Any:
        if t == title:
            return type("R", (), {"owner": "o", "repo": "r", "number": 1})()
        return real(t)
    monkeypatch.setattr(pr_gate_ledger, "parse_pr_ref", parse)


async def test_ledger_found_returns_messages() -> None:
    msgs = [{"author": "naysayer-pr-review", "content": "x"}]
    a = FakeAdapter({"items": [_LEDGER], "total": 1}, {"items": [], "total": 0},
                    {"thread": _LEDGER, "messages": msgs})
    assert await d.LedgerReader(a).messages(_ref()) == Read.of(msgs)


async def test_ledger_absence_proven_is_none() -> None:
    a = FakeAdapter({"items": [], "total": 0}, {"items": [], "total": 0})
    assert await d.LedgerReader(a).messages(_ref()) == Read.of(None)


async def test_ledger_listing_failure_is_failed_not_none() -> None:
    a = FakeAdapter(RuntimeError("down"), None)
    assert await d.LedgerReader(a).messages(_ref()) == Read.failed()
    a = FakeAdapter({"error_type": "Unreachable"}, {"items": []})
    assert await d.LedgerReader(a).messages(_ref()) == Read.failed()


async def test_ledger_incomplete_open_listing_is_failed() -> None:
    a = FakeAdapter({"items": [], "total": 500}, {"items": [], "total": 0})
    assert await d.LedgerReader(a).messages(_ref()) == Read.failed()


@pytest.mark.parametrize("total", [None, "500", True])
async def test_ledger_open_listing_without_trustworthy_total_fails(total: Any) -> None:
    # A full page with a missing or malformed total proves nothing: the
    # ledger may be item 201 (PR #182 gate round 1).
    others = [{"thread_id": f"T-x-{i}", "owner": "orchestrator", "title": f"x {i}"}
              for i in range(200)]
    opened: dict[str, Any] = {"items": others}
    if total is not None:
        opened["total"] = total
    a = FakeAdapter(opened, {"items": [], "total": 0})
    assert await d.LedgerReader(a).messages(_ref()) == Read.failed()


@pytest.mark.parametrize(
    ("opened", "closed"),
    [
        ({"items": [], "total": -1}, {"items": [], "total": 0}),
        ({"items": [None], "total": 1}, {"items": [], "total": 0}),
        ({"items": [_LEDGER, "x"], "total": 2}, {"items": [], "total": 0}),
        ({"items": [_LEDGER], "total": 0}, {"items": [], "total": 0}),
        ({"items": [], "total": 0}, {"items": [None], "total": 1}),
    ],
    ids=["negative-total", "null-entry", "str-entry", "total-below-len", "closed-null-entry"],
)
async def test_ledger_open_listing_inconsistent_fails(
    opened: dict[str, Any], closed: dict[str, Any]
) -> None:
    # An impossible count or a malformed entry cannot prove absence
    # (PR #182 gate round 2): the read fails, never Read.of(None).
    # The thread response is readable. For the two cases whose listing
    # contains _LEDGER (str-entry, total-below-len), a wrongly accepted
    # listing would reach get_thread and return Read.of([]) instead of
    # failing for an unrelated reason (PR #182 gate round 3 advisory).
    # The other three cases contain no matching ledger and do not
    # exercise that path (PR #182 gate round 4 advisory).
    a = FakeAdapter(opened, closed, _READABLE_THREAD)
    assert await d.LedgerReader(a).messages(_ref()) == Read.failed()


_READABLE_THREAD: dict[str, Any] = {"thread": _LEDGER, "messages": []}


async def test_ledger_inconsistent_cases_control_thread_is_readable() -> None:
    # Control for test_ledger_open_listing_inconsistent_fails: the same
    # thread response with a consistent listing reads successfully.
    a = FakeAdapter({"items": [_LEDGER], "total": 1}, {"items": [], "total": 0},
                    _READABLE_THREAD)
    assert await d.LedgerReader(a).messages(_ref()) == Read.of([])


async def test_ledger_thread_read_failure_is_failed() -> None:
    a = FakeAdapter({"items": [_LEDGER], "total": 1}, {"items": []}, {"error_type": "NotFound"})
    assert await d.LedgerReader(a).messages(_ref()) == Read.failed()


async def test_ledger_listing_is_read_once_per_project() -> None:
    a = FakeAdapter({"items": [], "total": 0}, {"items": [], "total": 0})
    reader = d.LedgerReader(a)
    await reader.messages(_ref(1))
    await reader.messages(_ref(2))
    assert a.list_calls == 2  # one open + one closed listing, shared


# --- one PR -----------------------------------------------------------------


_DROP = object()


def _pr(head: str = H, base: str = "develop", mergeable: Any = "clean") -> dict:
    pr: dict[str, Any] = {"head": {"sha": head}, "base": {"ref": base}}
    if mergeable is not _DROP:
        pr["mergeable_state"] = mergeable
    return pr


def _readers(*, prs: list, reviews: Any = (), rollup: Any = (H, "SUCCESS"),
             ledger: Read = Read.of(None), ownership: Read = Read.of(Ownership(False)),
             log: list | None = None, ownership_ready: bool = True) -> d.Readers:
    seq = list(prs)
    log = log if log is not None else []

    async def get_pr(o: str, r: str, n: int) -> Any:
        log.append("get")
        return seq.pop(0)

    async def get_reviews(o: str, r: str, n: int) -> Any:
        log.append("reviews")
        return list(reviews) if reviews is not None else None

    async def get_rollup(o: str, r: str, n: int) -> Any:
        log.append("rollup")
        return rollup

    async def get_ledger(ref: Any) -> Any:
        log.append("ledger")
        return ledger

    async def get_ownership(slug: str) -> Any:
        log.append("ownership")
        return ownership

    return d.Readers(get_pr, get_reviews, get_rollup, get_ledger, get_ownership,
                     ownership_ready=ownership_ready)


_PROT = frozenset({"main"})


async def test_read_order_is_fixed() -> None:
    log: list = []
    got = await d.read_one("o", "r", 1, "", readers=_readers(prs=[_pr(), _pr()], log=log),
                           protected=_PROT)
    assert log == ["get", "reviews", "rollup", "ledger", "ownership", "get"]
    assert isinstance(got, d.DevelopRead) and got.base == "develop"
    assert got.classification.kind == c.KIND_HOLD
    assert c.R_NO_GATE in got.classification.reasons


async def test_protected_base_is_not_listed_and_reads_nothing_more() -> None:
    log: list = []
    got = await d.read_one("o", "r", 1, "", readers=_readers(prs=[_pr(base="main")], log=log),
                           protected=_PROT)
    assert got is None and log == ["get"]


async def test_unreadable_base_is_counted_not_listed() -> None:
    got = await d.read_one("o", "r", 1, "", readers=_readers(prs=[None]), protected=_PROT)
    assert got == d.BASE_UNREAD


async def test_push_between_rollup_and_ownership_holds() -> None:
    # head A read first; B's confirmed comes back; second get sees B.
    readers = _readers(
        prs=[_pr(head=H), _pr(head=B)],
        ownership=Read.of(Ownership(False, (Evidence("T", "confirmed", B),))),
    )
    got = await d.read_one("o", "r", 1, "", readers=readers, protected=_PROT)
    assert got.classification == c.Classification(c.KIND_HOLD, (c.R_READ_FAILED,))


async def test_failed_reviews_read_is_read_failure() -> None:
    got = await d.read_one("o", "r", 1, "", readers=_readers(prs=[_pr(), _pr()], reviews=None),
                           protected=_PROT)
    assert got.classification.reasons == (c.R_READ_FAILED,)


async def test_confirmed_at_head_is_owned_and_conflict_is_conflict() -> None:
    own = Read.of(Ownership(False, (Evidence("T", "confirmed", H),)))
    got = await d.read_one("o", "r", 1, "", readers=_readers(prs=[_pr(), _pr()], ownership=own),
                           protected=_PROT)
    assert got.classification.kind == c.KIND_OWNED
    got = await d.read_one("o", "r", 1, "",
                           readers=_readers(prs=[_pr(mergeable="dirty"), _pr()]),
                           protected=_PROT)
    assert got.classification.kind == c.KIND_CONFLICT


_OWN_H = Read.of(Ownership(False, (Evidence("T", "confirmed", H),)))


@pytest.mark.parametrize("mergeable", [_DROP, None, "", 3])
async def test_missing_mergeable_is_read_failure_not_owned(mergeable: Any) -> None:
    # Current-head confirmed must not hide a PR whose mergeability was
    # not read (PR #182 gate round 1).
    got = await d.read_one("o", "r", 1, "",
                           readers=_readers(prs=[_pr(mergeable=mergeable), _pr()],
                                            ownership=_OWN_H),
                           protected=_PROT)
    assert got.classification == c.Classification(c.KIND_HOLD, (c.R_READ_FAILED,))


async def test_explicit_unknown_mergeable_is_a_read() -> None:
    got = await d.read_one("o", "r", 1, "",
                           readers=_readers(prs=[_pr(mergeable="unknown"), _pr()],
                                            ownership=_OWN_H),
                           protected=_PROT)
    assert got.classification.kind == c.KIND_OWNED


async def test_retarget_to_protected_base_without_push_is_not_listed() -> None:
    got = await d.read_one("o", "r", 1, "",
                           readers=_readers(prs=[_pr(mergeable="dirty"), _pr(base="main")]),
                           protected=_PROT)
    assert got is None


@pytest.mark.parametrize("after", [_pr(base="feature/x"), {"head": {"sha": H}}])
async def test_changed_or_unreadable_second_base_is_read_failure(after: dict) -> None:
    got = await d.read_one("o", "r", 1, "",
                           readers=_readers(prs=[_pr(), after], ownership=_OWN_H),
                           protected=_PROT)
    assert got.base == "develop"
    assert got.classification == c.Classification(c.KIND_HOLD, (c.R_READ_FAILED,))


async def test_unconfigured_ownership_skips_other_reads() -> None:
    log: list = []
    got = await d.read_one("o", "r", 1, "",
                           readers=_readers(prs=[_pr()], log=log, ownership_ready=False),
                           protected=_PROT)
    assert log == ["get"]
    assert got.classification == c.Classification(c.KIND_HOLD, (c.R_READ_FAILED,))


def test_default_readers_ready_only_with_command_and_projects() -> None:
    assert d.default_readers(None, ["m"], ["a"]).ownership_ready
    assert not d.default_readers(None, [], ["a"]).ownership_ready
    assert not d.default_readers(None, ["m"], [" "]).ownership_ready


async def test_read_all_counts_unreadable_and_survives_one_error() -> None:
    async def boom(o: str, r: str, n: int) -> Any:
        raise RuntimeError("x")

    ok = _readers(prs=[_pr(), _pr()])
    bad = d.Readers(boom, ok.get_reviews, ok.get_rollup, ok.ledger, ok.ownership)
    items, unread = await d.read_all([("o", "r", 1, "")], readers=bad, protected=_PROT)
    assert (items, unread) == ([], 1)
    items, unread = await d.read_all([("o", "r", 1, "")], readers=ok, protected=_PROT)
    assert len(items) == 1 and unread == 0


# --- ownership read state (T-pr-page-ownership-command-not-wired, stage A) ---


async def test_unconfigured_ownership_is_marked_unconfigured() -> None:
    got = await d.read_one("o", "r", 1, "",
                           readers=_readers(prs=[_pr()], ownership_ready=False),
                           protected=_PROT)
    assert got.ownership == d.OWNERSHIP_UNCONFIGURED


async def _spawn_fails(*_a: Any, **_k: Any) -> Any:
    raise FileNotFoundError("mindwire")


@pytest.mark.parametrize(
    "spawn,timeout",
    [
        (_spawn_fails, 10.0),                                   # does not start
        (_spawner(FakeProc(out=_OK, rc=1)), 10.0),              # non-zero exit
        (_spawner(FakeProc(out=b"not json")), 10.0),            # not JSON
        (_spawner(FakeProc(hang=True)), 0.01),                  # timeout
    ],
    ids=["no-start", "exit-code", "not-json", "timeout"],
)
async def test_configured_ownership_failure_is_marked_failed(spawn: Any, timeout: float) -> None:
    async def ownership(slug: str) -> Read[Ownership]:
        return await d.run_ownership(["m"], slug, ["a"], timeout=timeout, spawn=spawn)

    base = _readers(prs=[_pr(), _pr()])
    readers = d.Readers(base.get_pr, base.get_reviews, base.get_rollup, base.ledger, ownership)
    got = await d.read_one("o", "r", 1, "", readers=readers, protected=_PROT)
    assert got.ownership == d.OWNERSHIP_FAILED
    assert got.classification == c.Classification(c.KIND_HOLD, (c.R_READ_FAILED,))


@pytest.mark.parametrize("out", [_OK, b"{}"], ids=["evidence", "contract-unread"])
async def test_ownership_read_is_ok_even_when_the_answer_is_unread(out: bytes) -> None:
    async def ownership(slug: str) -> Read[Ownership]:
        return await d.run_ownership(["m"], slug, ["a"], spawn=_spawner(FakeProc(out=out)))

    base = _readers(prs=[_pr(), _pr()])
    readers = d.Readers(base.get_pr, base.get_reviews, base.get_rollup, base.ledger, ownership)
    got = await d.read_one("o", "r", 1, "", readers=readers, protected=_PROT)
    assert got.ownership == d.OWNERSHIP_OK
