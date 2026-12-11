"""``_close_authority``: the permission half of a close, with no state proof.

PR-C0 of T-unit4-turn-request-idempotency (Bohr msg-2290 §3, table msg-2292
§1, Einstein's go on msg-2294; human ruling msg-2224 A: permission checks run on a
replay, state checks do not). Nothing in production calls it yet -- PR-C wires
it into the replay path -- so this file is what pins its contract:

- each stored kind is allowed exactly when the author holds the permission
  that kind names, judged against the thread as it is *now*;
- anything it cannot place is refused (fail-closed);
- it agrees with ``_enforce_close_policies`` on every close the golden matrix
  lets through, read through the values Conclair *records* for that close
  (PR-C, Bohr msg-2541 §2: Conclair stores ``owner_override`` as
  ``sent and author != owner``, and a sanction only when author != owner).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from magickit.mcp.tools import chatroom as chatroom_tools
from tests.unit import test_close_policy_golden as golden

FERMI = "Fermi"


def _thread(owner: Any = FERMI, *, ledger: bool = False) -> dict[str, Any]:
    if ledger:
        return {"owner": "orchestrator", "tags": ["pr-review"], "title": "PR-gate o/r#1"}
    return {"owner": owner, "tags": ["design"], "title": "a design thread"}


async def _authority(
    *,
    author: str,
    thread: Any,
    kind: Any,
    owner_override: Any,
    settings_mode: str = "gate_on",
) -> dict[str, Any] | None:
    lookups: list[str] = []
    with (
        patch.object(chatroom_tools, "_settings", golden._settings(settings_mode)),
        patch.object(chatroom_tools, "_prismind_adapter", return_value=golden._prismind(lookups)),
    ):
        return await chatroom_tools._close_authority(
            author=author, thread=thread, kind=kind, owner_override=owner_override
        )


def _outcome(envelope: dict[str, Any] | None) -> str | None:
    if envelope is None:
        return None
    if envelope["error_type"] == "SettledDispositionNotClosableError":
        return f"settled:{envelope['details']['reason']}"
    return envelope["error_type"]


REFUSED = chatroom_tools.CLOSE_AUTHORITY_REFUSED
UNPROVABLE = chatroom_tools.REPLAY_AUTHORITY_UNPROVABLE
CLOSER = golden.CLOSER

# (id, author, thread, kind, owner_override, expected outcome; None = allowed)
ROWS: list[tuple[str, str, dict[str, Any], Any, bool, str | None]] = [
    # owner_override=False: the current owner, nobody else.
    ("owner-close/owner", FERMI, _thread(), "unspecified", False, None),
    ("owner-close/owner-none-kind", FERMI, _thread(), None, False, None),
    ("owner-close/other", "Heisenberg", _thread(), "unspecified", False, REFUSED),
    ("owner-close/human-not-owner", "human", _thread(), "unspecified", False, None),
    ("owner-close/human-none-kind", "human", _thread(), None, False, None),
    ("owner-close/no-owner", FERMI, _thread(None), "unspecified", False, REFUSED),
    # human_override / naysayer_approved: the human only.
    ("human_override/human", "human", _thread(), "human_override", True, None),
    ("human_override/agent", "Heisenberg", _thread(), "human_override", True, REFUSED),
    ("naysayer_approved/human", "human", _thread(), "naysayer_approved", True, None),
    ("naysayer_approved/agent", FERMI, _thread(), "naysayer_approved", True, REFUSED),
    # pr_gate_ledger: non-human, non-owner, driver-opened ledger thread.
    # owner_override=True, no sanction (msg-2326 §2): the human, or the ledger
    # carve-out's caller.
    ("unclaimed/human", "human", _thread(), "unspecified", True, None),
    ("unclaimed/human-no-owner", "human", _thread(None), "unspecified", True, None),
    ("unclaimed/ledger", "Heisenberg", _thread(ledger=True), "unspecified", True, None),
    ("unclaimed/agent", "Heisenberg", _thread(), "unspecified", True, REFUSED),
    ("unclaimed/owner", FERMI, _thread(), "unspecified", True, REFUSED),
    ("unclaimed/ledger-owner", "orchestrator", _thread(ledger=True), "unspecified", True,
     REFUSED),
    ("ledger/agent", "Heisenberg", _thread(ledger=True), "pr_gate_ledger", True, None),
    ("ledger/human", "human", _thread(ledger=True), "pr_gate_ledger", True, REFUSED),
    ("ledger/owner", "orchestrator", _thread(ledger=True), "pr_gate_ledger", True, REFUSED),
    ("ledger/not-ledger", "Heisenberg", _thread(), "pr_gate_ledger", True, REFUSED),
    # settled_disposition: configured, registered closer; non-human owner.
    ("settled/closer", CLOSER, _thread(), "settled_disposition", True, None),
    ("settled/human", "human", _thread(), "settled_disposition", True, "settled:human_caller"),
    ("settled/not-configured", "Heisenberg", _thread(), "settled_disposition", True,
     "settled:closer_not_configured"),
    ("settled/unregistered", "Ghost", _thread(), "settled_disposition", True,
     "settled:closer_unregistered"),
    ("settled/owner-is-author", CLOSER, _thread(CLOSER), "settled_disposition", True,
     "settled:owner_is_author"),
    ("settled/owner-human", CLOSER, _thread("human"), "settled_disposition", True,
     "settled:owner_human"),
    ("settled/owner-humanreg", CLOSER, _thread("Fermi2"), "settled_disposition", True,
     "settled:owner_human"),
    ("settled/owner-unreg", CLOSER, _thread("Nobody"), "settled_disposition", True,
     "settled:owner_unresolved"),
    ("settled/owner-flaky", CLOSER, _thread("Flaky"), "settled_disposition", True,
     "settled:owner_lookup_unavailable"),
]


@pytest.mark.parametrize(
    ("author", "thread", "kind", "owner_override", "expected"),
    [row[1:] for row in ROWS],
    ids=[row[0] for row in ROWS],
)
async def test_each_kind_allows_and_refuses(
    author: str, thread: dict[str, Any], kind: Any, owner_override: bool, expected: str | None
) -> None:
    result = await _authority(
        author=author, thread=thread, kind=kind, owner_override=owner_override
    )
    assert _outcome(result) == expected, result


async def test_settled_without_settings_is_refused() -> None:
    result = await _authority(
        author=CLOSER, thread=_thread(), kind="settled_disposition", owner_override=True,
        settings_mode="none",
    )
    assert _outcome(result) == "settled:settings_unavailable"


async def test_the_current_owner_decides_not_the_one_at_first_post() -> None:
    """Einstein msg-2293: a changed owner refuses the former owner's replay."""
    assert await _authority(
        author=FERMI, thread=_thread(FERMI), kind="unspecified", owner_override=False
    ) is None
    moved = await _authority(
        author=FERMI, thread=_thread("Bohr"), kind="unspecified", owner_override=False
    )
    assert _outcome(moved) == REFUSED


