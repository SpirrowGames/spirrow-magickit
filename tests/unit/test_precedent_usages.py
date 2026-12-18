"""判例の使用の記録の受け口と集計 — B2 (B-7)。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) B-7、v2 (msg-2314) B-7 改、B2 の指示 (msg-2554)。
go は Einstein msg-2555。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from magickit.core import discretion_precedents as dp
from magickit.web import label_stats as ls
from magickit.web import precedent_usages as pu_web
from tests.unit.test_escalation_labels import _request

PATH = "/v1/precedents/usages"
HASH = "pv1:" + "c" * 64


def _body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "project": "spirrow-mindwire",
        "thread_id": "T-x",
        "msg_id": "msg-9",
        "author": "Bohr",
        "precedent_id": "PRC-0001",
        "version": 1,
        "precedents_hash": HASH,
    }
    body.update(over)
    return body


def _content(**over: Any) -> dp.Content:
    kw: dict[str, Any] = dict(
        kind=dp.KIND_NO_ASK, narrows=dp.NARROWS_RULE_2, principle="原則。",
        applies_when=["当たる"], does_not_apply_when=["当たらない"],
        projects=["spirrow-mindwire"],
    )
    kw.update(over)
    content, error = dp.validate_content(**kw)
    assert error is None
    return content


@pytest.fixture
def stores(isolated_precedent_stores):
    return isolated_precedent_stores


async def _seed(precedents) -> dict[str, Any]:
    """PRC-0001: v1 candidate → v2 candidate (本文を直す) → active。"""
    row = await precedents.append(
        precedent_id=None, expected_rev=None, status=dp.STATUS_CANDIDATE,
        content=_content(), fields={}, max_active=30,
    )
    await precedents.append(
        precedent_id=row["precedent_id"], expected_rev=1, status=dp.STATUS_CANDIDATE,
        content=_content(principle="直した原則。"), fields={}, max_active=30,
    )
    return await precedents.append(
        precedent_id=row["precedent_id"], expected_rev=2, status=dp.STATUS_ACTIVE,
        content=None, fields={}, max_active=30,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [
        {"project": ""},
        {"thread_id": None},
        {"msg_id": 3},
        {"author": "   "},
        {"precedent_id": "x" * 201},
        {"version": 0},
        {"version": "1"},
        {"version": True},
        {"precedents_hash": "pv1:short"},
    ],
)
async def test_malformed_body_is_400_and_writes_nothing(stores, over):
    r = await _request("POST", PATH, json=_body(**over))
    assert r.status_code == 400, r.text
    assert await stores[1].list_usages() == []


@pytest.mark.asyncio
async def test_new_then_replayed(stores):
    await _seed(stores[0])
    r = await _request("POST", PATH, json=_body(version=2))
    assert r.status_code == 200, r.text
    assert r.json()["stored"] is True and r.json()["replayed"] is False
    usage = r.json()["usage"]
    assert usage["version_exists"] is True
    assert usage["status_at_receipt"] == dp.STATUS_ACTIVE
    assert usage["is_current_version"] is True
    again = await _request("POST", PATH, json=_body(version=2))
    assert again.status_code == 200
    assert again.json()["replayed"] is True and again.json()["stored"] is False
    assert len(await stores[1].list_usages()) == 1


@pytest.mark.asyncio
async def test_precedents_hash_is_optional(stores):
    r = await _request("POST", PATH, json=_body(precedents_hash=None))
    assert r.status_code == 200, r.text
    assert r.json()["usage"]["precedents_hash"] is None


@pytest.mark.asyncio
async def test_conflicting_resend_is_409_and_recorded(stores):
    await _request("POST", PATH, json=_body())
    for over in ({"author": "Heisenberg"}, {"precedents_hash": "pv1:" + "d" * 64}):
        r = await _request("POST", PATH, json=_body(**over))
        assert r.status_code == 409, r.text
        assert r.json()["error_type"] == "PrecedentUsageConflict"
    [row] = await stores[1].list_usages()
    assert row["author"] == "Bohr"  # 先に届いた行を残す
    assert await stores[1].count_conflicts() == 2


@pytest.mark.asyncio
async def test_two_versions_are_two_rows(stores):
    await _seed(stores[0])
    assert (await _request("POST", PATH, json=_body(version=1))).status_code == 200
    assert (await _request("POST", PATH, json=_body(version=2))).status_code == 200
    rows = await stores[1].list_usages()
    assert [(r["version"], r["is_current_version"]) for r in rows] == [(1, False), (2, True)]
    assert all(r["version_exists"] for r in rows)


@pytest.mark.asyncio
async def test_facts_for_candidate_rejected_unknown_and_missing_version(stores):
    precedents = stores[0]
    cand = await precedents.append(
        precedent_id=None, expected_rev=None, status=dp.STATUS_CANDIDATE,
        content=_content(), fields={}, max_active=30,
    )
    rej = await precedents.append(
        precedent_id=None, expected_rev=None, status=dp.STATUS_CANDIDATE,
        content=_content(), fields={}, max_active=30,
    )
    await precedents.append(
        precedent_id=rej["precedent_id"], expected_rev=1, status=dp.STATUS_REJECTED,
        content=None, fields={}, max_active=30,
    )
    cases = [
        (cand["precedent_id"], 1, (True, dp.STATUS_CANDIDATE, True)),
        (rej["precedent_id"], 1, (True, dp.STATUS_REJECTED, True)),
        ("PRC-9999", 1, (False, None, False)),
        (cand["precedent_id"], 5, (False, dp.STATUS_CANDIDATE, False)),
    ]
    for i, (pid, version, expected) in enumerate(cases):
        r = await _request(
            "POST", PATH, json=_body(precedent_id=pid, version=version, msg_id=f"msg-{i}")
        )
        assert r.status_code == 200, r.text
        u = r.json()["usage"]
        assert (u["version_exists"], u["status_at_receipt"], u["is_current_version"]) == expected


@pytest.mark.asyncio
async def test_status_at_receipt_is_not_revised_later(stores):
    active = await _seed(stores[0])
    await _request("POST", PATH, json=_body(version=2))
    await stores[0].append(
        precedent_id=active["precedent_id"], expected_rev=active["rev"],
        status=dp.STATUS_WITHDRAWN, content=None, fields={}, max_active=30,
    )
    [row] = await stores[1].list_usages()
    assert row["status_at_receipt"] == dp.STATUS_ACTIVE


def test_build_precedent_stats():
    now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
    recent = (now - timedelta(days=1)).isoformat()
    old = (now - timedelta(days=10)).isoformat()

    def usage(i, pid, version, exists, status, current, at):
        return {"id": i, "project": "p", "thread_id": "t", "msg_id": f"m{i}", "author": "Bohr",
                "precedent_id": pid, "version": version, "precedents_hash": None,
                "version_exists": exists, "status_at_receipt": status,
                "is_current_version": current, "received_at": at}

    usages = [usage(i, "PRC-0001", 2, True, "active", True, recent) for i in range(1, 13)]
    usages.append(usage(13, "PRC-0001", 1, True, "active", False, old))
    usages.append(usage(14, "PRC-0404", 1, False, None, False, recent))
    precedents = [{"precedent_id": "PRC-0001", "status": "withdrawn"}]
    week = datetime(2026, 12, 7).date()
    cards = [
        SimpleNamespace(week=week, label_row={"cause": "discretion"}),
        SimpleNamespace(week=week, label_row={"cause": "other", "existing_precedent_id": "PRC-0001"}),
        SimpleNamespace(week=week, label_row=None),
    ]
    out = pu_web.build_precedent_stats(
        usages=usages, precedents=precedents, cards=cards, now=now, parse_ts=ls._parse_ts,
    )
    [p1, p404] = out["per_precedent"]
    assert (p1["total"], p1["valid"], p1["status_now"]) == (13, 12, "withdrawn")
    assert sum(p1["other"].values()) == 1
    assert (p404["total"], p404["valid"], p404["status_now"]) == (1, 0, None)
    assert out["weekly"] == [{"week": week, "discretion": 1, "asked_despite_precedent": 1}]
    assert len(out["recent"]) == pu_web.RECENT_MAX
    assert out["recent"][0]["id"] == 14  # 新しい順
    assert all(r["id"] != 13 for r in out["recent"])  # 7 日より前は出さない


@pytest.mark.asyncio
async def test_label_stats_page_shows_precedent_section(stores, isolated_material_store):
    await _seed(stores[0])
    await _request("POST", PATH, json=_body(version=2))
    r = await _request("GET", "/dashboard/decisions/label-stats")
    assert r.status_code == 200, r.text
    assert "判例の使用" in r.text
    assert "PRC-0001@v2" in r.text
