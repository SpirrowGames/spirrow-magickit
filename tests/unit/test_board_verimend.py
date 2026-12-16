"""verimend ``GET /attention`` on the やること board.

spirrow-magickit/T-verimend-attention-board-cards (parent: spirrow-verimend/
T-verimend-m4-nightly-operation). Scope: msg-548 (s2) with the msg-550
correction; tests are msg-502 / msg-504 / msg-506's lists plus msg-550's.

The fake status API below mirrors verimend's contract at ``0d47562``
(``verimend.app.attention_now``): an offset-less ``closed_since`` is 422, a
missing DB is 404, and a closed episode is returned only when
``closed_at >= closed_since``. The board's one claim tested here: a verimend
row reaches 完了 **only** when this response returned its episode as closed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from magickit.config import Settings
from magickit.core import board_lanes
from magickit.core.board_lanes import BoardLaneStore, SeenItem
from magickit.deploy import records
from magickit.web import board, board_verimend

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
URL = "http://verimend.test"

_clock = {"now": NOW}


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        now = _clock["now"]
        return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _one_clock(monkeypatch):
    """``board_lanes`` stamps rows from its own clock; keep it on the test's."""
    _clock["now"] = NOW
    monkeypatch.setattr(board_lanes, "datetime", _Clock)
    store = AsyncMock()
    store.list_requests = lambda **_: []
    monkeypatch.setattr(records, "get_store", lambda: store)


class FakeVerimend:
    def __init__(self) -> None:
        self.open: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        self.stuck: list[dict[str, Any]] = []
        self.stale: dict[str, Any] = {
            "enabled": False, "threshold_h": None, "last_started_at": "x",
            "hours_since": 1.0, "exceeded": False,
        }
        self.status = 200
        self.body: Any = None
        self.raise_error = False
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raise_error:
            raise httpx.ConnectError("refused", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "no run recorded"})
        if self.body is not None:
            return httpx.Response(200, json=self.body)
        since = datetime.fromisoformat(request.url.params["closed_since"])
        if since.tzinfo is None:
            return httpx.Response(422, json={"detail": "closed_since needs a UTC offset"})
        closed = [e for e in self.closed if datetime.fromisoformat(e["closed_at"]) >= since]
        return httpx.Response(
            200,
            json={
                "episodes": {"open": self.open, "closed": closed},
                "stuck": {"threshold_h": 6.0, "runs": self.stuck},
                "stale": self.stale,
            },
        )


def ep(
    reason, start, last=None, *, closed_by=None, closed_at=None, unknown_after=0,
    **last_positive,
):
    return {
        "reason": reason,
        "episode_id": f"{reason}:{start}",
        "start_run_id": start,
        "last_positive_run_id": last if last is not None else start,
        "unknown_after": unknown_after,
        "closed_by_run_id": closed_by,
        "closed_at": closed_at,
        "last_positive": {"run_id": last or start, **last_positive},
    }


@pytest.fixture
def fake(monkeypatch) -> FakeVerimend:
    fake = FakeVerimend()
    monkeypatch.setattr(board_verimend, "_transport", httpx.MockTransport(fake.handler))
    return fake


def _adapter():
    adapter = AsyncMock()
    adapter.list_project_summaries.return_value = {"items": []}
    return adapter


def _settings(db_path, **kw) -> Settings:
    kw.setdefault("board_verimend_url", URL)
    return Settings(db_path=db_path, **kw)


async def _collect(db_path, *, now=NOW, **kw):
    _clock["now"] = now
    with patch.object(board, "ChatroomAdapter", return_value=_adapter()):
        return await board.collect(_settings(db_path, **kw), now=now)


def _verimend_cards(ctx):
    return [c for c in ctx["items"] if c.kind == "verimend"]


def _verimend_done(ctx):
    return {c.key: c for c in ctx["done"] if c.kind == "verimend"}


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# --- what is read ------------------------------------------------------------


@pytest.mark.asyncio
async def test_closed_since_is_sent_with_a_utc_offset(temp_db_path, fake):
    ctx = await _collect(temp_db_path, board_done_days=7)
    assert len(fake.requests) == 1  # read once per render
    sent = fake.requests[0].url.params["closed_since"]
    assert sent.endswith("+00:00")
    assert datetime.fromisoformat(sent) == NOW - timedelta(days=7)
    assert board_verimend.UNREADABLE_NOTICE not in ctx["notices"]


@pytest.mark.asyncio
async def test_an_empty_url_reads_nothing_and_says_nothing(temp_db_path, fake):
    await BoardLaneStore(db_path=temp_db_path).touch_seen(
        [SeenItem(item_key="verimend:run_status:3", kind="verimend", title="t")]
    )
    ctx = await _collect(temp_db_path, board_verimend_url="")
    assert fake.requests == []
    assert not any("verimend" in n for n in ctx["notices"])
    assert _verimend_done(ctx) == {}


