"""T48 stage 1: identity exclusive claim (design v2, T-T48-stage1-identity-exclusive-claim).

Test numbers follow T48 v4 §4 (1-5, 9-11, 13) and design v2 §5 (5b, 5c, 9b,
13b, 10b, 14). Stage 2 (Bohr v1 msg-3698 §6, v2 msg-3749 §4, v3 msg-3751 §4)
adds 11 (rewritten), 12, 12b, 15-18 and 20-23; 19 (M-4) is in
test_chatroom_relay_auth_integration.py. Every store here is built on one temp SQLite file; "restart"
means a new store instance on the same file, the way a new process sees it.
"""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from magickit.config import Settings
from magickit.identity_claim import recover
from magickit.identity_claim import store as store_module
from magickit.identity_claim import tools as claim_tools
from magickit.identity_claim.store import IdentityClaimStore
from magickit.mcp.tools import chatroom as chatroom_tools

T0 = datetime(2026, 12, 9, 6, 0, 0, tzinfo=UTC)
ALICE = "google:alice@example.com"
BOB = "google:bob@example.com"
STALE = 300
TOOL_NAMES = {
    "identity_claim",
    "identity_claim_lookup",
    "identity_heartbeat",
    "identity_claim_list",
    "identity_release",
}


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


class Verifier:
    """Stand-in for Prismind: a mode, and a count of calls."""

    def __init__(self) -> None:
        self.mode = "registered"
        self.calls = 0

    async def __call__(self, identity: str) -> tuple[str, str]:
        self.calls += 1
        if self.mode == "registered":
            return "registered", ""
        if self.mode == "not_registered":
            return "not_registered", ""
        return "unverifiable", "prismind down"


def _capture(settings: Settings) -> dict[str, Any]:
    registered: dict[str, Any] = {}

    def fake_tool(*args: Any, **kwargs: Any):
        def decorator(fn):
            registered[fn.__name__] = fn
            return fn

        return decorator

    mcp = MagicMock()
    mcp.tool = fake_tool
    claim_tools.register_tools(mcp, settings)
    return registered


def _rows(db: str) -> list[dict[str, Any]]:
    if not Path(db).exists():
        return []
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        if "identity_claims" not in names:
            return []
        return [dict(r) for r in conn.execute(
            "SELECT * FROM identity_claims ORDER BY claimed_at, request_id")]


class Env:
    def __init__(self, db: str, clock: Clock, verifier: Verifier,
                 tools: dict[str, Any]) -> None:
        self.db, self.clock, self.verifier, self.tools = db, clock, verifier, tools
        #: The verified principal the next tool call runs under (None = the
        #: tailnet instance / no token).
        self.principal: str | None = None

    def store(self) -> IdentityClaimStore:
        return IdentityClaimStore(self.db, clock=self.clock)

    async def claim(self, request_id: str, identity: str = "Heisenberg", *,
                    project: str = "p", thread_id: str = "T-1",
                    executor: str = "ex-1") -> dict[str, Any]:
        return await self.tools["identity_claim"](
            project=project, identity=identity, thread_id=thread_id,
            executor=executor, request_id=request_id,
        )


@pytest.fixture
def env(monkeypatch, tmp_path: Path) -> Env:
    db = str(tmp_path / "magickit.db")
    clock = Clock()
    verifier = Verifier()
    monkeypatch.setattr(claim_tools, "_verify_identity", verifier)
    # Every tool call builds a fresh store on the same file: a restart
    # between any two calls.
    monkeypatch.setattr(claim_tools, "_make_store",
                        lambda settings: IdentityClaimStore(db, clock=clock))
    settings = Settings(identity_claim_enabled=True, db_path=db,
                        identity_claim_stale_seconds=STALE)
    out = Env(db, clock, verifier, _capture(settings))
    monkeypatch.setattr(claim_tools, "_current_principal", lambda: out.principal)
    return out


# --- registration --------------------------------------------------------


def test_tools_absent_when_disabled(tmp_path: Path):
    db = str(tmp_path / "magickit.db")
    assert _capture(Settings(identity_claim_enabled=False, db_path=db)) == {}
    assert not Path(db).exists()


def test_tools_registered_when_enabled(env: Env):
    assert set(env.tools) == TOOL_NAMES


def test_setting_defaults_off():
    assert Settings.model_fields["identity_claim_enabled"].default is False


