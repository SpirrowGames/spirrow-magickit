"""verimend の ``GET /attention`` を、やること board のカード・完了・notice に写す。

spirrow-magickit/T-verimend-attention-board-cards (親: spirrow-verimend/
T-verimend-m4-nightly-operation)。範囲は親スレッド msg-548 の (s2) に msg-550 の
訂正を当てたもの。判定はすべて verimend 側 (全履歴を読む ``verimend.ops.attention``,
verimend PR #29 / ``0d47562``) が済ませていて、**ここは写すだけ**。区間の開き方・
閉じ方を Magickit で判定し直すと、陰性を確認していないのに閉じたことにする
経路が 2 つ目の実装として生まれる。

何をどう写すか
--------------
- **読むのは 1 回**: ``GET {board_verimend_url}/attention?closed_since=<今 − board_done_days>``。
  ``closed_since`` は必ず UTC のずれ付きで送る (verimend はずれの無い時刻を 422 で断る)
  (tests/unit/test_board_verimend.py::test_closed_since_is_sent_with_a_utc_offset)。
- **カード**: 開いている区間 (``episodes.open``) 1 件につき 1 枚。key と fingerprint は
  どちらも ``verimend:<reason>:<start_run_id>``。区間の中では変わらないので lane は
  保たれ、新しい区間は新しいカードになる
  (tests/unit/test_board_verimend.py::test_the_lane_survives_while_the_episode_stays_open)。
  理由ごとの重複除去はしない: abandoned の run は ``escalation_error`` /
  ``escalation_missing`` を閉じない (判定不能) ので、開いている両理由の区間と
  ``abandoned`` の区間は別カードとして並ぶ (msg-550,
  tests/unit/test_board_verimend.py::test_an_abandoned_run_leaves_an_open_escalation_error_card_beside_it)。
- **完了 (許可リスト)**: kind ``verimend`` の行が完了列に出るのは、**今回の応答が
  閉じた区間 (``episodes.closed``) として返したものに当たるときだけ**。例外は無い。
  まだ描いていない閉じた区間は seen 行を書いて取り込む。保持期間は ``closed_at`` から
  数える: verimend が ``closed_at >= closed_since`` のものしか返さないので、
  返らなくなった日に完了列から消える。この選別は ``board.collect`` が行う
  (tests/unit/test_board_verimend.py::test_gone_rows_outside_the_allowlist_never_reach_done)。
- **notice**: ``stuck`` は run ごとに「verimend: run N — 起動から H 時間、現在の状態は
  判定不能」。判定不能が続いた時間は verimend が記録しないので書かない (msg-506)。
  ``stale`` は有効で閾値を超えたときだけ。どちらもカードにせず、seen 行も書かない。
- **読めないとき** (届かない・404 を含む 200 以外・形が契約と違う): notice
  「verimend: 判定不能（status を読めない）」を出し、完了列から verimend の行を外す。
  lane の行は消さない ∴ 復旧したとき同じ key / fingerprint で lane がそのまま戻る
  (tests/unit/test_board_verimend.py::test_unreadable_status_keeps_verimend_out_of_done_and_keeps_the_lane)。
  404 (verimend の DB が無い) を「run が 0 件」と読まないのは Bohr の DECIDED (msg-548)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

KIND = "verimend"

#: 読めないときの notice。文言は msg-548 / msg-500。
UNREADABLE_NOTICE = "verimend: 判定不能（status を読めない）。カードは復旧まで表示を保留"

#: 理由 → カードの題名。**語彙の持ち主は verimend** (``verimend.ops.attention.REASONS``)
#: ∴ 知らない理由は訳さずそのまま出す (黙って捨てると、verimend が理由を足した日に
#: 板が「何も無い」ふりをする)。
REASON_LABELS = {
    "run_status": "run が失敗 / 一部失敗",
    "abandoned": "run が途中で止まった（abandoned）",
    "findings_only": "PR にならなかった findings がある",
    "too_many_prs": "PR 草稿がしきい値を超えた",
    "escalation_error": "escalation の記録に失敗した",
    "escalation_missing": "escalation の記録が無い",
    # verimend (g) precision gate。閾値は verimend が持つので題名に数値を書かない。
    "precision_gate": "精度ゲートで停止（基準未満 / 判定不能）",
}

#: テストが httpx.MockTransport を差し込む口。本番は None (実際のネットワーク)。
_transport: httpx.AsyncBaseTransport | None = None


@dataclass
class Attention:
    """1 回の読み取りの結果。``readable`` が偽なら他の欄は空。"""

    readable: bool
    cards: list[dict[str, Any]] = field(default_factory=list)
    #: 今回の応答が閉じたと返した区間: key → 区間。完了の許可リストそのもの。
    closed: dict[str, dict[str, Any]] = field(default_factory=dict)
    notices: list[str] = field(default_factory=list)


def episode_key(episode: dict[str, Any]) -> str | None:
    """``verimend:<reason>:<start_run_id>``。形が契約と違えば ``None``。"""
    reason = episode.get("reason")
    start = episode.get("start_run_id")
    if not isinstance(reason, str) or not reason:
        return None
    if not isinstance(start, int) or isinstance(start, bool):
        return None
    return f"{KIND}:{reason}:{start}"


def _hours(value: Any) -> str:
    """``7.0`` → ``7``、``7.25`` → ``7.25``。数でなければ ``?``。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "?"
    return f"{value:g}"