# --- cards -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_card_per_open_episode_keyed_by_reason_and_start(temp_db_path, fake):
    fake.open = [
        ep("run_status", 11, 13, unknown_after=2),
        ep("findings_only", 12, findings_only=3, escalation_file="escalation-12.md"),
    ]
    cards = _verimend_cards(await _collect(temp_db_path))
    assert {c.key for c in cards} == {"verimend:run_status:11", "verimend:findings_only:12"}
    for card in cards:
        assert card.fingerprint == card.key
        assert card.inbox_type == board.INBOX_HUMAN_TASK
    run_status = next(c for c in cards if c.key == "verimend:run_status:11")
    assert "run 11〜13 で陽性" in run_status.note
    assert "run 13 より後の 2 件は判定不能" in run_status.note
    findings = next(c for c in cards if c.key == "verimend:findings_only:12")
    assert "findings 3 件" in findings.note and "escalation-12.md" in findings.note


@pytest.mark.asyncio
async def test_an_unknown_reason_is_shown_verbatim(temp_db_path, fake):
    fake.open = [ep("brand_new_reason", 5)]
    (card,) = _verimend_cards(await _collect(temp_db_path))
    assert card.title == "verimend: brand_new_reason"


@pytest.mark.asyncio
async def test_a_precision_gate_episode_is_labelled_and_the_rest_still_read(temp_db_path, fake):
    """spirrow-verimend msg-769 Obj-26-5: ``precision_gate`` gets a Japanese title,
    and a response carrying it next to known reasons is not dropped all-or-nothing."""
    assert board_verimend.reason_label("precision_gate") == "精度ゲートで停止（基準未満 / 判定不能）"
    fake.open = [ep("precision_gate", 20), ep("run_status", 21)]
    ctx = await _collect(temp_db_path)
    assert board_verimend.UNREADABLE_NOTICE not in ctx["notices"]
    titles = {c.key: c.title for c in _verimend_cards(ctx)}
    assert titles == {
        "verimend:precision_gate:20": "verimend: 精度ゲートで停止（基準未満 / 判定不能）",
        "verimend:run_status:21": "verimend: run が失敗 / 一部失敗",
    }


@pytest.mark.asyncio
async def test_the_lane_survives_while_the_episode_stays_open(temp_db_path, fake):
    """msg-502: inside an episode the fingerprint does not move, so the lane holds."""
    fake.open = [ep("run_status", 11)]
    await _collect(temp_db_path)
    await BoardLaneStore(db_path=temp_db_path).set_lane(
        item_key="verimend:run_status:11", lane="doing",
        fingerprint="verimend:run_status:11", actor=None,
    )
    # A later positive and an undeterminable run extend the same episode.
    fake.open = [ep("run_status", 11, 13, unknown_after=1)]
    (card,) = _verimend_cards(await _collect(temp_db_path, now=NOW + timedelta(days=1)))
    assert card.lane == "doing"
    assert card.changed is False


@pytest.mark.asyncio
async def test_an_abandoned_run_leaves_an_open_escalation_error_card_beside_it(
    temp_db_path, fake
):
    """msg-550: abandoned is unknown for escalation_*, so the open episode stays."""
    fake.open = [ep("escalation_error", 20)]
    await _collect(temp_db_path)
    fake.open = [ep("escalation_error", 20, unknown_after=1), ep("abandoned", 21)]
    ctx = await _collect(temp_db_path, now=NOW + timedelta(hours=1))
    assert {c.key for c in _verimend_cards(ctx)} == {
        "verimend:escalation_error:20", "verimend:abandoned:21",
    }
    assert "verimend:escalation_error:20" not in _verimend_done(ctx)


# --- 完了: the allowlist -----------------------------------------------------


@pytest.mark.asyncio
async def test_an_episode_closed_between_renders_reaches_done(temp_db_path, fake):
    """msg-502 Obj-17-3: run 10 negative, 11 positive, 12 negative, none of it drawn."""
    fake.closed = [ep("run_status", 11, closed_by=12, closed_at=_iso(NOW - timedelta(hours=2)))]
    ctx = await _collect(temp_db_path)
    assert _verimend_cards(ctx) == []
    done = _verimend_done(ctx)
    assert done["verimend:run_status:11"].reason == "run 11 で陽性 → run 12 で陰性を確認"


