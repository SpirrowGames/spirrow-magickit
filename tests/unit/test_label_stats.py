"""ラベルの集計と根本対応の台帳 — A2 (A-4 / A-5).

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``。
正本: Bohr 設計 v1 (msg-2312) A-4/A-5、v2 (msg-2314) A-5 改 / A-4 改、v3
(msg-2316) A-5 改 2、A2 の lane (msg-2385)。go は msg-2317 と msg-2385 への支持。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiosqlite
import pytest

from magickit.core.remediation_ledger import RemediationLedgerStore
from magickit.web import escalation_labels as el
from magickit.web import label_stats as ls
from tests.unit.test_escalation_labels import PROJECT, THREAD, _request, put_material

JST = ls.JST
#: W0 の月曜 (2026-11-02 は月曜)。
W0 = date(2026, 11, 2)


def at(week_offset: int, day: int = 2, hour: int = 12) -> str:
    """W0 から ``week_offset`` 週の (月曜 + day) 日 hour 時 JST を UTC の ISO で。"""
    d = W0 + timedelta(days=7 * week_offset + day)
    ts = datetime(d.year, d.month, d.day, hour, tzinfo=JST)
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


AFTER_W2 = datetime(2026, 11, 23, tzinfo=JST)  # W2 (11-16 の週) の終わり


def head(hid: str, week: int, lane: str | None = "decision", *, project: str = PROJECT,
         stop_reason: str | None = "human", pv: bool | None = None) -> dict[str, Any]:
    return {
        "project": project, "thread_id": THREAD, "head_msg_id": hid,
        "first_seen_at": at(week), "parked_lane": lane, "stop_reason": stop_reason,
        "protocol_violation": pv, "revision": 1,
    }


_ids = iter(range(1, 10_000))


def label(hid: str, *, cause: str | None, lbl: str = el.LABEL_SHOULD_NOT_ASK,
          route: str = el.ROUTE_HUMAN_GATE, target: str | None = None,
          actor_via: str | None = el.ACTOR_VIA_DASHBOARD, labeled_week: int = 0,
          project: str = PROJECT) -> dict[str, Any]:
    return {
        "id": next(_ids), "project": project, "thread_id": THREAD,
        "target_msg_id": target or hid, "anchor_msg_id": hid, "label": lbl,
        "cause": cause, "route_at_save": route, "actor_via": actor_via,
        "labeled_at": at(labeled_week),
    }


def entry(causes=("thread_open",), routes=(), deployed=None) -> dict[str, Any]:
    return {
        "fix_ref": "spirrow-mindwire/T-fix", "rev": 1, "causes": list(causes),
        "routes": list(routes), "status": "active",
        "deployed_at": deployed if deployed is not None else at(0, day=3),
    }


def judge(heads, labels, e=None, now=AFTER_W2) -> dict[str, Any]:
    return ls.judge(e or entry(), ls.build_cards(heads, labels), now)


@pytest.fixture
def ledger_store(monkeypatch, tmp_path):
    store = RemediationLedgerStore(db_path=str(tmp_path / "ledger.db"))
    monkeypatch.setattr(ls, "_get_ledger_store", lambda: store)
    return store


# ===========================================================================
# 週と lane
# ===========================================================================


def test_week_is_jst_monday():
    # 日曜 23:30 JST は前の週、月曜 00:30 JST はその週
    sun = datetime(2026, 11, 8, 23, 30, tzinfo=JST)
    mon = datetime(2026, 11, 9, 0, 30, tzinfo=JST)
    assert ls.week_of(sun) == date(2026, 11, 2)
    assert ls.week_of(mon) == date(2026, 11, 9)
    # UTC で日曜 16:00 = JST 月曜 01:00
    assert ls.week_of(datetime(2026, 11, 8, 16, 0, tzinfo=timezone.utc)) == date(2026, 11, 9)


def test_card_lane_rules():
    lane = ls.card_lane
    assert lane({"parked_lane": "operator_work", "protocol_violation": True}) == ("decision", "decision")
    assert lane({"parked_lane": "operator_work"}) == ("operator_work", "operator_work")
    assert lane({"parked_lane": "misroute"}) == ("misroute", "misroute")
    assert lane({"parked_lane": "merge_wait"}) == ("merge_wait", "merge_wait")
    assert lane({"parked_lane": None}) == ("unknown", "unknown")
    assert lane({"parked_lane": ""}) == ("unknown", "unknown")
    assert lane({"parked_lane": "decision"}) == ("decision", "decision")
    # 知らない値: 分母は判断に 1 回、到達件数の表ではその名前のまま
    assert lane({"parked_lane": "brand_new"}) == ("decision", "brand_new")


def test_null_lane_is_unknown_not_decision_nor_operator_work():
    cards = ls.build_cards([head("h1", 0, lane=None)], [])
    [w] = ls.weekly_tables(cards)
    assert w["denominator"]["unknown"] == 1
    assert w["denominator"]["decision"] == 0
    assert w["denominator"]["operator_work"] == 0
    assert w["total"] == 1


def test_protocol_violation_with_operator_work_counts_as_decision():
    cards = ls.build_cards([head("h1", 0, lane="operator_work", pv=True)], [])
    [w] = ls.weekly_tables(cards)
    assert w["denominator"]["decision"] == 1
    assert w["denominator"]["operator_work"] == 0


def test_unknown_lane_value_counted_once_and_named_in_arrivals():
    heads = [head("h1", 1, lane="brand_new")]
    [w] = ls.weekly_tables(ls.build_cards(heads, []))
    assert w["denominator"]["decision"] == 1 and w["total"] == 1
    out = judge(heads, [])
    assert out["arrivals"] == {f"{PROJECT} / brand_new": [0, 0, 0, 0, 0, 1, 0]}


# ===========================================================================
# 週の表
# ===========================================================================


def test_weekly_tables_cause_route_label():
    heads = [
        head("h1", 0), head("h2", 0, lane="operator_work"), head("h3", 0),
        head("h4", 0),
    ]
    labels = [
        label("h1", cause="thread_open"),
        label("h2", cause="readonly_check", lbl=el.LABEL_BORDERLINE, route=el.ROUTE_NEXT_HUMAN),
        label("h3", cause=None, actor_via=None),  # 列の導入前
    ]
    [w] = ls.weekly_tables(ls.build_cards(heads, labels))
    assert w["total"] == 4 and w["unlabeled"] == 1
    assert w["denominator"]["decision"] == 3 and w["denominator"]["operator_work"] == 1
    assert w["by_cause"] == {"thread_open": 1, "readonly_check": 1, "pre_cause": 1}
    assert w["by_route_cause"] == {
        "human_gate": {"thread_open": 1, "pre_cause": 1},
        "operator_work": {"readonly_check": 1},
    }
    assert w["by_cause_label"]["readonly_check"] == {"borderline": 1}
    # h2 は保存時 next_human、heads からは operator_work
    assert w["route_mismatch"] == 1


def test_null_cause_after_the_column_is_unrecorded():
    labels = [label("h1", cause=None, route=el.ROUTE_NEXT_HUMAN)]
    [w] = ls.weekly_tables(ls.build_cards([head("h1", 0)], labels))
    assert w["by_cause"] == {"unrecorded": 1}


def test_two_events_on_one_card():
    heads = [head("h1", 0)]
    first = label("h1", cause="thread_open", target="t-a")
    second = label("h1", cause="redecided", target="t-b")
    [w] = ls.weekly_tables(ls.build_cards(heads, [first, second]))
    # 分母は 1 回、表は id が最大のイベントだけ
    assert w["total"] == 1
    assert w["by_cause"] == {"redecided": 1}
    assert w["multi_event"] == 1


def test_headless_labels_are_separate():
    heads = [head("h1", 0)]
    labels = [label("h1", cause="thread_open"), label("gone", cause="redecided", labeled_week=1)]
    cards = ls.build_cards(heads, labels)
    [w] = ls.weekly_tables(cards)
    assert w["by_cause"] == {"thread_open": 1}
    [hw] = ls.headless_table(cards)
    assert hw["week"] == W0 + timedelta(days=7)
    assert hw["count"] == 1 and hw["by_cause"] == {"redecided": 1}


def test_main_tables_start_at_first_heads_week():
    cards = ls.build_cards([head("h1", 1), head("h2", 3)], [])
    assert cards.first_week == W0 + timedelta(days=7)
    assert [w["week"] for w in ls.weekly_tables(cards)] == [
        W0 + timedelta(days=21), W0 + timedelta(days=7),
    ]


# ===========================================================================
# 判定 (5 段)
# ===========================================================================


def test_judge_observing_until_w2_ends():
    heads = [head("b", -2)]
    labels = [label("b", cause="thread_open")]
    just_before = datetime(2026, 11, 22, 23, 59, tzinfo=JST)
    assert judge(heads, labels, now=just_before)["verdict"] == ls.VERDICT_OBSERVING
    assert judge(heads, labels, now=AFTER_W2)["verdict"] == ls.VERDICT_ZERO_TWO_WEEKS


def test_judge_no_baseline():
    heads = [head("a", 1)]
    labels = [label("a", cause="thread_open")]
    assert judge(heads, labels)["verdict"] == ls.VERDICT_NO_BASELINE


def test_judge_not_effective():
    heads = [head("b", -1), head("a", 2)]
    labels = [label("b", cause="thread_open"), label("a", cause="thread_open")]
    out = judge(heads, labels)
    assert out["verdict"] == ls.VERDICT_NOT_EFFECTIVE
    assert [w["target"] for w in out["weeks"]] == [0, 0, 0, 1, 0, 0, 1]


def test_judge_provisional_with_labelled_null_cause_only():
    # W1 にラベル済みで cause が NULL のカードだけ → 暫定
    heads = [head("b", -3), head("a", 1)]
    labels = [label("b", cause="thread_open"), label("a", cause=None, route=el.ROUTE_NEXT_HUMAN)]
    out = judge(heads, labels)
    assert out["verdict"] == ls.VERDICT_PROVISIONAL
    assert out["weeks"][5]["unknown"] == 1


def test_judge_provisional_with_unlabelled_card():
    heads = [head("b", -3), head("a", 2)]
    out = judge(heads, [label("b", cause="thread_open")])
    assert out["verdict"] == ls.VERDICT_PROVISIONAL


def test_judge_zero_two_weeks_never_says_effective():
    heads = [head("b", -4), head("a", 1)]
    labels = [label("b", cause="thread_open"), label("a", cause="redecided")]
    out = judge(heads, labels)
    assert out["verdict"] == ls.VERDICT_ZERO_TWO_WEEKS
    assert out["notice"] == ls.ZERO_TWO_WEEKS_NOTICE
    assert "効いた" not in ls.VERDICT_DISPLAY.values()
    assert all("効いた" != v for v in ls.VERDICT_DISPLAY.values())


def test_judge_routes_filter():
    # 受け持つ route の外の対象 cause は数えない
    heads = [head("b", -1), head("a", 1, lane="operator_work")]
    labels = [label("b", cause="thread_open"), label("a", cause="thread_open")]
    out = judge(heads, labels, entry(routes=["human_gate"]))
    assert out["verdict"] == ls.VERDICT_ZERO_TWO_WEEKS


def test_judge_without_deploy_date():
    out = judge([head("a", 0)], [], entry(deployed=""))
    assert out["verdict"] == ls.VERDICT_NO_DEPLOY_DATE


def test_arrivals_table_by_project_and_lane():
    heads = [
        head("a", -4), head("b", -1, lane="operator_work"), head("c", -1, lane="operator_work"),
        head("d", 2, lane=None, project="other"), head("e", 3),  # W3 は範囲外
    ]
    out = judge(heads, [])
    assert out["arrivals"] == {
        f"{PROJECT} / decision": [1, 0, 0, 0, 0, 0, 0],
        f"{PROJECT} / operator_work": [0, 0, 0, 2, 0, 0, 0],
        "other / unknown": [0, 0, 0, 0, 0, 0, 1],
    }


# ===========================================================================
# 今の材料を更新しても、過去の週は動かない (msg-2384 / msg-2385)
# ===========================================================================


async def _backdate(store_factory, head_msg_id: str, iso: str) -> None:
    async with aiosqlite.connect(store_factory().db_path) as conn:
        await conn.execute(
            "UPDATE decision_material_heads SET first_seen_at = ? WHERE head_msg_id = ?",
            (iso, head_msg_id),
        )
        await conn.commit()


@pytest.mark.asyncio
async def test_current_material_does_not_move_past_weeks(
    isolated_material_store, isolated_label_store, ledger_store
):
    await put_material(isolated_material_store, "msg-2", parked_lane="decision", stop_reason="human")
    await _backdate(isolated_material_store, "msg-2", at(-1))
    await isolated_label_store().append({
        "project": PROJECT, "thread_id": THREAD, "target_msg_id": "msg-2",
        "anchor_msg_id": "msg-2", "label": el.LABEL_SHOULD_NOT_ASK,
        "snapshot_source": el.SNAPSHOT_ABSENT, "route_at_save": el.ROUTE_HUMAN_GATE,
        "cause": "thread_open", "actor_via": el.ACTOR_VIA_DASHBOARD,
    })
    await ledger_store.append({
        "fix_ref": "spirrow-mindwire/T-fix", "causes": ["thread_open"], "routes": [],
        "deployed_at": at(0, day=3), "deployed_at_source": "manual", "status": "active",
    })
    before = await ls.build_stats(now=AFTER_W2)
    # 今の材料を operator_work の relay head に PUT し直す (今の週)
    await put_material(isolated_material_store, "msg-3", parked_lane="operator_work", stop_reason="human")
    after = await ls.build_stats(now=AFTER_W2)

    def past(stats):
        return [w for w in stats["weeks"] if w["week"] == W0 - timedelta(days=7)]

    assert past(before) == past(after)
    [pw] = past(after)
    assert pw["denominator"]["decision"] == 1 and pw["denominator"]["operator_work"] == 0
    assert pw["by_cause"] == {"thread_open": 1}
    [jb], [ja] = before["judgements"], after["judgements"]
    assert jb["verdict"] == ja["verdict"] == ls.VERDICT_ZERO_TWO_WEEKS
    assert jb["weeks"] == ja["weeks"]


# ===========================================================================
# 台帳 (A-4)
# ===========================================================================

DASH = {"actor_via": el.ACTOR_VIA_DASHBOARD, "actor_email": "takahito@example"}


@pytest.mark.asyncio
async def test_ledger_validation(ledger_store):
    w = ls.write_ledger
    assert (await w(actor=DASH, fix_ref="nope", causes=["thread_open"]))[1] == ls.ERR_LEDGER_FIX_REF
    assert (await w(actor=DASH, fix_ref="p/T-x", causes=[]))[1] == ls.ERR_LEDGER_CAUSES
    assert (await w(actor=DASH, fix_ref="p/T-x", causes=["bogus"]))[1] == ls.ERR_LEDGER_CAUSES
    assert (await w(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                    routes=[el.ROUTE_NEXT_HUMAN]))[1] == ls.ERR_LEDGER_ROUTES
    assert (await w(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                    status="gone"))[1] == ls.ERR_LEDGER_STATUS
    assert (await w(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                    deploy_request_id="abc", deployed_on="2026-11-05"))[1] == ls.ERR_LEDGER_DEPLOY_DATE
    assert (await w(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                    deployed_on="11/05"))[1] == ls.ERR_LEDGER_DEPLOY_DATE
    assert await ledger_store.list_rows(history=True) == []
    row, err = await w(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                       routes=["operator_work"], deployed_on="2026-11-05")
    assert err is None
    assert row["rev"] == 1 and row["deployed_at_source"] == "manual"
    # 2026-11-05 00:00 JST
    assert row["deployed_at"] == "2026-11-04T15:00:00Z"
    assert row["actor_email"] == "takahito@example"


@pytest.mark.asyncio
async def test_ledger_is_append_only_with_revisions(ledger_store):
    await ls.write_ledger(actor=DASH, fix_ref="p/T-x", causes=["thread_open"])
    await ls.write_ledger(actor=DASH, fix_ref="p/T-x", causes=["thread_open"], status="retired")
    hist = await ledger_store.list_rows(history=True)
    assert [r["rev"] for r in hist] == [1, 2]
    [cur] = await ledger_store.list_rows()
    assert cur["rev"] == 2 and cur["status"] == "retired"


@pytest.mark.asyncio
async def test_ledger_deploy_date_from_deploy_record(ledger_store, monkeypatch):
    records = {
        "ok1": SimpleNamespace(status="succeeded", finished_at="2026-11-05T03:00:00Z"),
        "run1": SimpleNamespace(status="running", finished_at=None),
    }

    class Store:
        def load(self, rid):
            return records[rid]

    monkeypatch.setattr(ls, "_get_deploy_store", lambda: Store())
    row, err = await ls.write_ledger(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                                     deploy_request_id="ok1")
    assert err is None
    assert (row["deployed_at"], row["deployed_at_source"], row["deploy_request_id"]) == (
        "2026-11-05T03:00:00Z", "deploy_record", "ok1",
    )
    assert (await ls.write_ledger(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                                  deploy_request_id="run1"))[1] == ls.ERR_LEDGER_DEPLOY_NOT_SUCCEEDED
    assert (await ls.write_ledger(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                                  deploy_request_id="missing"))[1] == ls.ERR_LEDGER_DEPLOY_UNKNOWN


@pytest.mark.asyncio
async def test_dashboard_ledger_post_and_page(isolated_material_store, isolated_label_store, ledger_store):
    resp = await _request(
        "POST", "/dashboard/decisions/label-stats",
        data={"fix_ref": "spirrow-mindwire/T-fix", "causes": ["thread_open"],
              "deployed_on": "2026-11-05", "status": "active"},
        headers={"tailscale-user-login": "Takahito@Example"},
    )
    assert resp.status_code == 303
    [row] = await ledger_store.list_rows()
    assert row["actor_via"] == el.ACTOR_VIA_DASHBOARD
    page = await _request("GET", "/dashboard/decisions/label-stats?saved=1")
    assert page.status_code == 200
    assert "spirrow-mindwire/T-fix" in page.text
    bad = await _request("POST", "/dashboard/decisions/label-stats",
                         data={"fix_ref": "x", "causes": ["thread_open"]})
    assert bad.status_code == 400
    assert ls.LEDGER_ERROR_MESSAGES[ls.ERR_LEDGER_FIX_REF] in bad.text.replace("&lt;", "<").replace("&gt;", ">")


@pytest.mark.asyncio
async def test_ledger_deploy_date_window_boundaries(ledger_store):
    """W-4 の月曜と W2 の終わり (排他) が ``date`` の範囲に収まる日付だけ受ける。

    0001-01-01 は月曜。0001-01-29 の週の W-4 は 0001-01-01 で最初の可。
    9999-12-12 (日) の週の W2 の終わりは 9999-12-27、9999-12-13 (月) からは
    10000 年に入る。
    """
    w = ls.write_ledger
    for day in ("0001-01-01", "0001-01-28", "9999-12-13", "9999-12-31"):
        assert (await w(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                        deployed_on=day))[1] == ls.ERR_LEDGER_DEPLOY_RANGE, day
    assert await ledger_store.list_rows(history=True) == []
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    for day in ("0001-01-29", "9999-12-12"):
        row, err = await w(actor=DASH, fix_ref=f"p/T-{day}", causes=["thread_open"],
                           deployed_on=day)
        assert err is None, day
        verdict = ls.judge(row, ls.build_cards([], []), now)
        assert len(verdict["weeks"]) == len(ls.JUDGE_WEEKS)


@pytest.mark.asyncio
async def test_ledger_deploy_record_out_of_range_rejected(ledger_store, monkeypatch):
    class Store:
        def load(self, rid):
            return SimpleNamespace(status="succeeded", finished_at="9999-12-31T00:00:00Z")

    monkeypatch.setattr(ls, "_get_deploy_store", lambda: Store())
    assert (await ls.write_ledger(actor=DASH, fix_ref="p/T-x", causes=["thread_open"],
                                  deploy_request_id="far"))[1] == ls.ERR_LEDGER_DEPLOY_RANGE
    assert await ledger_store.list_rows(history=True) == []


@pytest.mark.asyncio
async def test_dashboard_out_of_range_deploy_date_keeps_page_up(
    isolated_material_store, isolated_label_store, ledger_store
):
    ok = await _request(
        "POST", "/dashboard/decisions/label-stats",
        data={"fix_ref": "spirrow-mindwire/T-fix", "causes": ["thread_open"],
              "deployed_on": "2026-11-05", "status": "active"},
        headers={"tailscale-user-login": "Takahito@Example"},
    )
    assert ok.status_code == 303
    bad = await _request(
        "POST", "/dashboard/decisions/label-stats",
        data={"fix_ref": "spirrow-mindwire/T-far", "causes": ["thread_open"],
              "deployed_on": "9999-12-31", "status": "active"},
        headers={"tailscale-user-login": "Takahito@Example"},
    )
    assert bad.status_code == 400
    assert ls.LEDGER_ERROR_MESSAGES[ls.ERR_LEDGER_DEPLOY_RANGE] in bad.text
    assert [r["fix_ref"] for r in await ledger_store.list_rows()] == ["spirrow-mindwire/T-fix"]
    page = await _request("GET", "/dashboard/decisions/label-stats")
    assert page.status_code == 200
    assert "spirrow-mindwire/T-fix" in page.text


# ===========================================================================
# OAuth 版の MCP だけに出す (A-4 改)
# ===========================================================================


def _tool_names(mcp) -> set[str]:
    import asyncio

    tools = asyncio.run(mcp.get_tools()) if hasattr(mcp, "get_tools") else {}
    return set(tools)


def test_ledger_tool_absent_without_auth():
    from fastmcp import FastMCP

    from magickit.mcp.tools import remediation_ledger

    closed = FastMCP(name="loop")
    remediation_ledger.register_tools(closed, SimpleNamespace(), allow_write=False)
    assert not any("ledger" in n for n in _tool_names(closed))
    opened = FastMCP(name="oauth")
    remediation_ledger.register_tools(opened, SimpleNamespace(), allow_write=True)
    assert "remediation_ledger_write" in _tool_names(opened)


def _access_token(claims: dict[str, Any]):
    from fastmcp.server.auth.auth import AccessToken

    return AccessToken(token="t", client_id="client-f", scopes=[], claims=claims)


async def _call_tool(get_access_token) -> dict[str, Any]:
    from fastmcp import Client, FastMCP

    import fastmcp.server.dependencies as deps
    from magickit.mcp.tools import remediation_ledger

    mcp = FastMCP(name="oauth")
    remediation_ledger.register_tools(mcp, SimpleNamespace(), allow_write=True)
    with patch.object(deps, "get_access_token", get_access_token):
        async with Client(mcp) as c:
            out = await c.call_tool(
                "remediation_ledger_write",
                {"fix_ref": "p/T-x", "causes": ["thread_open"], "deployed_on": "2026-11-05"},
            )
    return out.data


@pytest.mark.asyncio
async def test_ledger_tool_records_the_token_subject(ledger_store):
    token = _access_token({"sub": "sub-9", "email": "fermi@example.com"})
    out = await _call_tool(lambda: token)
    assert out["ok"] is True, out
    [row] = await ledger_store.list_rows()
    assert (row["actor_via"], row["actor_sub"], row["actor_client_id"]) == (
        el.ACTOR_VIA_MCP_OAUTH, "sub-9", "client-f",
    )


def _raise_no_context():
    raise RuntimeError("no active HTTP request")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "get_access_token",
    [
        pytest.param(lambda: _access_token({"email": "x@example.com"}), id="token-without-sub"),
        pytest.param(lambda: None, id="no-token"),
        pytest.param(_raise_no_context, id="token-context-unavailable"),
    ],
)
async def test_ledger_tool_refuses_without_verified_subject(ledger_store, get_access_token):
    out = await _call_tool(get_access_token)
    assert out["ok"] is False and out["error_type"] == el.ERR_ACTOR_UNVERIFIED
    assert await ledger_store.list_rows(history=True) == []


# ===========================================================================
# ラベルの fix_ref (A-4)
# ===========================================================================


def test_label_fix_ref_shape():
    assert el.FIX_REF_RE.fullmatch("spirrow-mindwire/T-enforce-develop")
    assert not el.FIX_REF_RE.fullmatch("spirrow-mindwire")
    assert not el.FIX_REF_RE.fullmatch("a/b/c")
    assert not el.FIX_REF_RE.fullmatch("/T-x")


@pytest.mark.asyncio
async def test_label_page_stores_fix_ref(isolated_material_store, isolated_label_store):
    from tests.unit.test_escalation_labels import esc, fake_adapter, label_post, m

    msgs = [m("msg-1", "Bohr", "x\n\nNEXT: Einstein"), esc("msg-2")]
    await put_material(isolated_material_store, "msg-2")
    bad = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2", "_esc_fix_ref": "not-a-ref",
    })
    assert bad.status_code == 400
    assert await isolated_label_store().history(
        project=PROJECT, thread_id=THREAD, target_msg_id="msg-2"
    ) == []
    ok = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2",
        "_esc_fix_ref": "spirrow-mindwire/T-fix",
    })
    assert ok.status_code == 303, ok.text
    # fix_ref だけを変えた送信も書く (no-op にしない)
    again = await label_post(fake_adapter(msgs), {
        "_esc_label": el.LABEL_SHOULD_ASK, "_esc_target": "msg-2",
        "_esc_fix_ref": "spirrow-mindwire/T-other",
    })
    assert again.status_code == 303
    rows = await isolated_label_store().history(
        project=PROJECT, thread_id=THREAD, target_msg_id="msg-2"
    )
    assert [r["fix_ref"] for r in rows] == ["spirrow-mindwire/T-fix", "spirrow-mindwire/T-other"]
