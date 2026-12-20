"""Task write lock, conditional update, append_task_notes, dependency release.

Thread: T-magickit-conditional-task-update-atomic-append-blocked-by-release
(design v0.4, msg-1880).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from magickit.mcp.tools import task

PROJECT = "proj-a"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class FakePrismind:
    """In-memory stand-in for PrismindAdapter, shared by every instance."""

    def __init__(self, tasks: list[dict[str, Any]]):
        self.tasks = tasks
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.drop_notes_writes = False
        self.fail_update_for: set[str] = set()

    # -- reads --
    async def get_progress(self, project: str = "", user: str = "", **_: Any):
        self.calls.append(("get_progress", {"project": project}))
        await asyncio.sleep(0)
        phases: dict[str, list[dict[str, Any]]] = {}
        for t in self.tasks:
            row = {k: v for k, v in t.items() if k != "phase"}
            phases.setdefault(t["phase"], []).append(copy.deepcopy(row))
        return {
            "current_phase": "Phase 1",
            "phases": [{"phase": p, "tasks": ts} for p, ts in phases.items()],
        }

    async def search_knowledge(self, **_: Any):
        return []

    async def add_knowledge(self, **_: Any):
        return {"success": True}

    # -- writes --
    def _find(self, task_id: str, phase: str = ""):
        for t in self.tasks:
            if t["task_id"] == task_id and (not phase or t["phase"] == phase):
                return t
        return None

    async def call(self, name: str, **kw: Any):
        self.calls.append((name, kw))
        await asyncio.sleep(0)
        if name == "update_task":
            t = self._find(kw["task_id"], kw.get("phase", ""))
            if t is None or kw["task_id"] in self.fail_update_for:
                return {"success": False, "message": "update failed"}
            if "description" in kw and not self.drop_notes_writes:
                t["notes"] = kw["description"]
            for key in ("status", "blocked_by", "priority"):
                if key in kw:
                    t[key] = kw[key]
            return {"success": True, "task_id": kw["task_id"], "project": kw["project"]}
        if name == "delete_task":
            self.tasks[:] = [t for t in self.tasks if t["task_id"] != kw["task_id"]]
            return {"success": True, "task_id": kw["task_id"]}
        raise AssertionError(f"unexpected call {name}")

    async def add_task(self, **kw: Any):
        self.calls.append(("add_task", kw))
        self.tasks.append({"task_id": kw["task_id"], "phase": kw["phase"], "status": "not_started"})
        return {"success": True, "project": kw["project"]}

    async def start_task(self, **kw: Any):
        self.calls.append(("start_task", kw))
        self._find(kw["task_id"], kw.get("phase", ""))["status"] = "in_progress"
        return {"success": True}

    async def complete_task(self, **kw: Any):
        self.calls.append(("complete_task", kw))
        await asyncio.sleep(0)
        self._find(kw["task_id"], kw.get("phase", ""))["status"] = "completed"
        return {"success": True}

    async def block_task(self, **kw: Any):
        self.calls.append(("block_task", kw))
        self._find(kw["task_id"], kw.get("phase", ""))["status"] = "blocked"
        return {"success": True}

    def write_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.calls if c[0] != "get_progress"]


def base_tasks() -> list[dict[str, Any]]:
    return [
        {"task_id": "T01", "phase": "Phase 1", "status": "in_progress", "notes": "", "blocked_by": []},
        {"task_id": "T02", "phase": "Phase 1", "status": "blocked", "notes": "n2", "blocked_by": ["T01"]},
        {"task_id": "T03", "phase": "Phase 1", "status": "not_started", "notes": "", "blocked_by": ["T01", "T04"]},
        {"task_id": "T04", "phase": "Phase 1", "status": "not_started", "notes": "", "blocked_by": []},
    ]


@pytest.fixture
def settings():
    s = MagicMock()
    s.prismind_url = "http://localhost:8112"
    s.prismind_timeout = 30.0
    task._settings = s
    return s


@pytest.fixture
def fake():
    f = FakePrismind(base_tasks())
    with patch.object(task, "prismind_adapter", return_value=f), \
            patch.object(task, "_refresh_task_attachments", return_value={}), \
            patch.object(task, "_get_linked_documents", return_value=[]):
        yield f


# --- lock -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_task_write_waits_for_the_lock(settings, fake):
    """No task write path reaches Prismind while the task write lock is held."""
    ops = [
        task.add_task_impl(settings=settings, name="new", project=PROJECT),
        task.start_task_impl(settings=settings, task_id="T04", project=PROJECT, force=True,
                             refresh_attachments=False),
        task.complete_task_impl(settings=settings, task_id="T01", project=PROJECT),
        task.block_task_impl(settings=settings, task_id="T03", reason="r", project=PROJECT),
        task.delete_task_impl(settings=settings, task_id="T04", project=PROJECT,
                              check_dependencies=False),
        task.update_task_impl(settings=settings, task_id="T02", priority="high", project=PROJECT),
        task.set_task_priority_impl(settings=settings, task_id="T02", priority="low",
                                    project=PROJECT),
        task.append_task_notes_impl(settings=settings, task_id="T02", text="x", project=PROJECT),
        task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT),
    ]
    lock = task._get_task_write_lock()
    await lock.acquire()
    try:
        pending = [asyncio.ensure_future(op) for op in ops]
        for _ in range(20):
            await asyncio.sleep(0)
        assert fake.calls == [], fake.calls
    finally:
        lock.release()
    results = await asyncio.wait_for(asyncio.gather(*pending), timeout=5)
    assert len(results) == len(ops)
    assert fake.write_calls()


@pytest.mark.asyncio
async def test_concurrent_appends_all_survive(settings, fake):
    """20 concurrent appends to the same task: every text is in the final notes."""
    results = await asyncio.gather(*[
        task.append_task_notes_impl(settings=settings, task_id="T01", text=f"line-{i}",
                                    project=PROJECT)
        for i in range(20)
    ])
    assert all(r["success"] for r in results), results
    notes = fake._find("T01")["notes"]
    assert sorted(notes.split("\n")) == sorted(f"line-{i}" for i in range(20))


@pytest.mark.asyncio
async def test_conditional_update_and_unconditional_update_do_not_interleave(settings, fake):
    """An unconditional notes write cannot land between a conditional read and write."""
    expected = sha("n2")
    cond, plain = await asyncio.gather(
        task.update_task_impl(settings=settings, task_id="T02", description="cond",
                              project=PROJECT, expected_notes_sha256=expected),
        task.update_task_impl(settings=settings, task_id="T02", description="plain",
                              project=PROJECT),
    )
    # The conditional one ran first (FIFO lock) and won; the plain one then overwrote.
    assert cond["success"] is True
    assert plain["success"] is True
    assert fake._find("T02")["notes"] == "plain"


# --- conditional update (P-1) ------------------------------------------------


@pytest.mark.asyncio
async def test_conditional_update_requires_explicit_project(settings, fake):
    r = await task.update_task_impl(settings=settings, task_id="T02", status="in_progress",
                                    expected_status="blocked")
    assert r == {"success": False, "error": "project is required for conditional update"}
    assert fake.calls == []


@pytest.mark.asyncio
async def test_conditional_update_conflict_writes_nothing(settings, fake):
    r = await task.update_task_impl(settings=settings, task_id="T02", status="in_progress",
                                    project=PROJECT, expected_status="not_started")
    assert r["success"] is False and r["conflict"] is True
    assert r["current"] == {"status": "blocked", "notes_sha256": sha("n2")}
    assert fake.write_calls() == []

    r = await task.update_task_impl(settings=settings, task_id="T02", description="new",
                                    project=PROJECT, expected_notes_sha256=sha("other"))
    assert r["conflict"] is True
    assert fake.write_calls() == []
    assert fake._find("T02")["notes"] == "n2"


@pytest.mark.asyncio
async def test_conditional_update_match_writes_with_same_project(settings, fake):
    r = await task.update_task_impl(settings=settings, task_id="T02", status="in_progress",
                                    project=PROJECT, expected_status="blocked",
                                    expected_notes_sha256=sha("n2"))
    assert r["success"] is True
    assert fake._find("T02")["status"] == "in_progress"
    assert {c[1]["project"] for c in fake.calls} == {PROJECT}


@pytest.mark.asyncio
async def test_unconditional_update_still_accepts_empty_project(settings, fake):
    r = await task.update_task_impl(settings=settings, task_id="T02", priority="high")
    assert r["success"] is True
    assert fake.calls[-1][1]["project"] == ""


# --- append_task_notes (P-2) -------------------------------------------------


@pytest.mark.asyncio
async def test_append_to_empty_and_non_empty_notes(settings, fake):
    r = await task.append_task_notes_impl(settings=settings, task_id="T01", text="a",
                                          project=PROJECT)
    assert r["success"] is True and r["notes_sha256"] == sha("a")
    r = await task.append_task_notes_impl(settings=settings, task_id="T01", text="b",
                                          project=PROJECT, separator=" | ")
    assert r["success"] is True and r["notes_sha256"] == sha("a | b")
    assert fake._find("T01")["notes"] == "a | b"
    assert {c[1]["project"] for c in fake.calls} == {PROJECT}


@pytest.mark.asyncio
async def test_append_unpersisted_write_is_not_success_even_if_notes_end_with_text(settings, fake):
    """Obj-1-3: notes already ending with text must not pass a dropped write."""
    fake._find("T01")["notes"] = "x\ndup"
    fake.drop_notes_writes = True
    r = await task.append_task_notes_impl(settings=settings, task_id="T01", text="dup",
                                          project=PROJECT)
    assert r["success"] is False
    assert "not confirmed" in r["error"]
    assert r["expected_notes_sha256"] == sha("x\ndup\ndup")
    assert r["observed_notes_sha256"] == sha("x\ndup")


@pytest.mark.asyncio
async def test_append_refuses_empty_project_and_empty_text(settings, fake):
    r = await task.append_task_notes_impl(settings=settings, task_id="T01", text="a", project="")
    assert r["success"] is False and "project is required" in r["error"]
    r = await task.append_task_notes_impl(settings=settings, task_id="T01", text="", project=PROJECT)
    assert r["success"] is False
    assert fake.calls == []


@pytest.mark.asyncio
async def test_append_expected_status_mismatch_writes_nothing(settings, fake):
    r = await task.append_task_notes_impl(settings=settings, task_id="T02", text="a",
                                          project=PROJECT, expected_status="completed")
    assert r["conflict"] is True
    assert fake.write_calls() == []


# --- dependency release (P-4) ------------------------------------------------


@pytest.mark.asyncio
async def test_auto_unblock_false_leaves_blocked_by(settings, fake):
    r = await task.complete_task_impl(settings=settings, task_id="T01", project=PROJECT,
                                      auto_unblock=False)
    assert r["success"] is True
    assert "unblock" not in r and "unblock_skipped" not in r
    assert fake._find("T02")["blocked_by"] == ["T01"]


@pytest.mark.asyncio
async def test_auto_unblock_default_true_releases_dependents(settings, fake):
    """P-4' (v0.7): with no auto_unblock argument the dependents are released."""
    r = await asyncio.wait_for(
        task.complete_task_impl(settings=settings, task_id="T01", project=PROJECT),
        timeout=5,
    )
    assert r["success"] is True
    assert r["unblock"]["success"] is True
    assert fake._find("T02")["blocked_by"] == []
    assert fake._find("T03")["blocked_by"] == ["T04"]
    assert fake._find("T02")["status"] == "blocked"


