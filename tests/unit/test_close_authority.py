"""``_close_authority``: the permission half of a close, with no state proof.

PR-C0 of T-unit4-turn-request-idempotency (Bohr msg-2290 §3, table msg-2292
§1, Einstein's go on msg-2294; human ruling msg-2224 A: permission checks run on a
replay, state checks do not). Nothing in production calls it yet -- PR-C wires
it into the replay path -- so this file is what pins its contract:

- each stored kind is allowed exactly when the author holds the permission
  that kind names, judged against the thread as it is *now*;
- anything it cannot place is refused (fail-closed);
- it agrees with ``_enforce_close_policies`` on every close the golden matrix
  lets through, except the one row the table refuses on purpose.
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
    ("owner-close/human-not-owner", "human", _thread(), "unspecified", False, REFUSED),
    ("owner-close/no-owner", FERMI, _thread(None), "unspecified", False, REFUSED),
    # human_override / naysayer_approved: the human only.
    ("human_override/human", "human", _thread(), "human_override", True, None),
    ("human_override/agent", "Heisenberg", _thread(), "human_override", True, REFUSED),
    ("naysayer_approved/human", "human", _thread(), "naysayer_approved", True, None),
    ("naysayer_approved/agent", FERMI, _thread(), "naysayer_approved", True, REFUSED),
    # pr_gate_ledger: non-human, non-owner, driver-opened ledger thread.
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
        (_thread(), "unspecified", True),                   # override, no claim
        (_thread(), None, True),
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


async def test_it_agrees_with_the_close_policies_on_every_allowed_close() -> None:
    """Walk the golden matrix. Wherever ``_enforce_close_policies`` lets a
    close through *with a claim*, ``_close_authority`` given that stored claim
    and the same thread allows the same author; so a replay of any close the
    first post permitted passes its permission check.

    Two rows are excluded and pinned separately below:

    - ``owner_override=False``: the first post leaves the owner check to
      Conclair, so only author == owner is a close that was ever stored.
    - ``owner_override=True`` with no claim: the table (msg-2292 §1) refuses
      it, and the first post produces it in two places -- see the next test.
    """
    checked = 0
    for mode, author, kind in golden.GROUPS:
        if kind == "unreadable":
            continue
        for row in await golden.observe_group(mode, author, kind):
            result = row["result"]
            if result["action"] != "proceed":
                continue
            gated, history, _reasons, _head = row["case"]
            thread = golden._thread(kind, author, gated)
            sanction = result["close_sanction"]
            stored_kind = None if sanction is None else sanction["kind"]
            if result["owner_override"] is False:
                if thread.get("owner") != author:
                    continue
            elif stored_kind is None:
                continue
            with patch.object(chatroom_tools, "_settings", golden._settings(mode)):
                verdict = await _authority(
                    author=author, thread=thread, kind=stored_kind,
                    owner_override=result["owner_override"], settings_mode=mode,
                )
            assert verdict is None, (mode, author, kind, row["case"], verdict)
            checked += 1
    assert checked > 0


async def test_the_unclaimed_overrides_the_first_post_produces_are_refused() -> None:
    """Recorded for PR-C, not decided here. The first post sets
    ``owner_override=True`` with no ``close_sanction`` in two cases the matrix
    reaches: the human closing a thread they own (or one with no owner), and
    a ledger close whose GitHub evidence is short. The table refuses a stored
    close like that as unprovable, so its replay is refused too (fail-closed,
    not a widening). This test pins that the case exists and how it ends."""
    seen_human = False
    for mode in ("gate_on", "gate_off"):
        for row in await golden.observe_group(mode, "human", "self"):
            result = row["result"]
            if result["action"] == "proceed" and result["close_sanction"] is None:
                assert result["owner_override"] is True
                seen_human = True
    assert seen_human
    refused = await _authority(
        author="human", thread=_thread("human"), kind="unspecified", owner_override=True
    )
    assert _outcome(refused) == UNPROVABLE