@pytest.mark.parametrize(
    ("thread", "kind", "owner_override"),
    [
        (None, "unspecified", False),                       # thread unreadable
        (_thread(), None, True),                            # override, no kind
        (_thread(), "mystery_kind", True),                  # unknown kind
        (_thread(), 7, True),                               # not a string
        (_thread(), "human_override", None),                # override missing
        (_thread(), "human_override", "true"),              # override not a bool
        (_thread(), "pr_gate_ledger", False),               # claim without override
    ],
)
async def test_unprovable_stored_closes_are_refused(
    thread: Any, kind: Any, owner_override: Any
) -> None:
    """Every author is refused, the human included: nothing here names a
    permission that could be checked."""
    for author in ("human", FERMI, CLOSER):
        result = await _authority(
            author=author, thread=thread, kind=kind, owner_override=owner_override
        )
        assert _outcome(result) == UNPROVABLE, (author, result)


async def test_settled_with_no_owner_is_unprovable_for_a_configured_closer() -> None:
    """The caller checks still win first (a human is refused as the human),
    but a configured closer on an ownerless thread has no owner whose kind
    could be checked."""
    result = await _authority(
        author=CLOSER, thread=_thread(None), kind="settled_disposition", owner_override=True
    )
    assert _outcome(result) == UNPROVABLE


def _conclair_records(
    author: str, thread: dict[str, Any], owner_override: bool, sanction: dict[str, Any] | None
) -> tuple[bool, str | None] | None:
    """What Conclair stores for a close Magickit sent, as replay-check returns it.

    Mirrors spirrow-conclair ``api/messages.py`` at ``5cc7534``:
    ``owner_override`` is recorded only when it took effect (``author !=
    owner``, line 247), and a sanction only for a close whose author is not
    the owner (``unspecified`` when none was sent, line 374). ``None`` means
    Conclair refuses the close (not the owner and no override), so nothing is
    stored and there is nothing to replay.
    """
    owner = thread.get("owner")
    not_owner = author != owner
    if not_owner and not owner_override:
        return None
    recorded_override = owner_override and not_owner
    if not not_owner:
        return recorded_override, None
    kind = chatroom_tools.SANCTION_UNSPECIFIED if sanction is None else sanction["kind"]
    return recorded_override, kind