@pytest.mark.asyncio
async def test_auto_unblock_default_with_empty_project_completes_and_skips(settings, fake):
    r = await task.complete_task_impl(settings=settings, task_id="T01")
    assert r["success"] is True
    assert r["unblock_skipped"] == "project is required for auto_unblock"
    assert fake._find("T02")["blocked_by"] == ["T01"]


@pytest.mark.asyncio
async def test_auto_unblock_removes_id_and_never_changes_status(settings, fake):
    r = await asyncio.wait_for(
        task.complete_task_impl(settings=settings, task_id="T01", project=PROJECT,
                                auto_unblock=True),
        timeout=5,  # Obj-2-2: the locked body must not re-take the lock
    )
    assert r["success"] is True
    assert r["unblock"]["success"] is True
    assert {x["task_id"] for x in r["unblock"]["released"]} == {"T02", "T03"}
    assert fake._find("T02")["blocked_by"] == []
    assert fake._find("T03")["blocked_by"] == ["T04"]
    assert fake._find("T02")["status"] == "blocked"
    assert fake._find("T03")["status"] == "not_started"
    assert r["unblock"]["dependencies_satisfied_but_blocked"] == ["T02"]
    assert {c[1]["project"] for c in fake.calls if "project" in c[1]} == {PROJECT}


