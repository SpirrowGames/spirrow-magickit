"""The stall-ledger stale notice: ``StopLedgerStaleWatcher``.

Thread spirrow-mindwire/T-unified-stop-watchdog (design answer D). The board's
red band is only seen by someone who opens the board; this watcher posts the
same verdict to Discord on its transitions.

What is pinned here:

- fresh -> stale posts once, and repeated cycles do not post again;
- while still stale, a reminder goes out at most once per 24h;
- stale -> fresh posts one recovery notice with the gap;
- a new watcher over the same DB (a magickit restart) does not re-send;
- no webhook means nothing is sent and nothing is recorded;
- a failed send is not recorded, so the next cycle retries;
- the verdict is the board's (``received_at`` vs ``stale_after_seconds``);
- a pre-existing table (no ``stale_*`` columns) is upgraded in place.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite
import httpx
import pytest

from magickit.core.stop_ledger import StopLedgerStore
from magickit.core.stop_ledger_watch import (
    StopLedgerStaleWatcher,
    discord_webhook_sender,
    is_stale,
)

HOST = "sg-tomtebo-01"
BASE = datetime(2026, 11, 30, 7, 0, 0, tzinfo=UTC)


class _Clock:
    def __init__(self, value: datetime = BASE) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kw: float) -> None:
        self.value += timedelta(**kw)


class _Sender:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.ok = True

    async def __call__(self, content: str) -> bool:
        if not self.ok:
            return False
        self.sent.append(content)
        return True


def _body(**kw: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": 1,
        "generated_at": "2026-11-30T07:00:00Z",
        "stale_after_seconds": 2700,
        "stops": [],
        "blind": [],
    }
    body.update(kw)
    return body


def _setup(db: str) -> tuple[_Clock, StopLedgerStore, _Sender, StopLedgerStaleWatcher]:
    clock = _Clock()
    store = StopLedgerStore(db, clock=clock)
    sender = _Sender()
    watcher = StopLedgerStaleWatcher(store, sender, clock=clock)
    return clock, store, sender, watcher


async def test_fresh_host_sends_nothing(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(seconds=2700)  # exactly at the threshold: not stale (board uses >)
    assert await watcher.run_cycle() == []
    assert sender.sent == []


async def test_never_reported_host_is_not_stale(temp_db_path: str) -> None:
    clock, _store, sender, watcher = _setup(temp_db_path)
    clock.advance(days=3)
    assert await watcher.run_cycle() == []
    assert sender.sent == []


async def test_fresh_to_stale_sends_once(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=46)
    assert await watcher.run_cycle() == [(HOST, "stale")]
    assert len(sender.sent) == 1
    text = sender.sent[0]
    assert text.startswith("⚠️ sg-tomtebo-01 の停止監視から 45 分以上受信がありません")
    assert "(最終受信 2026-11-30T07:00:00Z)" in text
    assert "/dashboard/decisions" in text
    assert len(text) < 1900

    for _ in range(5):
        clock.advance(minutes=5)
        assert await watcher.run_cycle() == []
    assert len(sender.sent) == 1


async def test_reminder_every_24h_while_stale(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=46)
    await watcher.run_cycle()

    clock.advance(hours=23, minutes=59)
    assert await watcher.run_cycle() == []
    clock.advance(minutes=1)
    assert await watcher.run_cycle() == [(HOST, "remind")]
    assert "途絶が続いています" in sender.sent[-1]

    clock.advance(hours=12)
    assert await watcher.run_cycle() == []
    clock.advance(hours=12)
    assert await watcher.run_cycle() == [(HOST, "remind")]
    assert len(sender.sent) == 3


async def test_recovery_sends_one_notice_with_gap(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=50)
    await watcher.run_cycle()

    clock.advance(minutes=70)  # first receipt 2h after the last one
    await store.replace(HOST, _body())
    clock.advance(minutes=4)
    await store.replace(HOST, _body())  # a later receipt does not move the gap
    clock.advance(minutes=1)
    assert await watcher.run_cycle() == [(HOST, "recovered")]
    assert sender.sent[-1] == "✅ sg-tomtebo-01 の停止監視の受信が再開しました (2時間0分 途絶)"

    clock.advance(minutes=5)
    assert await watcher.run_cycle() == []
    assert len(sender.sent) == 2


async def test_stale_again_after_recovery_notifies_again(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=50)
    await watcher.run_cycle()
    await store.replace(HOST, _body())
    clock.advance(minutes=5)
    assert await watcher.run_cycle() == [(HOST, "recovered")]
    clock.advance(minutes=50)
    assert await watcher.run_cycle() == [(HOST, "stale")]


async def test_recovered_then_stale_between_cycles_is_a_new_outage(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=50)
    await watcher.run_cycle()
    await store.replace(HOST, _body())  # recovered ...
    clock.advance(minutes=50)  # ... and silent again before the watcher looked
    assert await watcher.run_cycle() == [(HOST, "stale")]
    assert len(sender.sent) == 2


async def test_restart_does_not_resend(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=46)
    await watcher.run_cycle()

    restarted = StopLedgerStaleWatcher(
        StopLedgerStore(temp_db_path, clock=clock), sender, clock=clock
    )
    clock.advance(minutes=5)
    assert await restarted.run_cycle() == []
    assert len(sender.sent) == 1

    # ... and the restarted watcher still sends the recovery.
    await store.replace(HOST, _body())
    assert await restarted.run_cycle() == [(HOST, "recovered")]


async def test_no_webhook_sends_and_records_nothing(temp_db_path: str) -> None:
    clock = _Clock()
    store = StopLedgerStore(temp_db_path, clock=clock)
    watcher = StopLedgerStaleWatcher(store, None, clock=clock)
    assert not watcher.enabled
    await store.replace(HOST, _body())
    clock.advance(hours=2)
    assert await watcher.run_cycle() == []
    rows = await store.read_watch_rows()
    assert rows[0]["stale_notified_at"] is None


async def test_failed_send_is_retried_next_cycle(temp_db_path: str) -> None:
    clock, store, sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=46)
    sender.ok = False
    assert await watcher.run_cycle() == []
    assert (await store.read_watch_rows())[0]["stale_notified_at"] is None

    sender.ok = True
    clock.advance(minutes=5)
    assert await watcher.run_cycle() == [(HOST, "stale")]

    # Same for the recovery notice.
    await store.replace(HOST, _body())
    sender.ok = False
    assert await watcher.run_cycle() == []
    sender.ok = True
    assert await watcher.run_cycle() == [(HOST, "recovered")]


async def test_receipt_keeps_notice_state(temp_db_path: str) -> None:
    """``replace`` must not wipe the notice columns (it used to be INSERT OR REPLACE)."""
    clock, store, _sender, watcher = _setup(temp_db_path)
    await store.replace(HOST, _body())
    clock.advance(minutes=46)
    await watcher.run_cycle()
    clock.advance(minutes=1)
    await store.replace(HOST, _body(stops=[]))
    row = (await store.read_watch_rows())[0]
    assert row["stale_notified_at"] is not None
    assert row["stale_recovered_at"] == row["received_at"]
    snap = (await store.read_snapshot())[HOST]
    assert set(snap) == {
        "host",
        "schema",
        "generated_at",
        "stale_after_seconds",
        "received_at",
        "stop_count",
        "stops",
        "blind",
    }


async def test_old_table_is_upgraded_in_place(temp_db_path: str) -> None:
    async with aiosqlite.connect(temp_db_path) as conn:
        await conn.execute("""
            CREATE TABLE stop_ledger_hosts (
                host TEXT PRIMARY KEY, schema INTEGER NOT NULL,
                generated_at TEXT NOT NULL, stale_after_seconds INTEGER NOT NULL,
                received_at TEXT NOT NULL, stop_count INTEGER NOT NULL,
                stops_json TEXT NOT NULL, blind_json TEXT NOT NULL
            )
        """)
        await conn.execute(
            "INSERT INTO stop_ledger_hosts VALUES (?, 1, ?, 2700, ?, 0, '[]', '[]')",
            (HOST, "2026-11-30T07:00:00Z", "2026-11-30T07:00:00.000000Z"),
        )
        await conn.commit()
    clock = _Clock(BASE + timedelta(hours=1))
    sender = _Sender()
    watcher = StopLedgerStaleWatcher(
        StopLedgerStore(temp_db_path, clock=clock), sender, clock=clock
    )
    assert await watcher.run_cycle() == [(HOST, "stale")]
    assert (await StopLedgerStore(temp_db_path).read_snapshot())[HOST]["stop_count"] == 0


def test_is_stale_matches_board_rule() -> None:
    assert not is_stale(None, 2700, BASE)
    assert not is_stale(BASE, None, BASE + timedelta(days=1))
    assert not is_stale(BASE, True, BASE + timedelta(days=1))
    assert not is_stale(BASE, 2700, BASE + timedelta(seconds=2700))
    assert is_stale(BASE, 2700, BASE + timedelta(seconds=2701))


async def test_discord_sender_posts_utf8_json_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500 if len(calls) == 1 else 204)

    async def no_sleep(_: float) -> None:
        return None

    from magickit.core import stop_ledger_watch as mod

    monkeypatch.setattr(mod.asyncio, "sleep", no_sleep)
    send = discord_webhook_sender(
        "https://discord.invalid/webhook",
        timeout=5,
        max_retries=3,
        transport=httpx.MockTransport(handler),
    )
    assert await send("✅ 再開") is True
    assert len(calls) == 2
    assert calls[-1].headers["content-type"] == "application/json"
    assert "✅ 再開".encode() in calls[-1].content


async def test_discord_sender_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    async def no_sleep(_: float) -> None:
        return None

    from magickit.core import stop_ledger_watch as mod

    monkeypatch.setattr(mod.asyncio, "sleep", no_sleep)
    send = discord_webhook_sender(
        "https://discord.invalid/webhook",
        timeout=5,
        max_retries=2,
        transport=httpx.MockTransport(handler),
    )
    assert await send("x") is False


# --- the webhook URL is a credential: it never reaches a log ---------------
#
# Thread T-main-stops-and-stop-ledger-watch-defects (Bohr msg-1950 §1 /
# msg-1952 §1). httpx puts the request URL in the message of
# ``HTTPStatusError`` and ``InvalidURL``; the sender used to log ``str(e)``.

SECRET = "SECRETTOKEN-xyz"
SECRET_URL = f"https://discord.com/api/webhooks/123/{SECRET}"
# The port does not parse, so httpx raises InvalidURL("Invalid port: '<SECRET>'")
# -- a non-HTTPError whose message carries the token.
SECRET_PORT_URL = f"https://discord.com:{SECRET}/api/webhooks/123/abc"


class _LogRecorder:
    """Stands in for the module logger: keeps every call, any level."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str):
        def log(event: str, *args: Any, **kw: Any) -> None:
            self.records.append((level, event, {"args": args, **kw}))

        return log