@pytest.mark.asyncio
async def test_a_drawn_card_moves_to_done_when_its_episode_closes(temp_db_path, fake):
    fake.open = [ep("too_many_prs", 11, 13)]
    await _collect(temp_db_path)
    fake.open = []
    fake.closed = [
        ep("too_many_prs", 11, 13, closed_by=14, closed_at=_iso(NOW + timedelta(hours=1)))
    ]
    ctx = await _collect(temp_db_path, now=NOW + timedelta(hours=2))
    assert _verimend_cards(ctx) == []
    done = _verimend_done(ctx)
    assert done["verimend:too_many_prs:11"].reason == "run 11〜13 で陽性 → run 14 で陰性を確認"
    assert done["verimend:too_many_prs:11"].title == "verimend: PR 草稿がしきい値を超えた"


@pytest.mark.asyncio
async def test_gone_rows_outside_the_allowlist_never_reach_done(temp_db_path, fake):
    """positive → unknown, positive → vanished, and a stale seen row: none is 完了."""
    fake.open = [ep("run_status", 11), ep("findings_only", 12)]
    await _collect(temp_db_path)
    await BoardLaneStore(db_path=temp_db_path).touch_seen(
        [SeenItem(item_key="verimend:abandoned:3", kind="verimend", title="old")]
    )
    # run_status: the next run was undeterminable -> verimend keeps it open.
    # findings_only: gone from the response without being returned as closed.
    fake.open = [ep("run_status", 11, unknown_after=1)]
    ctx = await _collect(temp_db_path, now=NOW + timedelta(hours=1))
    assert [c.key for c in _verimend_cards(ctx)] == ["verimend:run_status:11"]
    assert _verimend_done(ctx) == {}


@pytest.mark.asyncio
async def test_unreadable_status_keeps_verimend_out_of_done_and_keeps_the_lane(
    temp_db_path, fake
):
    fake.open = [ep("run_status", 11)]
    fake.closed = [ep("abandoned", 9, closed_by=10, closed_at=_iso(NOW - timedelta(days=1)))]
    first = await _collect(temp_db_path)
    assert "verimend:abandoned:9" in _verimend_done(first)
    store = BoardLaneStore(db_path=temp_db_path)
    await store.set_lane(
        item_key="verimend:run_status:11", lane="doing",
        fingerprint="verimend:run_status:11", actor=None,
    )

    for broken in ("404", "500", "refused", "malformed"):
        fake.status, fake.raise_error, fake.body = 200, False, None
        if broken == "404":
            fake.status = 404  # no DB: the same as unreadable (Bohr, msg-548)
        elif broken == "500":
            fake.status = 500
        elif broken == "refused":
            fake.raise_error = True
        else:
            fake.body = {"episodes": {"open": []}}  # no "closed": not "0 closed"
        ctx = await _collect(temp_db_path, now=NOW + timedelta(minutes=5))
        assert board_verimend.UNREADABLE_NOTICE in ctx["notices"], broken
        assert _verimend_cards(ctx) == [], broken
        assert _verimend_done(ctx) == {}, broken
        assert (await store.read_lanes())["verimend:run_status:11"]["lane"] == "doing"

    fake.status, fake.raise_error, fake.body = 200, False, None
    ctx = await _collect(temp_db_path, now=NOW + timedelta(minutes=10))
    (card,) = _verimend_cards(ctx)
    assert card.lane == "doing" and card.changed is False
    assert board_verimend.UNREADABLE_NOTICE not in ctx["notices"]


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied", [None, "verimend:run_status:99", 11])
@pytest.mark.parametrize("side", ["open", "closed"])
async def test_a_supplied_key_that_disagrees_is_unreadable(
    temp_db_path, fake, side, supplied
):
    # PR #157 gate round 1: {"key": x, **episode} let the response overwrite the
    # computed key; key:null then crashed collect() outside read()'s handler.
    episode = (
        ep("run_status", 11)
        if side == "open"
        else ep("abandoned", 9, closed_by=10, closed_at=_iso(NOW - timedelta(days=1)))
    )
    episode["key"] = supplied
    fake.open = [episode] if side == "open" else [ep("run_status", 12)]
    fake.closed = [episode] if side == "closed" else []
    ctx = await _collect(temp_db_path)
    assert board_verimend.UNREADABLE_NOTICE in ctx["notices"]
    assert _verimend_cards(ctx) == []
    assert _verimend_done(ctx) == {}


@pytest.mark.asyncio
async def test_a_supplied_key_that_agrees_is_accepted(temp_db_path, fake):
    episode = ep("run_status", 11)
    episode["key"] = "verimend:run_status:11"
    fake.open = [episode]
    ctx = await _collect(temp_db_path)
    (card,) = _verimend_cards(ctx)
    assert card.key == card.fingerprint == "verimend:run_status:11"
    assert board_verimend.UNREADABLE_NOTICE not in ctx["notices"]


# --- 完了: retention counts from closed_at -----------------------------------