def reason_label(reason: str) -> str:
    return REASON_LABELS.get(reason, reason)


def _span(episode: dict[str, Any]) -> str:
    start, last = episode.get("start_run_id"), episode.get("last_positive_run_id")
    if last is None or last == start:
        return f"run {start}"
    return f"run {start}〜{last}"


def closed_reason(episode: dict[str, Any]) -> str:
    """完了カードの理由。「run S〜L で陽性 → run C で陰性を確認」(msg-502)。"""
    return f"{_span(episode)} で陽性 → run {episode.get('closed_by_run_id')} で陰性を確認"


def card_detail(episode: dict[str, Any]) -> str:
    """開いているカードの副題 (msg-500): 区間、判定不能の件数、件数とファイル名。"""
    parts = [f"{_span(episode)} で陽性"]
    unknown_after = episode.get("unknown_after")
    if isinstance(unknown_after, int) and not isinstance(unknown_after, bool) and unknown_after > 0:
        parts.append(
            f"run {episode.get('last_positive_run_id')} より後の {unknown_after} 件は判定不能"
        )
    last = episode.get("last_positive")
    if isinstance(last, dict):
        if last.get("findings_only"):
            parts.append(f"findings {last['findings_only']} 件")
        if last.get("pr_drafts"):
            parts.append(f"PR 草稿 {last['pr_drafts']} 件")
        if last.get("escalation_file"):
            parts.append(str(last["escalation_file"]))
    return " · ".join(parts)


def _notices(body: dict[str, Any]) -> list[str] | None:
    """``stuck`` / ``stale`` の notice。形が違えば ``None`` (読めない扱い)。"""
    out: list[str] = []
    stuck = body.get("stuck")
    if not isinstance(stuck, dict) or not isinstance(stuck.get("runs"), list):
        return None
    for run in stuck["runs"]:
        if not isinstance(run, dict):
            return None
        # 起動からの時間と今の状態を分けて書く。判定不能が続いた時間は
        # verimend が記録しないので書かない (msg-506)。
        out.append(
            f"verimend: run {run.get('run_id')} — 起動から "
            f"{_hours(run.get('hours_since_start'))} 時間、現在の状態は判定不能"
        )
    stale = body.get("stale")
    if not isinstance(stale, dict):
        return None
    if stale.get("enabled") is True and stale.get("exceeded") is True:
        if stale.get("last_started_at") is None:
            out.append("verimend: run が 1 件も無い")
        else:
            out.append(
                f"verimend: 最後の run の起動から {_hours(stale.get('hours_since'))} 時間"
            )
    return out


def interpret(body: Any) -> Attention:
    """``GET /attention`` の本文 → カード・許可リスト・notice。形が契約と違えば読めない扱い。

    一部だけ読める形は作らない: 開いた区間が読めて閉じた区間が読めない応答を
    「閉じた区間は 0 件」と読むと、完了の根拠が黙って欠ける。
    """
    if not isinstance(body, dict):
        return Attention(readable=False)
    episodes = body.get("episodes")
    if not isinstance(episodes, dict):
        return Attention(readable=False)
    open_, closed = episodes.get("open"), episodes.get("closed")
    if not isinstance(open_, list) or not isinstance(closed, list):
        return Attention(readable=False)
    notices = _notices(body)
    if notices is None:
        return Attention(readable=False)

    out = Attention(readable=True, notices=notices)
    for episode in open_:
        key = _checked_key(episode)
        if key is None:
            return Attention(readable=False)
        # 計算した key を最後に置く: 応答側の値が key と fingerprint を上書きしない。
        out.cards.append({**episode, "key": key})
    for episode in closed:
        key = _checked_key(episode)
        if key is None or episode.get("closed_by_run_id") is None:
            return Attention(readable=False)
        out.closed[key] = {**episode, "key": key}
    return out


def _checked_key(episode: Any) -> str | None:
    """区間の key を計算する。応答が計算と食い違う ``key`` を持っていれば ``None``。

    応答の ``key`` (``null`` を含む) は形の違う応答として読めない扱いにする
    (tests/unit/test_board_verimend.py::test_a_supplied_key_that_disagrees_is_unreadable)。
    """
    if not isinstance(episode, dict):
        return None
    key = episode_key(episode)
    if key is None:
        return None
    if "key" in episode and episode["key"] != key:
        return None
    return key


def closed_since(now: datetime, done_days: int) -> str:
    """``今 − board_done_days``、UTC のずれ付き ISO 8601 (msg-504 / msg-548)。"""
    return (now - timedelta(days=done_days)).astimezone(UTC).isoformat()


async def read(
    base_url: str, *, now: datetime, done_days: int, timeout: float
) -> Attention:
    """``/attention`` を 1 回読む。読めなければ ``readable=False`` と notice。"""
    params = {"closed_since": closed_since(now, done_days)}
    try:
        async with httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=_transport
        ) as client:
            response = await client.get("/attention", params=params)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        result = interpret(response.json())
    except Exception as e:  # noqa: BLE001 - 板の残りは出す
        logger.warning("board: verimend attention unreadable", error=str(e))
        result = Attention(readable=False)
    if not result.readable:
        result.notices = [UNREADABLE_NOTICE]
    return result


__all__ = [
    "Attention",
    "KIND",
    "REASON_LABELS",
    "UNREADABLE_NOTICE",
    "card_detail",
    "closed_reason",
    "closed_since",
    "episode_key",
    "interpret",
    "read",
    "reason_label",
]
