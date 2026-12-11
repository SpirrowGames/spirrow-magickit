"""裁量の判例の承認画面 ``/dashboard/precedents`` — B2 (B-4)。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) B-4、v2 (msg-2314) B-3 改、B2 の指示 (msg-2554)。
go は Einstein msg-2555。

固定すること: 許可リストが空なら書けない / 許可リストに無い人の POST は
拒否して何も書かない / 別サイトの POST は拒否 / 上限ちょうどの承認は web の
経路でも拒否 / 古い ``expected_rev`` は拒否 / 承認の主体と扉を記録する。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from magickit.config import Settings
from magickit.core import discretion_precedents as dp
from magickit.web import precedents as pw
from magickit.web import precedents_view as pv

APPROVER = "takahito@example.com"


def _headers(login: str | None = APPROVER, *, site: str = "same-origin") -> dict[str, str]:
    h = {"Sec-Fetch-Site": site}
    if login is not None:
        h["Tailscale-User-Login"] = login
    return h


@pytest.fixture
def store(monkeypatch, tmp_path):
    s = dp.DiscretionPrecedentStore(db_path=str(tmp_path / "precedents.db"))
    monkeypatch.setattr(pw, "_get_store", lambda: s)
    monkeypatch.setattr(pw, "_max_active", lambda: dp.DEFAULT_MAX_ACTIVE)
    return s


@pytest.fixture
def approvers(monkeypatch):
    def _set(*logins: str) -> None:
        monkeypatch.setattr(
            pv, "get_settings", lambda: Settings(precedents_approver_logins=list(logins))
        )

    _set()  # 既定: 空 (出荷時の値)
    return _set


@pytest.fixture
def client(store, approvers) -> TestClient:
    app = FastAPI()
    app.include_router(pv.router)
    return TestClient(app)


def _content(**over: Any) -> dp.Content:
    kw: dict[str, Any] = dict(
        kind=dp.KIND_NO_ASK,
        narrows=dp.NARROWS_RULE_2,
        principle="テストのケースを足すだけなら聞かない。",
        applies_when=["既存のテストにケースを足す"],
        does_not_apply_when=["人が裁定で決めた要件を外す"],
        projects=["spirrow-mindwire"],
    )
    kw.update(over)
    content, error = dp.validate_content(**kw)
    assert error is None
    return content


async def _candidate(store, **over: Any) -> dict[str, Any]:
    return await store.append(
        precedent_id=None,
        expected_rev=None,
        status=dp.STATUS_CANDIDATE,
        content=_content(**over),
        fields={
            "basis_project": "spirrow-magickit",
            "basis_thread_id": "T-basis",
            "basis_msg_id": "msg-b",
            "basis_quote": "聞かなくてよかった。",
            "basis_declared": True,
            "drafted_by": "fermi@example.com",
            "drafted_via": "mcp_oauth",
        },
        max_active=dp.DEFAULT_MAX_ACTIVE,
    )


async def _rows(store) -> list[dict[str, Any]]:
    return await store.list_rows(history=True)


# ---------------------------------------------------------------------------
# 扉
# ---------------------------------------------------------------------------


async def test_page_is_read_only_when_allowlist_empty(client, store):
    row = await _candidate(store)
    body = client.get("/dashboard/precedents", headers=_headers()).text
    assert row["precedent_id"] in body
    assert "precedents.approver_logins" in body
    assert f"/dashboard/precedents/{row['precedent_id']}/approve" not in body


async def test_post_refused_when_allowlist_empty(client, store):
    row = await _candidate(store)
    r = client.post(
        f"/dashboard/precedents/{row['precedent_id']}/approve",
        data={"expected_rev": str(row["rev"])},
        headers=_headers(),
    )
    assert r.status_code == 403
    assert len(await _rows(store)) == 1


async def test_post_refused_for_login_not_on_list(client, store, approvers):
    approvers(APPROVER)
    row = await _candidate(store)
    for headers in (_headers("someone@example.com"), _headers(None)):
        r = client.post(
            f"/dashboard/precedents/{row['precedent_id']}/approve",
            data={"expected_rev": str(row["rev"])},
            headers=headers,
        )
        assert r.status_code == 403
    assert len(await _rows(store)) == 1


async def test_cross_site_post_refused_even_for_approver(client, store, approvers):
    approvers(APPROVER)
    row = await _candidate(store)
    r = client.post(
        f"/dashboard/precedents/{row['precedent_id']}/approve",
        data={"expected_rev": str(row["rev"])},
        headers=_headers(site="cross-site"),
    )
    assert r.status_code == 403
    assert len(await _rows(store)) == 1


async def test_approver_sees_forms_with_expected_rev(client, store, approvers):
    approvers(APPROVER)
    row = await _candidate(store)
    body = client.get("/dashboard/precedents", headers=_headers()).text
    assert f"/dashboard/precedents/{row['precedent_id']}/approve" in body
    assert f"/dashboard/precedents/{row['precedent_id']}/reject" in body
    assert f"/dashboard/precedents/{row['precedent_id']}/edit_approve" in body
    assert 'name="expected_rev" value="1"' in body


# ---------------------------------------------------------------------------
# 操作
# ---------------------------------------------------------------------------


async def test_approve_records_login_and_door(client, store, approvers):
    approvers(APPROVER)
    row = await _candidate(store)
    r = client.post(
        f"/dashboard/precedents/{row['precedent_id']}/approve",
        data={"expected_rev": "1"},
        headers=_headers(),
        follow_redirects=False,
    )
    assert r.status_code == 303
    cur = await store.current(row["precedent_id"])
    assert cur["status"] == dp.STATUS_ACTIVE
    assert cur["approved_by"] == APPROVER
    assert cur["approved_via"] == pv.APPROVED_VIA == "dashboard_tailnet"
    assert cur["approved_at"]
    # 根拠は承認で消えない (B1 の修正が web の経路でも保たれる)。
    assert cur["basis_msg_id"] == "msg-b"


async def test_edit_approve_bumps_version_and_validates(client, store, approvers):
    approvers(APPROVER)
    row = await _candidate(store)
    url = f"/dashboard/precedents/{row['precedent_id']}/edit_approve"
    form = {
        "expected_rev": "1",
        "kind": dp.KIND_NO_ASK,
        "narrows": dp.NARROWS_RULE_2,
        "principle": "テストのケースや回数を足すだけなら聞かない。",
        "applies_when": "ケースを足す\n回数を足す",
        "does_not_apply_when": "裁定の要件を外す",
        "projects": "spirrow-mindwire\nspirrow-magickit",
    }
    bad = client.post(url, data={**form, "narrows": "rule_1"}, headers=_headers())
    assert bad.status_code == 400
    assert len(await _rows(store)) == 1
    ok = client.post(url, data=form, headers=_headers(), follow_redirects=False)
    assert ok.status_code == 303
    cur = await store.current(row["precedent_id"])
    assert cur["status"] == dp.STATUS_ACTIVE
    assert cur["version"] == 2
    assert cur["applies_when"] == ["ケースを足す", "回数を足す"]
    assert cur["projects"] == ["spirrow-mindwire", "spirrow-magickit"]


async def test_reject_withdraw_promote(client, store, approvers):
    approvers(APPROVER)
    a = await _candidate(store)
    b = await _candidate(store)
    assert client.post(
        f"/dashboard/precedents/{a['precedent_id']}/reject",
        data={"expected_rev": "1"}, headers=_headers(), follow_redirects=False,
    ).status_code == 303
    assert (await store.current(a["precedent_id"]))["status"] == dp.STATUS_REJECTED
    client.post(
        f"/dashboard/precedents/{b['precedent_id']}/approve",
        data={"expected_rev": "1"}, headers=_headers(), follow_redirects=False,
    )
    assert client.post(
        f"/dashboard/precedents/{b['precedent_id']}/promote",
        data={"expected_rev": "2"}, headers=_headers(), follow_redirects=False,
    ).status_code == 303
    assert (await store.current(b["precedent_id"]))["status"] == dp.STATUS_PROMOTED
    # 終わりの状態からは移れない。
    r = client.post(
        f"/dashboard/precedents/{b['precedent_id']}/withdraw",
        data={"expected_rev": "3"}, headers=_headers(),
    )
    assert r.status_code == 409


async def test_stale_expected_rev_is_refused(client, store, approvers):
    approvers(APPROVER)
    row = await _candidate(store)
    r = client.post(
        f"/dashboard/precedents/{row['precedent_id']}/approve",
        data={"expected_rev": "0"},
        headers=_headers(),
    )
    assert r.status_code == 409
    assert (await store.current(row["precedent_id"]))["status"] == dp.STATUS_CANDIDATE
    missing = client.post(
        f"/dashboard/precedents/{row['precedent_id']}/approve",
        data={"expected_rev": ""},
        headers=_headers(),
    )
    assert missing.status_code == 400


async def test_approval_at_limit_refused_via_web(client, store, approvers, monkeypatch):
    approvers(APPROVER)
    monkeypatch.setattr(pw, "_max_active", lambda: 30)
    for _ in range(30):
        c = await _candidate(store)
        await pw.transition(
            precedent_id=c["precedent_id"], expected_rev=1, to_status=dp.STATUS_ACTIVE,
            approver=APPROVER, approved_via=pv.APPROVED_VIA,
        )
    extra = await _candidate(store)
    r = client.post(
        f"/dashboard/precedents/{extra['precedent_id']}/approve",
        data={"expected_rev": "1"},
        headers=_headers(),
    )
    assert r.status_code == 409
    assert (await store.current(extra["precedent_id"]))["status"] == dp.STATUS_CANDIDATE


async def test_unknown_action_refused(client, store, approvers):
    approvers(APPROVER)
    row = await _candidate(store)
    r = client.post(
        f"/dashboard/precedents/{row['precedent_id']}/delete",
        data={"expected_rev": "1"},
        headers=_headers(),
    )
    assert r.status_code == 400
    assert len(await _rows(store)) == 1


# ---------------------------------------------------------------------------
# 表示
# ---------------------------------------------------------------------------


async def test_page_shows_full_text_basis_link_and_quote(client, store):
    row = await _candidate(store)
    body = client.get("/dashboard/precedents").text
    assert "テストのケースを足すだけなら聞かない。" in body
    assert "既存のテストにケースを足す" in body
    assert "人が裁定で決めた要件を外す" in body
    assert "spirrow-mindwire" in body
    assert "聞かなくてよかった。" in body
    assert "thread=T-basis#msg-b" in body
    assert row["precedent_id"] in body


async def test_diff_against_previous_version(store):
    row = await _candidate(store)
    edited = await store.append(
        precedent_id=row["precedent_id"], expected_rev=1, status=dp.STATUS_CANDIDATE,
        content=_content(principle="新しい原則。"), fields={},
        max_active=dp.DEFAULT_MAX_ACTIVE,
    )
    history = await store.list_rows(history=True)
    diff = pv.diff_against_previous_version(edited, history)
    assert diff == [
        {"field": "principle", "before": "テストのケースを足すだけなら聞かない。",
         "after": "新しい原則。"}
    ]
    assert pv.diff_against_previous_version(row, [row]) == []
    # projects だけの変更 (version は増えない) も差分に出る。
    widened = await store.append(
        precedent_id=row["precedent_id"], expected_rev=2, status=dp.STATUS_CANDIDATE,
        content=_content(principle="新しい原則。", projects=["spirrow-mindwire", "x"]),
        fields={}, max_active=dp.DEFAULT_MAX_ACTIVE,
    )
    assert widened["version"] == 2
    diff = pv.diff_against_previous_version(widened, await store.list_rows(history=True))
    fields = {d["field"] for d in diff}
    assert "projects" in fields and "principle" in fields


async def test_diff_version_one_projects_change(store):
    row = await _candidate(store)
    widened = await store.append(
        precedent_id=row["precedent_id"], expected_rev=1, status=dp.STATUS_CANDIDATE,
        content=_content(projects=["spirrow-mindwire", "x"]),
        fields={}, max_active=dp.DEFAULT_MAX_ACTIVE,
    )
    assert widened["version"] == 1
    diff = pv.diff_against_previous_version(widened, await store.list_rows(history=True))
    assert diff == [
        {"field": "projects", "before": row["projects"], "after": widened["projects"]}
    ]