@pytest.mark.asyncio
async def test_retention_counts_from_closed_at_not_from_when_it_was_first_drawn(
    temp_db_path, fake
):
    """msg-504: first fetched at done_days - 1 after closing, gone a day later."""
    closed_at = NOW - timedelta(days=6)
    fake.closed = [ep("run_status", 11, closed_by=12, closed_at=_iso(closed_at))]
    first = await _collect(temp_db_path, board_done_days=7)
    assert "verimend:run_status:11" in _verimend_done(first)
    # The seen row was stamped just now, so last_seen_at alone would keep it 7 more days.
    later = await _collect(
        temp_db_path, board_done_days=7, now=NOW + timedelta(days=1, seconds=1)
    )
    assert _verimend_done(later) == {}


@pytest.mark.asyncio
async def test_closed_at_exactly_on_the_boundary_is_kept_and_one_second_older_is_not(
    temp_db_path, fake
):
    fake.closed = [
        ep("run_status", 11, closed_by=12, closed_at=_iso(NOW - timedelta(days=7))),
        ep("abandoned", 13, closed_by=14, closed_at=_iso(NOW - timedelta(days=7, seconds=1))),
    ]
    done = _verimend_done(await _collect(temp_db_path, board_done_days=7))
    assert set(done) == {"verimend:run_status:11"}


# --- notices -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_stuck_is_a_notice_with_hours_since_start_not_a_card(temp_db_path, fake):
    """msg-506: alive for 7 h, unknown just now -> say 7 h since start, not 7 h unknown."""
    started = _iso(NOW - timedelta(hours=7))
    fake.stuck = [{"run_id": 30, "started_at": started, "hours_since_start": 7.0}]
    ctx = await _collect(temp_db_path)
    assert "verimend: run 30 — 起動から 7 時間、現在の状態は判定不能" in ctx["notices"]
    assert not any("判定できません" in n for n in ctx["notices"])
    assert _verimend_cards(ctx) == []
    seen = await BoardLaneStore(db_path=temp_db_path).list_gone(
        live_keys=set(), since=NOW - timedelta(days=365)
    )
    assert seen == []  # no seen row for a notice


@pytest.mark.asyncio
async def test_stale_is_a_notice_only_when_enabled_and_exceeded(temp_db_path, fake):
    fake.stale = {"enabled": True, "threshold_h": 30.0, "last_started_at": "t",
                  "hours_since": 31.5, "exceeded": True}
    ctx = await _collect(temp_db_path)
    assert "verimend: 最後の run の起動から 31.5 時間" in ctx["notices"]

    fake.stale = {**fake.stale, "exceeded": False, "hours_since": 2.0}
    ctx = await _collect(temp_db_path)
    assert not any("最後の run" in n for n in ctx["notices"])

    fake.stale = {"enabled": True, "threshold_h": 30.0, "last_started_at": None,
                  "hours_since": None, "exceeded": True}
    ctx = await _collect(temp_db_path)
    assert "verimend: run が 1 件も無い" in ctx["notices"]


@pytest.mark.asyncio
async def test_toggling_stale_creates_neither_a_card_nor_a_done_row(temp_db_path, fake):
    on = {"enabled": True, "threshold_h": 30.0, "last_started_at": "t",
          "hours_since": 40.0, "exceeded": True}
    off = {"enabled": False, "threshold_h": None, "last_started_at": "t",
           "hours_since": 40.0, "exceeded": False}
    for i, stale in enumerate((on, off, on)):
        fake.stale = stale
        ctx = await _collect(temp_db_path, now=NOW + timedelta(minutes=i))
        assert _verimend_cards(ctx) == []
        assert _verimend_done(ctx) == {}


# --- the lane store helpers ----------------------------------------------------


@pytest.mark.asyncio
async def test_touch_seen_if_absent_leaves_an_existing_row_alone(temp_db_path):
    store = BoardLaneStore(db_path=temp_db_path)
    await store.touch_seen([SeenItem(item_key="k", kind="verimend", title="alive")])
    before = (await store.read_seen(["k"]))[0]
    _clock["now"] = NOW + timedelta(days=1)
    await store.touch_seen_if_absent([
        SeenItem(item_key="k", kind="verimend", title="closed"),
        SeenItem(item_key="new", kind="verimend", title="fresh"),
    ])
    rows = {r["item_key"]: r for r in await store.read_seen(["k", "new", "missing"])}
    assert rows["k"]["title"] == "alive"
    assert rows["k"]["last_seen_at"] == before["last_seen_at"]
    assert rows["new"]["title"] == "fresh"
    assert "missing" not in rows


def test_yaml_board_verimend_url_is_read(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text('board:\n  verimend_url: "http://localhost:8118"\n', encoding="utf-8")
    assert Settings.from_yaml(path).board_verimend_url == "http://localhost:8118"
    assert Settings().board_verimend_url == ""