@pytest.mark.asyncio
async def test_auto_unblock_with_empty_project_completes_and_skips(settings, fake):
    r = await task.complete_task_impl(settings=settings, task_id="T01", auto_unblock=True)
    assert r["success"] is True
    assert r["unblock_skipped"] == "project is required for auto_unblock"
    assert fake._find("T01")["status"] == "completed"
    assert fake._find("T02")["blocked_by"] == ["T01"]


@pytest.mark.asyncio
async def test_failed_release_keeps_completion_and_retry_finishes_it(settings, fake):
    fake.fail_update_for = {"T02"}
    r = await task.complete_task_impl(settings=settings, task_id="T01", project=PROJECT,
                                      auto_unblock=True)
    assert r["success"] is True
    assert r["unblock"]["success"] is False
    assert [x["task_id"] for x in r["unblock"]["failed"]] == ["T02"]
    assert fake._find("T02")["blocked_by"] == ["T01"]

    fake.fail_update_for = set()
    retry = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT)
    assert retry["success"] is True
    assert [x["task_id"] for x in retry["released"]] == ["T02"]
    assert fake._find("T02")["blocked_by"] == []


@pytest.mark.asyncio
async def test_release_is_idempotent(settings, fake):
    fake._find("T01")["status"] = "completed"
    first = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT)
    assert {x["task_id"] for x in first["released"]} == {"T02", "T03"}
    writes_after_first = len(fake.write_calls())
    second = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT)
    assert second == {
        "success": True, "released": [], "failed": [],
        "dependencies_satisfied_but_blocked": [], "ambiguous_dependencies": [],
        "project": PROJECT,
    }
    assert len(fake.write_calls()) == writes_after_first


