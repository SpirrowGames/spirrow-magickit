"""Registry sender: push Prismind's identity names to Conclair's registry copy.

Thread: spirrow-magickit/T-chatroom-ops-pass-identity, PR-A1 (design v0.5
msg-2928, v0.6 msg-2930, v0.7 msg-3094, v0.8 msg-3096). The receiving side is
Conclair's ``PUT /v1/identities`` (conclair#44), whose sender contract is:
one serial sender, a persisted generation, the same generation always names
the same list, resend at start / after a change / every 10 minutes.

How this module meets it:

* **Off by default.** ``conclair_identity_sync_enabled`` is ``False``; the
  task is started from ``main.py``'s lifespan only when it is ``True``. The
  conditions for turning it on in production are written only in the comment
  on ``conclair_identity_sync_enabled`` in ``config.py`` (msg-3875, design
  v2.1 msg-3927); none of that is decided here.
* **One sender.** The flag is set on one instance only, and inside a host an
  OS-level non-blocking exclusive lock on ``<state_path>.lock`` decides which
  process sends; a process without the lock sends nothing and retries the lock
  each poll. Pinned by
  tests/unit/test_identity_registry_sender.py::test_second_process_cannot_take_the_lock
  and ::test_tick_without_lock_sends_nothing.
* **Change detection by polling, not notification** (v0.7 Obj-6-2). Every
  ``poll_seconds`` (30 s) the sender reads ``list_identities`` and hashes the
  name set. A changed hash bumps the generation, persists it, then PUTs. The
  poll is the detection interval only; time to a completed sync is not
  guaranteed (v0.8 Obj-7-1).
* **Persist, then PUT.** The generation and hash are written to the state file
  before the PUT, so a crash between the two resends the same generation with
  the same list. ``pending`` (in memory only) is set ``True``
  immediately before every PUT attempt -- the 10-minute resend included -- and
  cleared only when a 2xx (or a recovery GET) confirms the generation; while it
  is ``True`` every poll resends the same generation. A process starts with
  ``pending=True``, which is the start-up resend. Pinned by
  tests/unit/test_identity_registry_sender.py::test_failed_periodic_resend_sets_pending.
* **Generation bound.** A bump past ``GENERATION_MAX`` is never persisted or
  sent: the existing valid state is kept and the poll reports
  ``generation_exhausted``. Pinned by
  tests/unit/test_identity_registry_sender.py::test_generation_exhausted_on_change_keeps_state
  and ::test_generation_exhausted_on_recovery_keeps_state.
* **Fail closed.** A Prismind failure, an empty list, or any name outside
  Conclair's ``IDENTIFIER_RE`` aborts that poll's PUT entirely -- no name is
  dropped individually, so the copy is never shrunk by a bad record (v0.6
  Obj-5-4). Only the count and positions of bad names are logged.
* **Recovery re-reads both sides** (v0.6 Obj-5-3, v0.7 Obj-6-3). On a 409
  conflict or a stale answer the sender re-reads Prismind and
  ``GET /v1/identities``. Same hash: persist Conclair's generation and hash and
  clear ``pending`` (Einstein's v0.8 advisory: the GET confirmed the sync). Different:
  renumber to Conclair's generation + 1, persist, PUT once. It never renumbers
  from the PUT response alone. A GET whose generation is outside
  ``1..GENERATION_MAX`` or whose ``names_sha256`` is not a 64-hex digest
  establishes neither branch: the recovery fails and no state changes. Pinned by
  tests/unit/test_identity_registry_sender.py::test_malformed_recovery_snapshot_changes_nothing.
* **Logs carry no identity values.** Source failures are logged by exception
  class only, and the Prismind adapter's exceptions carry only a failure
  category. Pinned by
  tests/unit/test_identity_registry_sender.py::test_source_failure_logs_no_identity_value.

Chatroom producer note (OBL-CHATROOM-PRODUCER-READER-SURFACE): this module
posts nothing into a chatroom thread. Its only output besides the PUT is the
service log.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol

from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: Conclair's ``api.relay.IDENTIFIER_RE`` (copied; Conclair refuses the whole
#: PUT with 422 if any name does not ``fullmatch`` it).
IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", re.ASCII)

#: Conclair's ``PutIdentitiesRequest.generation`` upper bound (BIGINT).
GENERATION_MAX = 2**63 - 1

CONFLICT_ERROR_TYPE = "RegistryGenerationConflict"

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)


def _valid_generation(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= GENERATION_MAX
    )


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value) is not None


def names_sha256(names: Iterable[str]) -> str:
    """sha256 of the name *set*, exactly as Conclair's ``names_sha256``.

    De-duplicated, sorted, joined with ``\\n``. The two must agree, or the
    recovery path's "already in sync" comparison would never hold. Pinned by
    tests/unit/test_identity_registry_sender.py::test_names_sha256_matches_conclair_definition.
    """
    joined = "\n".join(sorted(set(names)))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def invalid_name_indexes(names: list[str]) -> list[int]:
    """Positions of names Conclair would refuse (same test as its ``check_names``)."""
    return [
        i
        for i, name in enumerate(names)
        if "\r" in name or "\n" in name or IDENTIFIER_RE.fullmatch(name) is None
    ]


@dataclass(frozen=True)
class SyncState:
    """What was persisted before the last PUT: the generation and its name hash."""

    generation: int
    sha256: str


class StateFile:
    """The persisted ``{generation, sha256}``. Written atomically (tmp + replace)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> SyncState | None:
        """The stored state, or ``None`` when absent or unreadable.

        An unreadable file (including bytes that are not UTF-8) is treated like
        a lost one: the next PUT then meets a 409 or a stale answer and the
        recovery path renumbers from Conclair. Pinned by
        tests/unit/test_identity_registry_sender.py::test_non_utf8_state_file_recovers.
        """
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except UnicodeDecodeError:
            logger.warning("identity sync state corrupt", path=str(self.path))
            return None
        except OSError as e:
            logger.warning("identity sync state unreadable", path=str(self.path), error=str(e))
            return None
        try:
            data = json.loads(raw)
            generation = data["generation"]
            sha = data["sha256"]
        except (ValueError, KeyError, TypeError):
            logger.warning("identity sync state corrupt", path=str(self.path))
            return None
        if not _valid_generation(generation) or not _valid_sha256(sha):
            logger.warning("identity sync state corrupt", path=str(self.path))
            return None
        return SyncState(generation=generation, sha256=sha)

    def save(self, state: SyncState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"generation": state.generation, "sha256": state.sha256}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)