# --- 1: exclusivity -------------------------------------------------------


async def test_concurrent_claims_one_wins_across_store_instances(env: Env):
    a, b = env.store(), env.store()
    common = {"project": "p", "identity_key": "heisenberg",
              "identity_raw": "Heisenberg", "executor": "ex"}
    results = await asyncio.gather(
        a.claim(request_id="r-a", thread_id="T-a", **common),
        b.claim(request_id="r-b", thread_id="T-b", **common),
    )
    kinds = sorted(r["kind"] for r in results)
    assert kinds == ["claimed", "refused"]
    active = [r for r in _rows(env.db) if r["state"] == "active"]
    assert len(active) == 1

    # A restart (new instance) still refuses.
    again = await env.claim("r-c")
    assert again["state"] == "refused" and again["outcome"] == "refused"
    assert len([r for r in _rows(env.db) if r["state"] == "active"]) == 1


async def test_partial_unique_index_is_the_last_line(env: Env):
    await env.claim("r-1")
    with sqlite3.connect(env.db) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO identity_claims (request_id, claim_id, project,"
            " identity_key, identity_raw, thread_id, executor, state,"
            " claimed_at) VALUES ('r-x', 'c-x', 'p', 'heisenberg', 'h',"
            " 'T', 'e', 'active', '2026-12-09T06:00:00.000000Z')"
        )


async def test_other_project_or_identity_is_independent(env: Env):
    assert (await env.claim("r-1"))["outcome"] == "claimed"
    assert (await env.claim("r-2", project="q"))["outcome"] == "claimed"
    assert (await env.claim("r-3", identity="Bohr"))["outcome"] == "claimed"


# --- 2: ADR-11 key and strict identity -----------------------------------


async def test_case_variants_share_a_key(env: Env):
    first = await env.claim("r-1", identity="Heisenberg")
    second = await env.claim("r-2", identity="  heisenberg ", thread_id="T-2")
    assert first["state"] == "active"
    assert second["state"] == "refused"
    assert second["holder"]["thread_id"] == "T-1"
    assert second["holder"]["executor"] == "ex-1"
    assert second["holder"]["liveness"] == "alive"
    assert "claim_id" not in second


@pytest.mark.parametrize(("mode", "error"), [
    ("not_registered", "identity_not_registered"),
    ("down", "identity_unverifiable"),
])
async def test_unregistered_and_unverifiable_write_nothing(env: Env, mode, error):
    env.verifier.mode = mode
    out = await env.claim("r-1")
    assert out == {"ok": False, "error": error, "message": out["message"]}
    assert _rows(env.db) == []
    # Nothing was judged, so the same request_id may be retried.
    env.verifier.mode = "registered"
    assert (await env.claim("r-1"))["outcome"] == "claimed"


class _FakePrismind:
    def __init__(self, response: Any) -> None:
        self.response = response

    async def get_identity(self, identity_name: str) -> Any:
        if isinstance(self.response, Exception):
            raise self.response
        if callable(self.response):
            return self.response(identity_name)
        return self.response


@pytest.mark.parametrize(("response", "verdict"), [
    ({"success": True, "found": True,
      "identity": {"identity_name": "Heisenberg", "allowed_roles": ["implementer"]},
      "message": ""}, "registered"),
    ({"success": True, "found": False, "identity": None, "message": ""},
     "not_registered"),
    (RuntimeError("boom"), "unverifiable"),
    ({"success": True, "message": ""}, "unverifiable"),  # malformed: no "found"
    ({"success": False, "message": "down"}, "unverifiable"),
])
async def test_verify_identity_goes_through_the_strict_lookup(
    monkeypatch, response, verdict
):
    monkeypatch.setattr(chatroom_tools, "_prismind_adapter",
                        lambda: _FakePrismind(response))
    got, _ = await claim_tools._verify_identity("Heisenberg")
    assert got == verdict


async def test_verify_identity_unconfigured_is_unverifiable(monkeypatch):
    def boom():
        raise RuntimeError("Settings not initialized")

    monkeypatch.setattr(chatroom_tools, "_prismind_adapter", boom)
    got, reason = await claim_tools._verify_identity("Heisenberg")
    assert got == "unverifiable" and reason