def _raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"cannot reach {request.url}", request=request)


@pytest.mark.parametrize(
    "url,handler,status,error_type",
    [
        (SECRET_URL, lambda r: httpx.Response(404, request=r), 404, "HTTPStatusError"),
        (SECRET_URL, lambda r: httpx.Response(429, request=r), 429, "HTTPStatusError"),
        (SECRET_URL, lambda r: httpx.Response(500, request=r), 500, "HTTPStatusError"),
        (SECRET_URL, _raise_connect_error, None, "ConnectError"),
        (SECRET_PORT_URL, lambda r: httpx.Response(204, request=r), None, "InvalidURL"),
    ],
    ids=["404", "429", "500", "connect-error", "invalid-url"],
)
async def test_discord_sender_never_logs_the_webhook_url(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    url: str,
    handler: Any,
    status: int | None,
    error_type: str,
) -> None:
    from magickit.core import stop_ledger_watch as mod
    from magickit.utils.logging import quiet_http_client_loggers

    async def no_sleep(_: float) -> None:
        return None

    recorder = _LogRecorder()
    monkeypatch.setattr(mod, "logger", recorder)
    monkeypatch.setattr(mod.asyncio, "sleep", no_sleep)
    quiet_http_client_loggers()  # as configure_logging does in production (#136)
    caplog.set_level("DEBUG")

    send = discord_webhook_sender(
        url, timeout=5, max_retries=2, transport=httpx.MockTransport(handler)
    )
    assert await send("⚠️ x") is False

    failures = [r for r in recorder.records if r[1] == "stop ledger stale notice: send failed"]
    assert len(failures) == 2  # one per attempt
    for _, _, fields in failures:
        assert fields["error_type"] == error_type
        assert fields["status"] == status
    assert SECRET not in repr(recorder.records)
    assert SECRET not in caplog.text


async def test_discord_sender_lets_cancellation_through(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from magickit.core import stop_ledger_watch as mod

    recorder = _LogRecorder()
    monkeypatch.setattr(mod, "logger", recorder)
    entered = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    send = discord_webhook_sender(
        SECRET_URL, timeout=5, max_retries=3, transport=httpx.MockTransport(hang)
    )
    task = asyncio.ensure_future(send("x"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert recorder.records == []
