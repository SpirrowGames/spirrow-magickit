"""Orchestration task writes go through the task write lock (P-1', v0.7).

Thread: T-magickit-conditional-task-update-atomic-append-blocked-by-release
(design v0.7, msg-1947; go msg-1948).
"""

from __future__ import annotations

import asyncio
import inspect
import re
from unittest.mock import MagicMock, patch

import pytest

from magickit.mcp.tools import orchestration, task
from tests.unit.test_task_write_lock import PROJECT, FakePrismind, base_tasks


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
            patch.object(orchestration, "prismind_adapter", return_value=f), \
            patch.object(task, "_refresh_task_attachments", return_value={}), \
            patch.object(task, "_get_linked_documents", return_value=[]):
        yield f


ACTIONS = [
    ("add_task", {"name": "new", "project": PROJECT}),
    ("start_task", {"task_id": "T04", "project": PROJECT, "force": True,
                    "refresh_attachments": False}),
    ("complete_task", {"task_id": "T01", "project": PROJECT}),
    ("block_task", {"task_id": "T03", "reason": "r", "project": PROJECT}),
    ("update_task_status", {"task_id": "T02", "status": "in_progress", "project": PROJECT}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("action,params", ACTIONS, ids=[a for a, _ in ACTIONS])
async def test_orchestration_task_writes_wait_for_the_lock(settings, fake, action, params):
    """While the shared lock is held nothing reaches the fake; after release it does."""
    lock = task._get_task_write_lock()
    await lock.acquire()
    try:
        pending = asyncio.ensure_future(
            orchestration._call_service("prismind", action, params, settings)
        )
        for _ in range(20):
            await asyncio.sleep(0)
        assert not pending.done()
        assert fake.calls == [], fake.calls
    finally:
        lock.release()
    result = await asyncio.wait_for(pending, timeout=5)
    assert result["success"] is True, result
    assert fake.write_calls(), fake.calls


@pytest.mark.asyncio
async def test_orchestration_complete_releases_dependents_by_default(settings, fake):
    """complete_task via a workflow step releases dependents without deadlock."""
    r = await asyncio.wait_for(
        orchestration._call_service(
            "prismind", "complete_task", {"task_id": "T01", "project": PROJECT}, settings
        ),
        timeout=5,
    )
    assert r["success"] is True
    assert r["unblock"]["success"] is True
    assert fake._find("T01")["status"] == "completed"
    assert fake._find("T02")["blocked_by"] == []
    assert fake._find("T02")["status"] == "blocked"
    assert fake._find("T03")["blocked_by"] == ["T04"]


@pytest.mark.asyncio
async def test_orchestration_complete_with_empty_project_reports_skip(settings, fake):
    r = await orchestration._call_service(
        "prismind", "complete_task", {"task_id": "T01"}, settings
    )
    assert r["success"] is True
    assert r["unblock_skipped"] == "project is required for auto_unblock"
    assert fake._find("T02")["blocked_by"] == ["T01"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action,params", [
    ("add_task", {"name": "n", "task_id": "T99", "project": PROJECT}),
    ("start_task", {"task_id": "T04", "notes": "x", "project": PROJECT}),
    ("update_task_status", {"task_id": "T02", "status": "blocked", "notes": "x",
                            "project": PROJECT}),
])
async def test_orchestration_refuses_unmapped_task_arguments(settings, fake, action, params):
    r = await orchestration._call_service("prismind", action, params, settings)
    assert r["success"] is False
    assert action in r["error"]
    assert fake.calls == []


def test_orchestration_never_references_lock_free_bodies():
    """orchestration neither takes the lock nor calls the lock-free task bodies."""
    source = inspect.getsource(orchestration)
    assert not re.search(r"\w+_(?:un)?locked\b", source), "lock-free body referenced"
    assert "_get_task_write_lock" not in source
    assert "_task_write_locks" not in source