class ProcessLock:
    """Non-blocking exclusive OS lock on one file, held until ``release``.

    ``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows. Both lock per open
    file, so two ``ProcessLock`` objects on the same path conflict even inside
    one process, as two worker processes would.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fh: IO[str] | None = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def try_acquire(self) -> bool:
        if self._fh is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None


class ConclairRegistry(Protocol):
    """The two ``ChatroomAdapter`` methods the sender uses."""

    async def put_identities(self, *, generation: int, names: list[str]) -> dict[str, Any]: ...

    async def get_identities(self) -> dict[str, Any]: ...


NameSource = Callable[[], Awaitable[list[str]]]


class IdentityRegistrySender:
    """One poll at a time; ``tick`` returns a short outcome label (logged, tested)."""

    def __init__(
        self,
        *,
        source: NameSource,
        conclair: ConclairRegistry,
        state_file: StateFile,
        lock: ProcessLock,
        resend_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._conclair = conclair
        self._state_file = state_file
        self._lock = lock
        self._resend_seconds = resend_seconds
        self._clock = clock
        #: ``True`` until a 2xx confirms the persisted generation. Starts
        #: ``True`` so the first poll of a process is the start-up resend.
        self.pending = True
        self._last_confirmed_at: float | None = None

    async def _names(self) -> list[str] | None:
        """The current name list, or ``None`` when this poll must not send."""
        try:
            names = await self._source()
        except Exception as e:  # noqa: BLE001 -- any source failure is fail-closed
            # Class name only: a source's message may quote identity records.
            logger.warning(
                "identity sync: list_identities failed", error_type=type(e).__name__
            )
            return None
        if not names:
            logger.warning("identity sync: empty identity list, not sending")
            return None
        bad = invalid_name_indexes(names)
        if bad:
            # Count and positions only, never the values (v0.6 Obj-5-4).
            logger.error(
                "identity sync: names outside IDENTIFIER_RE, not sending",
                invalid_count=len(bad),
                invalid_indexes=bad,
            )
            return None
        return sorted(set(names))

    def _confirm(self) -> None:
        self.pending = False
        self._last_confirmed_at = self._clock()

    async def tick(self) -> str:
        if not self._lock.try_acquire():
            return "not_lock_holder"
        names = await self._names()
        if names is None:
            return "source_unusable"
        sha = names_sha256(names)
        state = self._state_file.load()
        if state is None or state.sha256 != sha:
            generation = (state.generation if state else 0) + 1
            if generation > GENERATION_MAX:
                logger.error("identity sync: generation exhausted, not sending")
                return "generation_exhausted"
            state = SyncState(generation=generation, sha256=sha)
            self._state_file.save(state)
            self.pending = True
        elif not self.pending:
            last = self._last_confirmed_at
            if last is not None and self._clock() - last < self._resend_seconds:
                return "idle"
        return await self._put(state, names, recover=True)

    async def _put(self, state: SyncState, names: list[str], *, recover: bool) -> str:
        # Unconfirmed from here until a 2xx says otherwise (periodic resend too).
        self.pending = True
        try:
            resp = await self._conclair.put_identities(
                generation=state.generation, names=names
            )
        except Exception as e:  # noqa: BLE001 -- unconfirmed: stays pending
            logger.warning(
                "identity sync: PUT unconfirmed", generation=state.generation, error=str(e)
            )
            return "put_unconfirmed"
        if not isinstance(resp, dict):
            return "put_unconfirmed"
        if resp.get("error_type") == CONFLICT_ERROR_TYPE:
            return await self._recover("conflict") if recover else "recovery_failed"
        stored = resp.get("generation")
        if (
            "error_type" in resp
            or not isinstance(resp.get("applied"), bool)
            or not isinstance(stored, int)
            or isinstance(stored, bool)
        ):
            logger.warning(
                "identity sync: PUT refused",
                generation=state.generation,
                error_type=resp.get("error_type"),
            )
            return "put_unconfirmed"
        if stored == state.generation:
            self._confirm()
            return "applied" if resp["applied"] else "resend"
        if stored > state.generation:
            return await self._recover("stale") if recover else "recovery_failed"
        logger.warning(
            "identity sync: PUT answered an older generation",
            generation=state.generation,
            stored_generation=stored,
        )
        return "put_unconfirmed"

    async def _recover(self, why: str) -> str:
        """Re-read Prismind and Conclair; never renumber from the PUT answer alone."""
        logger.warning("identity sync: recovering", reason=why)
        names = await self._names()
        if names is None:
            return "recovery_failed"
        sha = names_sha256(names)
        try:
            view = await self._conclair.get_identities()
        except Exception as e:  # noqa: BLE001
            logger.warning("identity sync: GET /v1/identities failed", error=str(e))
            return "recovery_failed"
        stored_gen = view.get("generation") if isinstance(view, dict) else None
        stored_sha = view.get("names_sha256") if isinstance(view, dict) else None
        if (
            not isinstance(view, dict)
            or "error_type" in view
            or not _valid_generation(stored_gen)
            or not _valid_sha256(stored_sha)
        ):
            logger.warning("identity sync: GET /v1/identities unusable")
            return "recovery_failed"
        if stored_sha == sha:
            state = SyncState(generation=stored_gen, sha256=sha)
            self._state_file.save(state)
            self._confirm()
            return "recovered_in_sync"
        if stored_gen >= GENERATION_MAX:
            logger.error("identity sync: generation exhausted, not renumbering")
            return "generation_exhausted"
        state = SyncState(generation=stored_gen + 1, sha256=sha)
        self._state_file.save(state)
        result = await self._put(state, names, recover=False)
        return "recovered" if result in ("applied", "resend") else result


async def run_forever(sender: IdentityRegistrySender, *, poll_seconds: float) -> None:
    """Poll until cancelled. One failing poll never ends the loop."""
    while True:
        try:
            outcome = await sender.tick()
            if outcome not in ("idle", "not_lock_holder"):
                logger.info("identity sync poll", outcome=outcome, pending=sender.pending)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("identity sync poll crashed", error=str(e))
        await asyncio.sleep(poll_seconds)