@pytest.mark.parametrize("bad", [
    {"request_id": "has space"}, {"request_id": ""}, {"request_id": "x" * 65},
    {"request_id": "r-1\n"},
    {"project": ""}, {"identity": "   "}, {"thread_id": ""}, {"executor": " "},
    {"identity": ""},
])
async def test_bad_form_is_refused_before_anything(env: Env, bad):
    args = {"project": "p", "identity": "Heisenberg", "thread_id": "T",
            "executor": "e", "request_id": "r-1", **bad}
    out = await env.tools["identity_claim"](**args)
    assert out["ok"] is False
    assert out["error"] in ("invalid_request_id", "invalid_argument")
    assert "state" not in out and "outcome" not in out
    assert env.verifier.calls == 0
    assert _rows(env.db) == []


# --- 3: heartbeat ---------------------------------------------------------


async def test_heartbeat_on_released_claim_is_stale(env: Env):
    claimed = await env.claim("r-1")
    claim_id = claimed["claim_id"]
    env.clock.advance(seconds=10)
    ok = await env.tools["identity_heartbeat"](claim_id=claim_id,
                                                cc_session_uuid="u-1")
    assert ok["ok"] is True and ok["state"] == "active"
    assert _rows(env.db)[0]["cc_session_uuid"] == "u-1"

    await env.store().release_by_human(claim_id, released_by="takahito",
                                       reason="test")
    before = _rows(env.db)
    stale = await env.tools["identity_heartbeat"](claim_id=claim_id)
    assert stale["error"] == "stale" and stale["state"] == "released_by_human"
    assert _rows(env.db) == before

    missing = await env.tools["identity_heartbeat"](claim_id="nope")
    assert missing["error"] == "not_found"

    # CLI side: a second release of the same claim is stale.
    code = await asyncio.to_thread(
        recover.main, [claim_id, "--by", "takahito", "--reason", "again"],
        env.store())
    assert code == 1
    assert _rows(env.db) == before


# --- 4: liveness is read-time only ----------------------------------------


async def test_unknown_liveness_does_not_release(env: Env):
    await env.claim("r-1")
    listed = await env.tools["identity_claim_list"]()
    assert [c["liveness"] for c in listed["claims"]] == ["alive"]

    env.clock.advance(seconds=STALE + 1)
    listed = await env.tools["identity_claim_list"](project="p")
    assert [c["liveness"] for c in listed["claims"]] == ["unknown"]
    assert [r["state"] for r in _rows(env.db)] == ["active"]
    refused = await env.claim("r-2", thread_id="T-2")
    assert refused["state"] == "refused"
    assert refused["holder"]["liveness"] == "unknown"
    assert [r["state"] for r in _rows(env.db) if r["state"] == "active"] == ["active"]


async def test_list_filters(env: Env):
    claimed = await env.claim("r-1")
    await env.claim("r-2", thread_id="T-2")  # refused
    await env.claim("r-3", project="q")
    assert len((await env.tools["identity_claim_list"]())["claims"]) == 2
    assert len((await env.tools["identity_claim_list"](project="p"))["claims"]) == 1
    everything = await env.tools["identity_claim_list"](include_inactive=True)
    assert len(everything["claims"]) == 3
    assert claimed["claim_id"] in {c["claim_id"] for c in everything["claims"]}


async def test_list_reports_truncation_and_pages(env: Env):
    for i in range(5):
        await env.claim(f"r-{i}", thread_id=f"T-{i}", project=f"p{i}")
        env.clock.advance(seconds=1)
    first = await env.tools["identity_claim_list"](limit=2)
    assert first["truncated"] is True and first["next_cursor"]
    seen = [c["request_id"] for c in first["claims"]]
    assert seen == ["r-4", "r-3"]
    cursor = first["next_cursor"]
    while cursor is not None:
        page = await env.tools["identity_claim_list"](limit=2, cursor=cursor)
        seen += [c["request_id"] for c in page["claims"]]
        cursor = page["next_cursor"]
    assert page["truncated"] is False
    assert seen == ["r-4", "r-3", "r-2", "r-1", "r-0"]
    whole = await env.tools["identity_claim_list"]()
    assert whole["truncated"] is False and whole["next_cursor"] is None
    assert len(whole["claims"]) == 5