async def test_it_agrees_with_the_close_policies_on_every_allowed_close() -> None:
    """Walk the golden matrix. Wherever ``_enforce_close_policies`` lets a
    close through, ``_close_authority`` given the values Conclair records for
    that close, and the same thread, allows the same author; so a replay of
    any close the first post permitted passes its permission check
    (Einstein msg-2327: the whole table, on the values Conclair returns).

    No row is excluded: the only skipped rows are the ones Conclair itself
    refuses (a non-owner with no override), which store nothing.
    """
    checked = 0
    unclaimed = 0
    for mode, author, kind in golden.GROUPS:
        if kind == "unreadable":
            continue
        for row in await golden.observe_group(mode, author, kind):
            result = row["result"]
            if result["action"] != "proceed":
                continue
            gated, _history, _reasons, _head = row["case"]
            thread = golden._thread(kind, author, gated)
            recorded = _conclair_records(
                author, thread, result["owner_override"], result["close_sanction"]
            )
            if recorded is None:
                continue
            stored_override, stored_kind = recorded
            if stored_kind in (None, chatroom_tools.SANCTION_UNSPECIFIED):
                unclaimed += 1
            with patch.object(chatroom_tools, "_settings", golden._settings(mode)):
                verdict = await _authority(
                    author=author, thread=thread, kind=stored_kind,
                    owner_override=stored_override, settings_mode=mode,
                )
            assert verdict is None, (mode, author, kind, row["case"], verdict)
            checked += 1
    assert checked > 0
    assert unclaimed > 0


async def test_the_human_replay_passes_even_after_the_owner_changes() -> None:
    """msg-2328 / msg-2541: a human closing a thread they own is recorded by
    Conclair as ``owner_override=False`` with no sanction. Its replay passes
    against the current owner, and still passes once the owner has changed.
    The first post produces exactly this close (the golden matrix reaches
    it)."""
    seen = False
    for mode in ("gate_on", "gate_off"):
        for row in await golden.observe_group(mode, "human", "self"):
            result = row["result"]
            if result["action"] == "proceed" and result["close_sanction"] is None:
                assert result["owner_override"] is True
                seen = True
    assert seen
    for owner in ("human", FERMI, "Bohr"):
        assert await _authority(
            author="human", thread=_thread(owner), kind=None, owner_override=False
        ) is None, owner
    # The ownerless thread: recorded as override with ``unspecified``.
    assert await _authority(
        author="human", thread=_thread(None), kind="unspecified", owner_override=True
    ) is None


async def test_a_non_human_former_owner_is_refused_after_the_owner_changes() -> None:
    """msg-2541 §3 / Einstein msg-2293: the human predicate does not cover an
    agent, so the agent's own close replays only while it still owns."""
    assert await _authority(
        author=FERMI, thread=_thread(FERMI), kind=None, owner_override=False
    ) is None
    moved = await _authority(
        author=FERMI, thread=_thread("Bohr"), kind=None, owner_override=False
    )
    assert _outcome(moved) == REFUSED


async def test_an_unclaimed_ledger_close_replays_when_the_carve_out_applies() -> None:
    """A ledger close whose GitHub evidence was short is stored with override
    and ``unspecified``. Its replay passes for the carve-out's caller, and is
    refused once the thread no longer qualifies; the evidence is a state
    proof and is not asked for again."""
    assert await _authority(
        author="Heisenberg", thread=_thread(ledger=True), kind="unspecified",
        owner_override=True,
    ) is None
    gone = await _authority(
        author="Heisenberg", thread=_thread(), kind="unspecified", owner_override=True
    )
    assert _outcome(gone) == REFUSED


async def test_an_unclaimed_close_by_anyone_else_is_refused() -> None:
    """msg-2326 §2: neither the human nor the ledger carve-out's caller."""
    for author, thread in (
        ("Heisenberg", _thread()),
        (FERMI, _thread()),
        ("orchestrator", _thread(ledger=True)),
        (CLOSER, _thread()),
    ):
        result = await _authority(
            author=author, thread=thread, kind="unspecified", owner_override=True
        )
        assert _outcome(result) == REFUSED, (author, result)
