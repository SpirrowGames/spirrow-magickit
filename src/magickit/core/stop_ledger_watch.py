"""停止監視の途絶を Discord に知らせる watcher.

thread: spirrow-mindwire/T-unified-stop-watchdog (設計回答 D)。stall ledger
(sg-tomtebo-01) が ``PUT /v1/stops/{host}`` を送ってこなくなると、board
(``/dashboard/decisions``) の停止欄に赤帯が出る。ただし赤帯は board を開いた
人にしか見えない ∴ ホストごと止まっても誰にも届かない。この watcher は同じ
判定を magickit 自身が定期的に行い、変わり目で Discord に投稿する:

- 新しい → 途絶: 1 回通知する。
- 途絶のまま: 最後の通知 (または再通知) から 24h ごとに 1 回だけ再通知する。
- 途絶 → 新しい: 復旧を 1 回通知する (途絶の長さつき)。

**判定は board と同じ 1 つの関数** (:func:`is_stale`): ``received_at``
(magickit の時計で刻んだ受信時刻) が ``stale_after_seconds`` より古ければ途絶。
送り手の時計 (``generated_at``) は使わない ——— board と食い違うと「赤帯は
出ているのに通知が来ない」が起きる。一度も受信していない host は行が無い
∴ 比べる相手が無く、途絶ではない。

**通知済みかどうかは DB に持つ** (``stop_ledger_hosts`` の ``stale_*`` 列)。
magickit を再起動しても同じ通知を二度送らない。送信に失敗したら記録しない
∴ 次の周回でもう一度送る。

webhook が未設定なら watcher は回るが何も送らない (起動時に 1 回だけ warning)。
起動は ``main.py`` の lifespan だけ (``mcp_server.py`` では起動しない:
systemd unit が 2 本あり、そこで起動すると同じ通知が 3 通届く)。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from magickit.core.stop_ledger import StopLedgerStore
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: 再通知の間隔。途絶が続いている間、これより頻繁には送らない。
REMIND_AFTER = timedelta(hours=24)

#: 通知文に入れる board の場所 (赤帯と停止一覧がある)。
DASHBOARD_PATH = "/dashboard/decisions"

#: Discord の content 上限は 2000。余裕を見て切る。
MAX_CONTENT_CHARS = 1900

#: 送信関数: 本文を受け取り、届いたら True。
Sender = Callable[[str], Awaitable[bool]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def parse_utc(value: Any) -> datetime | None:
    """``...Z`` の ISO-8601 を aware UTC に。読めなければ ``None``。

    ``magickit.web.deps.parse_ts`` と同じ読み方 (naive は UTC とみなす)。
    core から web を import すると router の import 連鎖に巻き込まれるので、
    ここに小さく持つ。
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def is_stale(received_at: datetime | None, stale_after: Any, now: datetime) -> bool:
    """board の赤帯と同じ判定。受信が無い / 閾値が整数でないなら途絶ではない。"""
    if received_at is None or isinstance(stale_after, bool) or not isinstance(stale_after, int):
        return False
    threshold: int = stale_after
    return (now - received_at).total_seconds() > threshold


def _z(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}日{hours}時間{minutes}分"
    if hours:
        return f"{hours}時間{minutes}分"
    return f"{minutes}分"


def _clip(text: str) -> str:
    return text if len(text) <= MAX_CONTENT_CHARS else text[: MAX_CONTENT_CHARS - 1] + "…"


def stale_message(host: str, *, stale_after: int, last_received: datetime) -> str:
    return _clip(
        f"⚠️ {host} の停止監視から {stale_after // 60} 分以上受信がありません "
        f"(最終受信 {_z(last_received)})。ホスト全体の停止の可能性があります。"
        f" 確認: {DASHBOARD_PATH}"
    )


def reminder_message(host: str, *, last_received: datetime, now: datetime) -> str:
    return _clip(
        f"⚠️ {host} の停止監視は途絶が続いています "
        f"(最終受信 {_z(last_received)}、{_duration(now - last_received)} 経過)。"
        f" 確認: {DASHBOARD_PATH}"
    )


def recovered_message(host: str, *, gap: timedelta | None) -> str:
    detail = f"{_duration(gap)} 途絶" if gap is not None else "途絶の長さは不明"
    return _clip(f"✅ {host} の停止監視の受信が再開しました ({detail})")