@pytest.mark.asyncio
async def test_release_scope_and_incomplete_scope(settings, fake):
    fake._find("T01")["status"] = "completed"
    fake._find("T04")["status"] = "completed"
    r = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT,
                                                       task_id="T04")
    assert [x["task_id"] for x in r["released"]] == ["T03"]
    assert fake._find("T03")["blocked_by"] == ["T01"]
    assert fake._find("T02")["blocked_by"] == ["T01"]

    fake._find("T01")["status"] = "in_progress"
    r = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT,
                                                       task_id="T01")
    assert r["released"] == []


@pytest.mark.asyncio
async def test_release_refuses_empty_project(settings, fake):
    r = await task.release_satisfied_dependencies_impl(settings=settings, project="")
    assert r["success"] is False and "project is required" in r["error"]
    assert fake.calls == []


# --- duplicate task ids across phases (PR-gate #131 round 1, objection 1) ---


def _add_duplicate_t01(fake: FakePrismind, status: str) -> None:
    fake.tasks.append({"task_id": "T01", "phase": "Phase 2", "status": status,
                       "notes": "", "blocked_by": []})


@pytest.mark.asyncio
async def test_release_keeps_ambiguous_duplicate_id(settings, fake):
    fake._find("T01", "Phase 1")["status"] = "completed"
    _add_duplicate_t01(fake, "in_progress")
    writes_before = len(fake.write_calls())
    r = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT)
    assert r["released"] == []
    assert fake._find("T02")["blocked_by"] == ["T01"]
    assert fake._find("T03")["blocked_by"] == ["T01", "T04"]
    assert {(x["task_id"], tuple(x["dependencies"])) for x in r["ambiguous_dependencies"]} == {
        ("T02", ("T01",)), ("T03", ("T01",)),
    }
    assert len(fake.write_calls()) == writes_before

    # Even when every occurrence is completed the id is still ambiguous: kept.
    fake._find("T01", "Phase 2")["status"] = "completed"
    r = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT)
    assert r["released"] == []
    assert fake._find("T02")["blocked_by"] == ["T01"]


@pytest.mark.asyncio
async def test_complete_auto_unblock_keeps_ambiguous_duplicate_id(settings, fake):
    _add_duplicate_t01(fake, "in_progress")
    r = await task.complete_task_impl(settings=settings, task_id="T01", phase="Phase 1",
                                      project=PROJECT, auto_unblock=True)
    assert r["success"] is True
    assert fake._find("T01", "Phase 1")["status"] == "completed"
    assert r["unblock"]["released"] == []
    assert fake._find("T02")["blocked_by"] == ["T01"]
    assert {x["task_id"] for x in r["unblock"]["ambiguous_dependencies"]} == {"T02", "T03"}


@pytest.mark.asyncio
async def test_release_unique_id_still_released_beside_ambiguous_one(settings, fake):
    fake._find("T04")["status"] = "completed"
    fake._find("T01", "Phase 1")["status"] = "completed"
    _add_duplicate_t01(fake, "completed")
    r = await task.release_satisfied_dependencies_impl(settings=settings, project=PROJECT)
    assert [x["task_id"] for x in r["released"]] == ["T03"]
    assert fake._find("T03")["blocked_by"] == ["T01"]