async def test_list_cursor_survives_release_between_pages(env: Env):
    # Active A, B, C newest first; release A after page 1 -> B still listed.
    for i, rid in enumerate(["r-c", "r-b", "r-a"]):
        await env.claim(rid, thread_id=f"T-{i}", project=f"p{i}")
        env.clock.advance(seconds=1)
    first = await env.tools["identity_claim_list"](limit=1)
    assert [c["request_id"] for c in first["claims"]] == ["r-a"]
    assert first["truncated"] is True
    code = await asyncio.to_thread(
        recover.main,
        [first["claims"][0]["claim_id"], "--by", "t", "--reason", "x"],
        env.store())
    assert code == 0
    seen, cursor = [], first["next_cursor"]
    while cursor is not None:
        page = await env.tools["identity_claim_list"](limit=1, cursor=cursor)
        seen += [c["request_id"] for c in page["claims"]]
        cursor = page["next_cursor"]
    assert seen == ["r-b", "r-c"]


async def test_list_cursor_breaks_ties_on_request_id(env: Env):
    # Same claimed_at for every row: the request_id tie-break still pages
    # through all of them exactly once.
    for i in range(3):
        await env.claim(f"r-{i}", thread_id=f"T-{i}", project=f"p{i}")
    seen, cursor = [], None
    while True:
        page = await env.tools["identity_claim_list"](limit=1, cursor=cursor or "")
        seen += [c["request_id"] for c in page["claims"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == ["r-0", "r-1", "r-2"]


@pytest.mark.parametrize("cursor", [
    "garbage", "|r-1", "2026-01-01|r-1", "not-a-time|r-1", "x|bad id",
])
async def test_list_rejects_malformed_cursor(env: Env, cursor):
    await env.claim("r-1")
    out = await env.tools["identity_claim_list"](cursor=cursor)
    assert out["ok"] is False and out["error"] == "invalid_cursor"


async def test_lookup_refuses_trailing_newline_request_id(env: Env):
    await env.claim("r-1")
    out = await env.tools["identity_claim_lookup"](request_id="r-1\n")
    assert out["ok"] is False and out["error"] == "invalid_request_id"


# --- 5, 5b, 5c: replay after a lost answer --------------------------------


async def test_replay_after_lost_response(env: Env):
    # Lookup answers only the owner (stage 2 v3 §2), so run as one.
    env.principal = ALICE
    first = await env.claim("r-1")
    assert first["state"] == "active" and first["outcome"] == "claimed"
    again = await env.claim("r-1")
    assert again["state"] == "active" and again["outcome"] == "replayed"
    assert again["claim_id"] == first["claim_id"]
    looked = await env.tools["identity_claim_lookup"](request_id="r-1")
    assert looked["found"] is True and looked["state"] == "active"
    assert looked["claim_id"] == first["claim_id"]
    assert len(_rows(env.db)) == 1


async def test_lookup_unknown_request(env: Env):
    assert await env.tools["identity_claim_lookup"](request_id="r-9") == {
        "ok": True, "found": False}


async def test_replay_does_not_call_prismind_when_it_is_down(env: Env):
    first = await env.claim("r-1")
    calls = env.verifier.calls
    env.verifier.mode = "down"
    again = await env.claim("r-1")
    assert again["state"] == "active" and again["outcome"] == "replayed"
    assert again["claim_id"] == first["claim_id"]
    assert env.verifier.calls == calls


async def test_replay_after_identity_unregistered(env: Env):
    first = await env.claim("r-1")
    calls = env.verifier.calls
    env.verifier.mode = "not_registered"
    again = await env.claim("r-1")
    assert again["state"] == "active" and again["outcome"] == "replayed"
    assert again["claim_id"] == first["claim_id"]
    assert env.verifier.calls == calls


# --- 9, 9b: a released request is not re-claimed --------------------------


@pytest.mark.parametrize("prismind", ["registered", "down"])
async def test_released_request_resend_returns_released(env: Env, prismind):
    first = await env.claim("r-1")
    await env.store().release_by_human(first["claim_id"], released_by="t",
                                       reason="x")
    other = await env.claim("r-2", thread_id="T-2")
    assert other["outcome"] == "claimed"

    env.verifier.mode = prismind
    rows_before = len(_rows(env.db))
    again = await env.claim("r-1")
    assert again["state"] == "released_by_human"
    assert again["outcome"] == "replayed"
    assert again["claim_id"] == first["claim_id"]
    assert len(_rows(env.db)) == rows_before
    active = [r for r in _rows(env.db) if r["state"] == "active"]
    assert [r["request_id"] for r in active] == ["r-2"]


# --- 10, 10b: request_id bound to its arguments ---------------------------


@pytest.mark.parametrize("prismind", ["registered", "down"])
@pytest.mark.parametrize("change", [
    {"project": "q"}, {"identity": "Bohr"}, {"thread_id": "T-9"},
    {"executor": "ex-9"},
])
async def test_request_id_mismatch(env: Env, prismind, change):
    await env.claim("r-1")
    env.verifier.mode = prismind
    calls = env.verifier.calls
    out = await env.claim("r-1", **change)
    assert out["ok"] is False and out["error"] == "request_id_mismatch"
    assert "state" not in out and "outcome" not in out
    assert env.verifier.calls == calls
    assert len(_rows(env.db)) == 1


async def test_identity_spelling_variant_is_not_a_mismatch(env: Env):
    first = await env.claim("r-1", identity="Heisenberg")
    again = await env.claim("r-1", identity="heisenberg")
    assert again["outcome"] == "replayed"
    assert again["claim_id"] == first["claim_id"]


# --- 11: owner releases over MCP, CLI releases -----------------------------


async def test_11_owner_release_and_cli_release(env: Env):
    env.principal = ALICE
    first = await env.claim("r-1")
    out = await env.tools["identity_release"](claim_id=first["claim_id"],
                                              reason="turn ended")
    assert out == {"ok": True, "state": "released", "claim_id": first["claim_id"]}
    row = _rows(env.db)[0]
    assert row["state"] == "released"
    assert row["released_by"] == ALICE and row["release_via"] == "mcp"
    assert row["release_reason"] == "turn ended"
    audit = await env.store().read_audit()
    assert [a["event"] for a in audit] == ["released"]
    assert audit[0]["fields"]["via"] == "mcp"

    # The host CLI still releases (a claim with no recorded owner here).
    env.principal = None
    second = await env.claim("r-2", thread_id="T-2", identity="Bohr")
    store = env.store()
    code = await asyncio.to_thread(
        recover.main,
        [second["claim_id"], "--by", "takahito", "--reason", "stuck"], store)
    assert code == 0
    row = next(r for r in _rows(env.db) if r["request_id"] == "r-2")
    assert row["state"] == "released_by_human"
    assert row["released_by"] == "takahito"
    assert row["release_via"] == "host-cli"
    audit = await store.read_audit()
    assert [a["event"] for a in audit] == ["released", "released_by_human"]
    assert audit[1]["fields"]["actor"] == "takahito"


@pytest.mark.parametrize("argv", [
    ["c", "--reason", "x"], ["c", "--by", "t"], [],
])
async def test_cli_requires_by_reason_and_claim(env: Env, argv):
    first = await env.claim("r-1")
    if argv:
        argv[0] = first["claim_id"]
    code = await asyncio.to_thread(recover.main, argv, env.store())
    assert code == 1
    assert _rows(env.db)[0]["state"] == "active"


async def test_cli_list(env: Env, capsys):
    await env.claim("r-1")
    code = await asyncio.to_thread(recover.main, ["--list"], env.store())
    assert code == 0
    out = capsys.readouterr().out
    assert '"liveness": "alive"' in out
    assert '"truncated": false' in out


async def test_cli_list_reports_truncation(env: Env, capsys):
    await env.claim("r-1")
    await env.claim("r-2", project="q")
    code = await asyncio.to_thread(
        recover.main, ["--list", "--limit", "1"], env.store())
    assert code == 0
    out = capsys.readouterr().out
    assert '"truncated": true' in out and '"next_cursor": "' in out


async def test_20_tailnet_release_is_unauthenticated(env: Env, monkeypatch):
    env.principal = None
    first = await env.claim("r-1")
    before = _rows(env.db)

    def no_store(settings):
        raise AssertionError("identity_release opened the store")

    monkeypatch.setattr(claim_tools, "_make_store", no_store)
    for kwargs in ({"claim_id": first["claim_id"], "reason": "done"},
                   {"claim_id": "nope", "reason": ""}):
        out = await env.tools["identity_release"](**kwargs)
        assert out["ok"] is False and out["error"] == "unauthenticated"
        assert "state" not in out and "claim_id" not in out
    assert _rows(env.db) == before


# --- 13, 13b: tombstones outlive restarts and time ------------------------


async def test_released_resend_after_restart_and_long_time(env: Env):
    first = await env.claim("r-1")
    await env.store().release_by_human(first["claim_id"], released_by="t",
                                       reason="x")
    env.clock.advance(days=400)
    env.verifier.mode = "down"
    again = await env.claim("r-1")
    assert again["state"] == "released_by_human"
    assert again["outcome"] == "replayed"
    assert [r["state"] for r in _rows(env.db)] == ["released_by_human"]


@pytest.mark.parametrize("prismind", ["registered", "down"])
async def test_refused_resend_after_holder_release_stays_refused(env: Env, prismind):
    holder = await env.claim("r-1")
    refused = await env.claim("r-2", thread_id="T-2")
    assert refused["state"] == "refused"
    await env.store().release_by_human(holder["claim_id"], released_by="t",
                                       reason="x")
    env.clock.advance(days=30)
    env.verifier.mode = prismind
    again = await env.claim("r-2", thread_id="T-2")
    assert again["state"] == "refused" and again["outcome"] == "replayed"
    assert "claim_id" not in again and "holder" not in again
    assert not [r for r in _rows(env.db) if r["state"] == "active"]


# --- 14: concurrent first sends of one request_id -------------------------


async def test_concurrent_same_request_id_one_row(env: Env):
    a, b = await asyncio.gather(env.claim("r-1"), env.claim("r-1"))
    assert sorted([a["outcome"], b["outcome"]]) == ["claimed", "replayed"]
    assert a["claim_id"] == b["claim_id"]
    assert a["state"] == b["state"] == "active"
    assert len(_rows(env.db)) == 1


async def test_integrity_error_rereads_and_replays(env: Env, monkeypatch):
    first = await env.claim("r-1")
    store = env.store()
    real_row = IdentityClaimStore._row
    misses = {"n": 0}

    async def stale_first_read(conn, column, value):
        # The first in-transaction read misses the row, as if it were not
        # there yet; the INSERT then hits the PRIMARY KEY.
        if column == "request_id" and misses["n"] == 0:
            misses["n"] += 1
            return None
        return await real_row(conn, column, value)

    monkeypatch.setattr(IdentityClaimStore, "_row", staticmethod(stale_first_read))
    out = await store.claim(request_id="r-1", project="p",
                            identity_key="heisenberg", identity_raw="Heisenberg",
                            thread_id="T-1", executor="ex-1")
    assert out["kind"] == "replayed"
    assert out["row"]["claim_id"] == first["claim_id"]
    assert len(_rows(env.db)) == 1


# --- invariants of the module ---------------------------------------------


def test_store_never_deletes():
    assert "DELETE" not in inspect.getsource(store_module).upper().replace(
        "NO DELETE", "")


async def test_state_check_rejects_unknown_state(env: Env):
    await env.claim("r-1")
    with sqlite3.connect(env.db) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE identity_claims SET state = 'expired'")


async def test_principal_is_null_in_stage_1(env: Env):
    await env.claim("r-1")
    await env.claim("r-2", thread_id="T-2")
    assert {r["principal"] for r in _rows(env.db)} == {None}


# --- stage 2: owner checks ------------------------------------------------


async def test_principal_recorded_from_the_token(env: Env):
    env.principal = ALICE
    out = await env.claim("r-1")
    assert out["owner_bound"] is True
    assert _rows(env.db)[0]["principal"] == ALICE


async def test_12_mcp_release_refusals(env: Env):
    env.principal = None
    null_row = await env.claim("r-null", identity="Bohr")
    env.principal = ALICE
    mine = await env.claim("r-a")
    release = env.tools["identity_release"]

    out = await release(claim_id="nope", reason="x")
    assert out["error"] == "not_found"
    # No recorded owner: refused even to a (human) principal.
    for who in (ALICE, "google:takahito@example.com"):
        env.principal = who
        out = await release(claim_id=null_row["claim_id"], reason="x")
        assert out["error"] == "owner_unknown" and "state" not in out
    env.principal = BOB
    out = await release(claim_id=mine["claim_id"], reason="x")
    assert out["error"] == "not_owner" and "state" not in out
    env.principal = ALICE
    out = await release(claim_id=mine["claim_id"], reason="  ")
    assert out["error"] == "invalid_argument"
    assert (await release(claim_id=mine["claim_id"], reason="x"))["ok"] is True
    out = await release(claim_id=mine["claim_id"], reason="x")
    assert out["error"] == "stale" and out["state"] == "released"
    assert {r["request_id"]: r["state"] for r in _rows(env.db)} == {
        "r-null": "active", "r-a": "released"}
    assert len(await env.store().read_audit()) == 1


async def test_12b_owner_checks_come_before_stale(env: Env):
    """Release and heartbeat check the owner before the state: a non-owner's
    refusal (``not_owner`` / ``owner_unknown`` / ``unauthenticated``) does not
    carry the claim's lifecycle state. ``not_owner`` and ``owner_unknown``
    still tell an existing claim from ``not_found`` and whether an owner is
    recorded; ``unauthenticated`` (release) is answered before the store is
    opened, so it reveals neither (test 20)."""
    env.principal = None
    null_row = await env.claim("r-null", identity="Bohr")
    env.principal = ALICE
    mine = await env.claim("r-a")
    release = env.tools["identity_release"]
    hb = env.tools["identity_heartbeat"]
    assert (await release(claim_id=mine["claim_id"], reason="x"))["ok"] is True
    res = await env.store().release_by_human(
        null_row["claim_id"], released_by="takahito", reason="host")
    assert res["result"] == "released"
    # (caller, claim, release error, heartbeat error); a caller with no
    # principal never gets past `unauthenticated` on release (test 20).
    cases = [(BOB, mine, "not_owner", "not_owner"),
             (None, mine, "unauthenticated", "not_owner"),
             (ALICE, null_row, "owner_unknown", "owner_unknown"),
             (BOB, null_row, "owner_unknown", "owner_unknown")]
    for who, claim, rel_error, hb_error in cases:
        env.principal = who
        for out, error in (
                (await release(claim_id=claim["claim_id"], reason="x"), rel_error),
                (await hb(claim_id=claim["claim_id"]), hb_error)):
            assert out["ok"] is False and out["error"] == error, (who, out)
            assert "state" not in out, (who, out)
    # The owner of each still gets stale.
    env.principal = ALICE
    assert (await release(claim_id=mine["claim_id"], reason="x"))["error"] == "stale"
    assert (await hb(claim_id=mine["claim_id"]))["error"] == "stale"
    env.principal = None
    assert (await hb(claim_id=null_row["claim_id"]))["error"] == "stale"
    assert {r["request_id"]: r["state"] for r in _rows(env.db)} == {
        "r-null": "released_by_human", "r-a": "released"}


@pytest.mark.parametrize("prismind", ["registered", "down"])
async def test_15_owner_released_resend_stays_released(env: Env, prismind):
    env.principal = ALICE
    first = await env.claim("r-1")
    await env.tools["identity_release"](claim_id=first["claim_id"], reason="x")
    env.verifier.mode = prismind
    again = await env.claim("r-1")
    assert again["state"] == "released" and again["outcome"] == "replayed"
    assert again["claim_id"] == first["claim_id"]
    assert len(_rows(env.db)) == 1
    env.verifier.mode = "registered"
    fresh = await env.claim("r-2")
    assert fresh["state"] == "active" and fresh["claim_id"] != first["claim_id"]


async def test_16_concurrent_mcp_and_cli_release_one_wins(env: Env):
    env.principal = ALICE
    first = await env.claim("r-1")
    cid = first["claim_id"]
    mcp_out, cli_out = await asyncio.gather(
        env.tools["identity_release"](claim_id=cid, reason="mcp"),
        env.store().release_by_human(cid, released_by="takahito", reason="cli"),
    )
    wins = [mcp_out.get("ok") is True, cli_out["result"] == "released"]
    assert sum(wins) == 1
    if wins[0]:
        assert cli_out["result"] == "stale"
    else:
        assert mcp_out["error"] == "stale"
    assert len(await env.store().read_audit()) == 1


async def test_17_other_principal_resend_is_mismatch(env: Env):
    env.principal = ALICE
    await env.claim("r-1")
    for who in (BOB, None):
        env.principal = who
        out = await env.claim("r-1")
        assert out["error"] == "request_id_mismatch"
        assert out["fields"] == ["principal"]
        assert "claim_id" not in out and "state" not in out


def test_17_principal_is_not_an_argument():
    for name in ("identity_claim", "identity_claim_lookup",
                 "identity_heartbeat", "identity_release"):
        src = inspect.getsource(claim_tools.register_tools)
        sig = src[src.index(f"async def {name}("):]
        sig = sig[:sig.index(")")]
        assert "principal" not in sig, name


async def test_17_principal_never_in_answers(env: Env):
    env.principal = ALICE
    first = await env.claim("r-1")
    await env.tools["identity_heartbeat"](claim_id=first["claim_id"])
    answers = [first, await env.tools["identity_release"](
        claim_id=first["claim_id"], reason="x")]
    answers.append(await env.claim("r-1"))
    answers.append(await env.tools["identity_claim_lookup"](request_id="r-1"))
    answers.append(await env.tools["identity_claim_list"](include_inactive=True))
    assert _rows(env.db)[0]["released_by"] == ALICE
    for out in answers:
        assert "alice@example.com" not in repr(out)
    listed = answers[-1]["claims"][0]
    assert "principal" not in listed and "released_by" not in listed
    assert listed["owner_bound"] is True


async def test_list_row_fields_are_the_allowlist(env: Env):
    env.principal = ALICE
    await env.claim("r-1")
    listed = (await env.tools["identity_claim_list"]())["claims"][0]
    assert set(listed) <= set(claim_tools._PUBLIC_ROW_FIELDS) | {"owner_bound"}
    assert "principal" not in claim_tools._PUBLIC_ROW_FIELDS
    assert "released_by" not in claim_tools._PUBLIC_ROW_FIELDS


def test_public_row_drops_unknown_columns():
    """A column the allowlist does not name stays private by default."""
    row = {"request_id": "r-1", "state": "active", "principal": ALICE,
           "released_by": ALICE, "future_secret_column": "s3cret"}
    out = claim_tools._public_row(row)
    assert out["request_id"] == "r-1" and out["state"] == "active"
    assert "future_secret_column" not in out
    assert "principal" not in out and "released_by" not in out
    assert out["owner_bound"] is True


async def test_18_heartbeat_owner_checks(env: Env):
    env.principal = None
    null_row = await env.claim("r-null", identity="Bohr")
    env.principal = ALICE
    mine = await env.claim("r-a")
    hb = env.tools["identity_heartbeat"]
    env.clock.advance(seconds=10)
    cases = [(BOB, mine, "not_owner"), (ALICE, null_row, "owner_unknown"),
             (None, mine, "not_owner")]
    for who, claim, error in cases:
        env.principal = who
        out = await hb(claim_id=claim["claim_id"])
        assert out["ok"] is False and out["error"] == error
    assert {r["last_heartbeat_at"] for r in _rows(env.db)} == {None}
    # Owners still beat: a NULL claim from a caller with no principal, too.
    env.principal = None
    assert (await hb(claim_id=null_row["claim_id"]))["ok"] is True
    env.principal = ALICE
    assert (await hb(claim_id=mine["claim_id"]))["ok"] is True


async def test_21_lookup_owner_checks(env: Env):
    env.principal = None
    await env.claim("r-null", identity="Bohr")
    env.principal = ALICE
    mine = await env.claim("r-a")
    look = env.tools["identity_claim_lookup"]
    cases = [(BOB, "r-a", "not_owner"), (ALICE, "r-null", "owner_unknown"),
             (None, "r-null", "owner_unknown"), (None, "r-a", "not_owner")]
    for who, rid, error in cases:
        env.principal = who
        out = await look(request_id=rid)
        assert out == {"ok": False, "error": error, "message": out["message"]}
    env.principal = ALICE
    out = await look(request_id="r-a")
    assert out["found"] is True and out["claim_id"] == mine["claim_id"]
    assert out["state"] == "active"


async def test_22_same_principal_other_request_is_refused(env: Env):
    env.principal = ALICE
    first = await env.claim("r-1")
    second = await env.claim("r-2", thread_id="T-2")
    assert second["state"] == "refused"
    assert first["claim_id"] not in repr(second)
    # The same request_id and arguments is an idempotent resend, unchanged.
    again = await env.claim("r-1")
    assert again["outcome"] == "replayed" and again["claim_id"] == first["claim_id"]


@pytest.mark.parametrize("prismind", ["registered", "down"])
async def test_23_tailnet_recovers_by_resend(env: Env, prismind):
    env.principal = None
    first = await env.claim("r-1")
    env.verifier.mode = prismind
    again = await env.claim("r-1")
    assert again["outcome"] == "replayed" and again["claim_id"] == first["claim_id"]
    out = await env.claim("r-1", executor="ex-2")
    assert out["error"] == "request_id_mismatch"