def discord_webhook_sender(
    webhook_url: str,
    *,
    timeout: float,
    max_retries: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Sender:
    """Discord webhook に ``content`` だけを投げる送信関数。

    ``DiscordAdapter`` (task 通知の embed 用) は使わない: 送る形が embed 固定で、
    素の content を送る口が無い。timeout / retry は同じ設定
    (``webhook_timeout`` / ``webhook_max_retries``) を使う。``json=`` で送る
    ∴ 本文は UTF-8 の JSON になる (日本語がそのまま届く)。

    **webhook URL は credential** (path に token が入る)。httpx の例外の文字列は
    request URL を含む (``HTTPStatusError``、``InvalidURL`` など) ∴ 失敗のログには
    ``str(e)`` / ``repr(e)`` を出さず、例外のクラス名と HTTP status だけを出す。
    ``HTTPError`` 以外の例外も sender の中で捕まえて失敗 (``False``) にする:
    外に抜けると ``run_cycle`` / ``watch_forever`` が ``str(e)`` でログに出す。
    ``CancelledError`` は ``Exception`` ではないので捕まえず、そのまま外へ出る。
    Pinned by ``tests/unit/test_stop_ledger_watch.py``:
    ``test_discord_sender_never_logs_the_webhook_url`` (404 / 429 / 500 /
    ``ConnectError`` / ``InvalidURL``) and
    ``test_discord_sender_lets_cancellation_through``.

    ``transport`` はテスト用 (本番では渡さない)。
    """
    attempts = max(1, max_retries)

    async def send(content: str) -> bool:
        payload = {"content": content, "username": "Magickit"}
        for attempt in range(attempts):
            status: int | None = None
            try:
                async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
                    response = await client.post(webhook_url, json=payload)
                    response.raise_for_status()
                return True
            except httpx.HTTPStatusError as e:
                error_type = type(e).__name__
                status = e.response.status_code
            except Exception as e:  # noqa: BLE001 - never let the URL-bearing message escape
                error_type = type(e).__name__
            logger.warning(
                "stop ledger stale notice: send failed",
                attempt=attempt + 1,
                max_retries=attempts,
                error_type=error_type,
                status=status,
            )
            if attempt + 1 < attempts:
                await asyncio.sleep(min(2**attempt, 10))
        return False

    return send


class StopLedgerStaleWatcher:
    """1 周回 = 全 host を読み、変わり目だけ通知して DB に記録する。"""

    def __init__(
        self,
        store: StopLedgerStore,
        sender: Sender | None,
        *,
        clock: Callable[[], datetime] | None = None,
        remind_after: timedelta = REMIND_AFTER,
    ) -> None:
        self._store = store
        self._sender = sender
        self._clock = clock or _utc_now
        self._remind_after = remind_after

    @property
    def enabled(self) -> bool:
        return self._sender is not None

    async def run_cycle(self) -> list[tuple[str, str]]:
        """1 周回。送れた通知を ``[(host, kind)]`` で返す (kind: stale/remind/recovered)。

        webhook 未設定なら何もしない (記録もしない: 後から設定したとき、
        続いている途絶を最初の 1 通として届けるため)。
        """
        if self._sender is None:
            return []
        now = self._clock()
        sent: list[tuple[str, str]] = []
        for row in await self._store.read_watch_rows():
            host = str(row["host"])
            try:
                kind = await self._check_host(row, now)
            except Exception as e:  # noqa: BLE001 - 1 host の失敗で他を止めない
                logger.warning(
                    "stop ledger stale notice: host check failed", host=host, error=str(e)
                )
                continue
            if kind is not None:
                sent.append((host, kind))
        return sent

    async def _check_host(self, row: dict[str, Any], now: datetime) -> str | None:
        assert self._sender is not None
        host = str(row["host"])
        received_at = parse_utc(row.get("received_at"))
        stale_after = row.get("stale_after_seconds")
        notified_at = parse_utc(row.get("stale_notified_at"))
        stale = is_stale(received_at, stale_after, now)

        if stale and received_at is not None and isinstance(stale_after, int):
            # stale_recovered_at が立っている = 通知済みの途絶のあと一度受信し、
            # 周回の間にまた途絶えた。新しい途絶として最初の 1 通から送る。
            if notified_at is None or row.get("stale_recovered_at"):
                text = stale_message(host, stale_after=stale_after, last_received=received_at)
                if not await self._sender(text):
                    return None
                await self._store.mark_stale_notified(
                    host, at=_z_micro(now), last_received_at=str(row["received_at"])
                )
                logger.warning("stop ledger stale: notified", host=host)
                return "stale"
            last_notice = parse_utc(row.get("stale_reminded_at")) or notified_at
            if now - last_notice >= self._remind_after:
                text = reminder_message(host, last_received=received_at, now=now)
                if not await self._sender(text):
                    return None
                await self._store.mark_stale_reminded(host, at=_z_micro(now))
                logger.warning("stop ledger stale: reminded", host=host)
                return "remind"
            return None

        if notified_at is not None:
            before = parse_utc(row.get("stale_last_received_at"))
            after = parse_utc(row.get("stale_recovered_at")) or received_at
            gap = after - before if before is not None and after is not None else None
            if not await self._sender(recovered_message(host, gap=gap)):
                return None
            await self._store.clear_stale(host)
            logger.info("stop ledger stale: recovered", host=host)
            return "recovered"
        return None


def _z_micro(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


async def watch_forever(watcher: StopLedgerStaleWatcher, *, interval: float) -> None:
    """``interval`` ごとに 1 周回。``sweep_forever`` と同じく先に眠る。"""
    while True:
        try:
            await asyncio.sleep(interval)
            sent = await asyncio.wait_for(watcher.run_cycle(), timeout=interval * 0.8)
            if sent:
                logger.info("stop ledger stale watch cycle", sent=sent)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 1 周回の失敗でループを終わらせない
            logger.warning("stop ledger stale watch cycle failed", error=str(e))


__all__ = [
    "REMIND_AFTER",
    "StopLedgerStaleWatcher",
    "discord_webhook_sender",
    "is_stale",
    "parse_utc",
    "watch_forever",
]
