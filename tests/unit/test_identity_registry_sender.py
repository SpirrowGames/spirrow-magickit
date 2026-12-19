"""The registry sender (``core/identity_registry_sender.py``).

Thread spirrow-magickit/T-chatroom-ops-pass-identity, PR-A1 (design v0.5-v0.8).
The fake Conclair below applies Conclair's ``decide_registry_put`` rules
(initial / stale / resend / conflict / advance) to one stored
``(generation, sha, names)``, and can lose a request before or after commit.

What is pinned here:

- the hash is Conclair's set hash;
- start-up resends; an unchanged list with ``pending=False`` sends nothing
  until the 10-minute resend; a changed list bumps the generation once;
- persist-then-PUT: a crash after persisting resends the same generation;
- a PUT whose success was not confirmed (transport error, lost answer) is
  resent on the next poll with the same generation, and a lost answer after
  commit is accepted as a resend without a bump;
- a Prismind failure, an empty list, and a list with one bad name send nothing;
- 409 and stale recover by re-reading both sides; a matching hash persists
  Conclair's generation and clears ``pending``; a sender holding an old
  generation writes only after re-reading both sides, and then only at
  Conclair's generation + 1; a malformed GET snapshot changes nothing;
- every PUT attempt, the periodic resend included, sets ``pending`` until
  confirmed; a generation bump past ``GENERATION_MAX`` is refused;
- a state file that is not UTF-8 is treated as lost;
- no identity value reaches the log from a Prismind failure;
- the name check agrees with Conclair's ``IDENTIFIER_RE`` at its boundaries;
- a process without the lock sends nothing; a second process cannot take it;
- a change made by a process that does not hold the lock is pushed by the
  holder on its next poll;
- ``list_identities`` is parsed fail-closed.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog

from magickit.adapters.prismind import PrismindAdapter, parse_list_identities
from magickit.core.identity_registry_sender import (
    GENERATION_MAX,
    IdentityRegistrySender,
    ProcessLock,
    StateFile,
    SyncState,
    invalid_name_indexes,
    names_sha256,
)


class FakeConclair:
    def __init__(self) -> None:
        self.generation: int | None = None
        self.sha: str | None = None
        self.names: list[str] = []
        self.puts: list[tuple[int, list[str]]] = []
        #: "before" = fail without committing; "after" = commit, then lose the answer.
        self.fail_next: str | None = None

    async def put_identities(self, *, generation: int, names: list[str]) -> dict[str, Any]:
        self.puts.append((generation, list(names)))
        if self.fail_next == "before":
            self.fail_next = None
            raise httpx.ConnectError("down")
        sha = names_sha256(names)
        if self.generation is None or generation > self.generation:
            decision = "write"
        elif generation < self.generation:
            decision = "stale"
        elif sha == self.sha:
            decision = "resend"
        else:
            decision = "conflict"
        if decision == "conflict":
            return {
                "error_type": "RegistryGenerationConflict",
                "error": "conflict",
                "details": {"generation": generation, "stored_generation": self.generation},
            }
        if decision == "write":
            self.generation, self.sha, self.names = generation, sha, sorted(set(names))
        if self.fail_next == "after":
            self.fail_next = None
            raise httpx.ReadTimeout("answer lost")
        return {
            "applied": decision == "write",
            "generation": self.generation,
            "count": len(self.names),
        }

    async def get_identities(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "names_sha256": self.sha,
            "synced_at": None,
            "names": list(self.names),
        }


class Source:
    def __init__(self, names: list[str]) -> None:
        self.names = names
        self.fail = False

    async def __call__(self) -> list[str]:
        if self.fail:
            raise RuntimeError("prismind down")
        return list(self.names)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(
    tmp_path: Path,
    names: list[str],
    conclair: FakeConclair | None = None,
    clock: Clock | None = None,
) -> tuple[IdentityRegistrySender, Source, FakeConclair, StateFile, Clock]:
    source = Source(names)
    conclair = conclair or FakeConclair()
    state = StateFile(tmp_path / "sync.json")
    clock = clock or Clock()
    sender = IdentityRegistrySender(
        source=source,
        conclair=conclair,
        state_file=state,
        lock=ProcessLock(tmp_path / "sync.json.lock"),
        resend_seconds=600,
        clock=clock,
    )
    return sender, source, conclair, state, clock


def test_names_sha256_matches_conclair_definition() -> None:
    expected = hashlib.sha256(b"Bohr\nEinstein").hexdigest()
    assert names_sha256(["Einstein", "Bohr", "Einstein"]) == expected


async def test_first_poll_sends_generation_one_and_clears_pending(tmp_path: Path) -> None:
    sender, _, conclair, state, _ = make(tmp_path, ["Bohr", "Einstein"])
    assert sender.pending is True
    assert await sender.tick() == "applied"
    assert conclair.puts == [(1, ["Bohr", "Einstein"])]
    assert state.load() == SyncState(1, names_sha256(["Bohr", "Einstein"]))
    assert sender.pending is False


async def test_unchanged_list_sends_nothing_until_resend_interval(tmp_path: Path) -> None:
    sender, _, conclair, _, clock = make(tmp_path, ["Bohr"])
    await sender.tick()
    clock.now += 30
    assert await sender.tick() == "idle"
    clock.now += 569  # 599 s since the confirmed send
    assert await sender.tick() == "idle"
    assert len(conclair.puts) == 1
    clock.now += 2
    assert await sender.tick() == "resend"
    assert conclair.puts[-1][0] == 1


async def test_changed_list_bumps_generation_once(tmp_path: Path) -> None:
    sender, source, conclair, state, _ = make(tmp_path, ["Bohr"])
    await sender.tick()
    source.names = ["Bohr", "Heisenberg"]
    assert await sender.tick() == "applied"
    assert conclair.puts[-1] == (2, ["Bohr", "Heisenberg"])
    assert state.load().generation == 2
    assert await sender.tick() == "idle"


async def test_restart_resends_same_generation(tmp_path: Path) -> None:
    sender, _, conclair, _, _ = make(tmp_path, ["Bohr"])
    await sender.tick()
    sender._lock.release()  # the old process is gone
    # A new process over the same state file: start-up resend, no bump.
    restarted, _, _, _, _ = make(tmp_path, ["Bohr"], conclair=conclair)
    assert await restarted.tick() == "resend"
    assert conclair.puts[-1][0] == 1
    assert conclair.generation == 1


async def test_crash_after_persist_before_put_resends_same_generation(tmp_path: Path) -> None:
    sender, _, conclair, state, _ = make(tmp_path, ["Bohr"])
    await sender.tick()
    # Simulate: the change was persisted as generation 2, then the process died.
    new = ["Bohr", "Einstein"]
    state.save(SyncState(2, names_sha256(new)))
    sender._lock.release()  # the process died here
    restarted, _, _, _, _ = make(tmp_path, new, conclair=conclair)
    assert await restarted.tick() == "applied"
    assert conclair.puts[-1] == (2, new)


async def test_put_failure_is_resent_next_poll_with_same_generation(tmp_path: Path) -> None:
    sender, source, conclair, _, clock = make(tmp_path, ["Bohr"])
    await sender.tick()
    source.names = ["Bohr", "Einstein"]
    conclair.fail_next = "before"
    assert await sender.tick() == "put_unconfirmed"
    assert sender.pending is True
    assert conclair.generation == 1
    clock.now += 30
    assert await sender.tick() == "applied"
    assert [g for g, _ in conclair.puts] == [1, 2, 2]
    assert conclair.generation == 2
    assert sender.pending is False


async def test_lost_answer_after_commit_is_accepted_as_resend(tmp_path: Path) -> None:
    sender, source, conclair, _, clock = make(tmp_path, ["Bohr"])
    await sender.tick()
    source.names = ["Bohr", "Einstein"]
    conclair.fail_next = "after"
    assert await sender.tick() == "put_unconfirmed"
    assert conclair.generation == 2  # committed
    clock.now += 30
    assert await sender.tick() == "resend"
    assert conclair.generation == 2
    assert [g for g, _ in conclair.puts] == [1, 2, 2]


@pytest.mark.parametrize("names", [[], ["Bohr", "bad name"], ["Bohr", "x\ny"], ["-lead"]])
async def test_unusable_list_sends_nothing(tmp_path: Path, names: list[str]) -> None:
    sender, _, conclair, state, _ = make(tmp_path, names)
    assert await sender.tick() == "source_unusable"
    assert conclair.puts == []
    assert state.load() is None


async def test_bad_name_does_not_shrink_existing_copy(tmp_path: Path) -> None:
    sender, source, conclair, _, clock = make(tmp_path, ["A", "B"])
    await sender.tick()
    source.names = ["A", "B c"]  # B became unrepresentable
    clock.now += 700
    assert await sender.tick() == "source_unusable"
    assert conclair.names == ["A", "B"]
    assert len(conclair.puts) == 1


async def test_prismind_failure_sends_nothing(tmp_path: Path) -> None:
    sender, source, conclair, _, _ = make(tmp_path, ["Bohr"])
    source.fail = True
    assert await sender.tick() == "source_unusable"
    assert conclair.puts == []


async def test_stale_with_same_list_adopts_conclair_generation(tmp_path: Path) -> None:
    conclair = FakeConclair()
    conclair.generation, conclair.sha, conclair.names = 50, names_sha256(["Bohr"]), ["Bohr"]
    sender, _, _, state, clock = make(tmp_path, ["Bohr"], conclair=conclair)  # state lost
    assert await sender.tick() == "recovered_in_sync"
    assert state.load() == SyncState(50, names_sha256(["Bohr"]))
    assert sender.pending is False
    clock.now += 601
    assert await sender.tick() == "resend"  # not stale again
    assert conclair.puts[-1][0] == 50


class SequenceSource:
    """Returns each list in turn, then repeats the last one."""

    def __init__(self, *lists: list[str]) -> None:
        self.lists = list(lists)

    async def __call__(self) -> list[str]:
        return list(self.lists.pop(0) if len(self.lists) > 1 else self.lists[0])


async def test_conflict_renumbers_from_conclair_and_persists(tmp_path: Path) -> None:
    conclair = FakeConclair()
    conclair.generation, conclair.sha, conclair.names = 1, names_sha256(["Old"]), ["Old"]
    sender, _, _, state, _ = make(tmp_path, ["Bohr"], conclair=conclair)
    state.save(SyncState(1, names_sha256(["Bohr"])))  # same gen, other list -> 409
    assert await sender.tick() == "recovered"
    assert conclair.generation == 2
    assert conclair.names == ["Bohr"]
    assert state.load() == SyncState(2, names_sha256(["Bohr"]))
    assert sender.pending is False


async def test_conflict_with_same_list_after_reread_adopts_conclair(tmp_path: Path) -> None:
    conclair = FakeConclair()
    current = ["Bohr", "Einstein"]
    conclair.generation, conclair.sha, conclair.names = 4, names_sha256(current), current
    sender, _, _, state, clock = make(tmp_path, ["Bohr"], conclair=conclair)
    state.save(SyncState(4, names_sha256(["Bohr"])))
    # First read is the old list (-> 409 at gen 4); the re-read is current.
    sender._source = SequenceSource(["Bohr"], current)  # type: ignore[assignment]
    assert await sender.tick() == "recovered_in_sync"
    assert state.load() == SyncState(4, names_sha256(current))
    assert sender.pending is False
    puts = len(conclair.puts)
    clock.now += 30
    assert await sender.tick() == "idle"  # no extra resend after a confirmed GET
    assert len(conclair.puts) == puts


async def test_stale_sender_with_old_list_does_not_overwrite_newer(tmp_path: Path) -> None:
    conclair = FakeConclair()
    newer = ["Bohr", "Einstein", "Heisenberg"]
    conclair.generation, conclair.sha, conclair.names = 7, names_sha256(newer), newer
    # This sender persisted gen 3 for an older list; its first read is still old.
    sender, _, _, state, _ = make(tmp_path, ["Bohr"], conclair=conclair)
    state.save(SyncState(3, names_sha256(["Bohr"])))
    sender._source = SequenceSource(["Bohr"], newer)  # type: ignore[assignment]
    assert await sender.tick() == "recovered_in_sync"
    assert conclair.names == newer
    assert conclair.generation == 7
    assert state.load() == SyncState(7, names_sha256(newer))


async def test_stale_sender_rereads_then_writes_current_list_at_next_generation(
    tmp_path: Path,
) -> None:
    conclair = FakeConclair()
    newer = ["Bohr", "Einstein"]
    conclair.generation, conclair.sha, conclair.names = 7, names_sha256(newer), newer
    sender, _, _, state, _ = make(tmp_path, ["Bohr"], conclair=conclair)
    state.save(SyncState(3, names_sha256(["Bohr"])))
    # Prismind really says ["Bohr"] now (an identity was removed): the sender
    # may only write it as a NEW generation after re-reading both sides.
    assert await sender.tick() == "recovered"
    assert conclair.generation == 8
    assert conclair.names == ["Bohr"]
    assert [g for g, _ in conclair.puts] == [3, 8]


async def test_tick_without_lock_sends_nothing(tmp_path: Path) -> None:
    holder = ProcessLock(tmp_path / "sync.json.lock")
    assert holder.try_acquire()
    try:
        sender, _, conclair, _, _ = make(tmp_path, ["Bohr"])
        assert await sender.tick() == "not_lock_holder"
        assert conclair.puts == []
    finally:
        holder.release()
    assert await sender.tick() == "applied"


def test_second_process_cannot_take_the_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "sync.json.lock"
    holder = ProcessLock(lock_path)
    assert holder.try_acquire()
    code = (
        "import sys; from magickit.core.identity_registry_sender import ProcessLock; "
        "print(ProcessLock(sys.argv[1]).try_acquire())"
    )
    src = str(Path(__file__).resolve().parents[2] / "src")
    env = {**__import__("os").environ, "PYTHONPATH": src}
    try:
        out = subprocess.run(
            [sys.executable, "-c", code, str(lock_path)],
            capture_output=True, text=True, env=env, check=True,
        ).stdout.strip()
        assert out == "False"
    finally:
        holder.release()
    out = subprocess.run(
        [sys.executable, "-c", code, str(lock_path)],
        capture_output=True, text=True, env=env, check=True,
    ).stdout.strip()
    assert out == "True"


async def test_change_by_non_holder_is_pushed_by_holder_next_poll(tmp_path: Path) -> None:
    sender, source, conclair, _, clock = make(tmp_path, ["Bohr"])
    await sender.tick()
    other, _, _, _, _ = make(tmp_path, ["Bohr"], conclair=conclair)
    assert await other.tick() == "not_lock_holder"
    # The non-holder's worker registers an identity in Prismind (the shared source).
    source.names = ["Bohr", "Fermi"]
    clock.now += 30
    assert await sender.tick() == "applied"
    assert conclair.names == ["Bohr", "Fermi"]
    assert conclair.generation == 2


def test_prismind_list_identities_contract() -> None:
    ok = {"success": True, "identities": [{"identity_name": "Bohr"}, {"identity_name": "x"}]}
    assert parse_list_identities(ok) == ["Bohr", "x"]
    for bad in (
        {"success": False, "identities": []},
        {"identities": [{"identity_name": "Bohr"}]},
        {"success": True},
        {"success": True, "identities": "Bohr"},
        {"success": True, "identities": [{"identity_name": "Bohr"}, {"name": "x"}]},
        {"success": True, "identities": [{"identity_name": 3}]},
        {"success": True, "identities": ["Bohr"]},
        "nonsense",
    ):
        with pytest.raises(RuntimeError):
            parse_list_identities(bad)


def test_list_identities_name_only_record_contract() -> None:
    """PR-0's reply shape, fixed in msg-3196 Obj-9-1.

    Name-only records are accepted; a bare string list is refused whole; any
    key other than ``identity_name`` is ignored and its value reaches neither
    the result nor an exception message.
    """
    secret = "persona-description-value-7f3a"
    with structlog.testing.capture_logs() as logs:
        _name_only_contract_cases(secret)
    assert secret not in repr(logs)


def _name_only_contract_cases(secret: str) -> None:
    assert parse_list_identities(
        {"success": True, "identities": [{"identity_name": "Bohr"}, {"identity_name": "Fermi"}]}
    ) == ["Bohr", "Fermi"]

    with pytest.raises(RuntimeError):
        parse_list_identities({"success": True, "identities": ["Bohr", "Fermi"]})

    extra = {
        "success": True,
        "identities": [{"identity_name": "Bohr", "persona_description": secret, "user": secret}],
    }
    assert parse_list_identities(extra) == ["Bohr"]

    with pytest.raises(RuntimeError) as excinfo:
        parse_list_identities(
            {"success": True, "identities": [{"persona_description": secret}]}
        )
    assert secret not in str(excinfo.value)


def test_sync_is_off_by_default_and_read_from_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from magickit.config import Settings

    for var in (
        "MAGICKIT_CONCLAIR_IDENTITY_SYNC_ENABLED",
        "MAGICKIT_CONCLAIR_IDENTITY_SYNC_STATE_PATH",
        "MAGICKIT_CONCLAIR_IDENTITY_SYNC_POLL_SECONDS",
        "MAGICKIT_CONCLAIR_IDENTITY_SYNC_RESEND_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)
    defaults = Settings()
    assert defaults.conclair_identity_sync_enabled is False
    assert defaults.conclair_identity_sync_poll_seconds == 30.0
    assert defaults.conclair_identity_sync_resend_seconds == 600.0
    path = tmp_path / "magickit_config.yaml"
    path.write_text(
        "identity_sync:\n  enabled: true\n  state_path: x/s.json\n"
        "  poll_seconds: 15\n  resend_seconds: 300\n",
        encoding="utf-8",
    )
    s = Settings.from_yaml(path)
    assert s.conclair_identity_sync_enabled is True
    assert s.conclair_identity_sync_state_path == "x/s.json"
    assert s.conclair_identity_sync_poll_seconds == 15
    assert s.conclair_identity_sync_resend_seconds == 300


async def test_failed_periodic_resend_sets_pending(tmp_path: Path) -> None:
    sender, _, conclair, _, clock = make(tmp_path, ["Bohr"])
    assert await sender.tick() == "applied"
    assert sender.pending is False
    clock.now += 601
    conclair.fail_next = "after"
    assert await sender.tick() == "put_unconfirmed"
    assert sender.pending is True
    clock.now += 30
    assert await sender.tick() == "resend"
    assert sender.pending is False
    assert [g for g, _ in conclair.puts] == [1, 1, 1]


async def test_generation_exhausted_on_change_keeps_state(tmp_path: Path) -> None:
    sender, _, conclair, state, _ = make(tmp_path, ["Bohr", "Einstein"])
    exhausted = SyncState(GENERATION_MAX, names_sha256(["Bohr"]))
    state.save(exhausted)
    assert await sender.tick() == "generation_exhausted"
    assert conclair.puts == []
    assert state.load() == exhausted


async def test_generation_exhausted_on_recovery_keeps_state(tmp_path: Path) -> None:
    conclair = FakeConclair()
    conclair.generation, conclair.sha, conclair.names = (
        GENERATION_MAX, names_sha256(["Old"]), ["Old"],
    )
    sender, _, _, state, _ = make(tmp_path, ["Bohr"], conclair=conclair)
    before = SyncState(3, names_sha256(["Bohr"]))
    state.save(before)
    assert await sender.tick() == "generation_exhausted"  # stale -> recovery
    assert [g for g, _ in conclair.puts] == [3]
    assert state.load() == before
    assert conclair.names == ["Old"]


class SnapshotConclair(FakeConclair):
    def __init__(self, snapshot: Any) -> None:
        super().__init__()
        self.snapshot = snapshot

    async def get_identities(self) -> Any:
        return self.snapshot


@pytest.mark.parametrize(
    "snapshot",
    [
        {"generation": 7},
        {"generation": 7, "names_sha256": None},
        {"generation": 7, "names_sha256": "abc"},
        {"generation": 7, "names_sha256": "A" * 64},
        {"generation": 0, "names_sha256": "a" * 64},
        {"generation": -5, "names_sha256": "a" * 64},
        {"generation": GENERATION_MAX + 1, "names_sha256": "a" * 64},
        {"generation": True, "names_sha256": "a" * 64},
    ],
)
async def test_malformed_recovery_snapshot_changes_nothing(
    tmp_path: Path, snapshot: dict[str, Any]
) -> None:
    conclair = SnapshotConclair(snapshot)
    conclair.generation, conclair.sha, conclair.names = 7, names_sha256(["Old"]), ["Old"]
    sender, _, _, state, _ = make(tmp_path, ["Bohr"], conclair=conclair)
    before = SyncState(3, names_sha256(["Bohr"]))
    state.save(before)
    assert await sender.tick() == "recovery_failed"
    assert [g for g, _ in conclair.puts] == [3]
    assert state.load() == before
    assert sender.pending is True


async def test_non_utf8_state_file_recovers(tmp_path: Path) -> None:
    sender, _, conclair, state, _ = make(tmp_path, ["Bohr"])
    state.path.write_bytes(b"\xff\xfe{")
    assert state.load() is None
    assert await sender.tick() == "applied"
    assert state.load() == SyncState(1, names_sha256(["Bohr"]))
    assert conclair.generation == 1


SENTINEL = "private-sentinel-identity"


def test_list_identities_errors_carry_no_identity_value() -> None:
    for bad in (
        {"success": False, "identities": [{"identity_name": SENTINEL}]},
        {"success": True, "identities": [{"identity_name": SENTINEL}, {"name": SENTINEL}]},
        [SENTINEL],
        SENTINEL,
    ):
        with pytest.raises(RuntimeError) as exc:
            parse_list_identities(bad)
        assert SENTINEL not in str(exc.value)


async def test_adapter_transport_failure_carries_no_identity_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = PrismindAdapter(sse_url="http://127.0.0.1:1/sse")

    async def failing(name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
        return False, f"bad response: {SENTINEL}"

    monkeypatch.setattr(adapter, "_call_tool_safe", failing)
    with pytest.raises(RuntimeError) as exc:
        await adapter.list_identities()
    assert SENTINEL not in str(exc.value)


async def test_source_failure_logs_no_identity_value(tmp_path: Path) -> None:
    sender, _, conclair, _, _ = make(tmp_path, ["Bohr"])

    async def leaky() -> list[str]:
        raise RuntimeError(f"upstream said {SENTINEL}")

    sender._source = leaky  # type: ignore[assignment]
    with structlog.testing.capture_logs() as logs:
        assert await sender.tick() == "source_unusable"
    assert logs
    assert SENTINEL not in repr(logs)
    assert conclair.puts == []


#: Receiver-side boundary vectors for Conclair's ``api.relay.IDENTIFIER_RE``
#: (``[A-Za-z0-9][A-Za-z0-9._-]{0,199}``, ASCII, fullmatch), as a snapshot
#: copied from Conclair on 2026-12-18. These vectors run only Magickit's
#: validator: a change on Magickit's side fails them, but a Conclair-only
#: change leaves them passing. Re-copy this table from Conclair when its rule
#: changes; a shared fixture waits for a cross-project mechanism to keep one.
@pytest.mark.parametrize(
    ("name", "accepted"),
    [
        ("a", True),
        ("0", True),
        ("a" * 200, True),
        ("a" * 201, False),
        ("a.b_c-d", True),
        ("a-", True),
        (".a", False),
        ("_a", False),
        ("-a", False),
        ("", False),
        ("a b", False),
        ("a\n", False),
        ("a\r", False),
        ("\u00e9", False),
        ("a\u00e9", False),
        ("a/b", False),
    ],
)
def test_name_check_matches_conclair_identifier_boundaries(name: str, accepted: bool) -> None:
    assert (invalid_name_indexes([name]) == []) is accepted
