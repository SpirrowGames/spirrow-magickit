"""``_close_authority``: the permission half of a close, with no state proof.

PR-C0 of T-unit4-turn-request-idempotency (Bohr msg-2290 §3, table msg-2292
§1, Einstein's go on msg-2294; human ruling msg-2224 A: permission checks run on a
replay, state checks do not). Nothing in production calls it yet -- PR-C wires
it into the replay path -- so this file is what pins its contract:

- each stored kind is allowed exactly when the author holds the permission
  that kind names, judged against the thread as it is *now*;
- anything it cannot place is refused (fail-closed);
- it agrees with ``_enforce_close_policies`` on every close the golden matrix
  lets through, read through the values Conclair *records* for that close.
  What Conclair records is taken from its published contract fixture,
  ``tests/fixtures/conclair/replay_check_close_records.v1.json``, copied from
  spirrow-conclair at the commit named in the provenance file next to it
  (T-magickit-adopt-replay-contract-fixture, Bohr msg-2740 / msg-2742).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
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


_CONCLAIR_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "conclair"
_CONCLAIR_CONTRACT = _CONCLAIR_FIXTURES / "replay_check_close_records.v1.json"
_CONCLAIR_PROVENANCE = _CONCLAIR_FIXTURES / "replay_check_close_records.v1.provenance.json"
_CONCLAIR_SCHEMA = "replay_check_close_records/v1"

ConclairKey = tuple[str, bool, str | None]


def _lf_text_sha256(path: Path) -> str:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _required(mapping: Any, field: str, where: str) -> Any:
    """``mapping[field]``, failing with *where* when the field is absent.

    A nullable field is still required: an absent one is a broken contract,
    not a ``null`` (Einstein msg-2741 Obj-2), so nothing here uses ``.get``.
    """
    if not isinstance(mapping, dict):
        pytest.fail(f"Conclair contract: {where} is not an object: {mapping!r}")
    if field not in mapping:
        pytest.fail(f"Conclair contract: {where} has no field {field!r}")
    return mapping[field]


def _is_bool(value: Any) -> bool:
    # ``type(...) is bool`` so that only a JSON boolean is accepted (msg-2741
    # Obj-1): a JSON 1 / 0 parses to an int, which compares and
    # hashes equal to True / False and would otherwise look the same key up.
    return type(value) is bool


def _is_str_or_none(value: Any) -> bool:
    return value is None or type(value) is str


def _load_conclair_contract(
    contract: Path = _CONCLAIR_CONTRACT, provenance: Path = _CONCLAIR_PROVENANCE
) -> dict[ConclairKey, dict[str, Any]]:
    """Read Conclair's replay contract fixture, keyed by
    ``(owner_relation, owner_override, sanction_kind)``.

    What this guarantees (Bohr msg-2742 §2.5, Einstein msg-2741 Obj-3): the
    copy matches the hash in its provenance file (taken over the text with
    line endings normalised to LF, as ``test_identity_normalize_port.py``
    does), and every case is well formed -- every field present, every input
    and replay value of the type the contract names, a ``stored`` case with
    a null ``refused`` and a ``refused`` case with an object carrying an int
    ``status`` and a str ``error`` (their values are Conclair's), no key
    twice. The
    rejections are pinned by
    ``tests/unit/test_close_authority.py::test_a_malformed_conclair_contract_is_refused``.

    What it does not guarantee: that the fixture is complete. How many cases
    there are and which sanction kinds exist are Conclair's contract to keep;
    Magickit only requires that every key the golden matrix looks up is
    there, and that is checked where the lookup happens.
    """
    recorded = json.loads(provenance.read_text(encoding="utf-8"))
    actual = _lf_text_sha256(contract)
    if actual != _required(recorded, "sha256_lf_text", "provenance"):
        pytest.fail(
            f"Conclair contract: {contract.name} does not match its provenance "
            f"(sha256 {actual}); re-copy it with `git show <commit>:"
            f"contracts/{contract.name}` in spirrow-conclair and update the provenance"
        )
    data = json.loads(contract.read_text(encoding="utf-8"))
    schema = _required(data, "schema", "the fixture")
    if schema != _CONCLAIR_SCHEMA:
        pytest.fail(f"Conclair contract: schema {schema!r}, expected {_CONCLAIR_SCHEMA!r}")
    cases = _required(data, "cases", "the fixture")
    if not isinstance(cases, list):
        pytest.fail(f"Conclair contract: cases is not a list: {cases!r}")
    out: dict[ConclairKey, dict[str, Any]] = {}
    for index, entry in enumerate(cases):
        where = f"cases[{index}]"
        case = _required(entry, "case", where)
        outcome = _required(entry, "outcome", where)
        refusal = _required(entry, "refused", where)
        replay = _required(entry, "replay", where)
        relation = _required(case, "owner_relation", f"{where}.case")
        override = _required(case, "owner_override", f"{where}.case")
        sanction_kind = _required(case, "sanction_kind", f"{where}.case")
        if relation not in ("author", "other"):
            pytest.fail(f"Conclair contract: {where}.case.owner_relation is {relation!r}")
        if not _is_bool(override):
            pytest.fail(f"Conclair contract: {where}.case.owner_override is {override!r}")
        if not _is_str_or_none(sanction_kind):
            pytest.fail(f"Conclair contract: {where}.case.sanction_kind is {sanction_kind!r}")
        if outcome == "stored":
            if refusal is not None:
                pytest.fail(f"Conclair contract: {where} is stored but has a refusal {refusal!r}")
            stored_override = _required(replay, "owner_override", f"{where}.replay")
            stored_kind = _required(replay, "close_sanction_kind", f"{where}.replay")
            if not _is_bool(stored_override):
                pytest.fail(
                    f"Conclair contract: {where}.replay.owner_override is {stored_override!r}"
                )
            if not _is_str_or_none(stored_kind):
                pytest.fail(
                    f"Conclair contract: {where}.replay.close_sanction_kind is {stored_kind!r}"
                )
        elif outcome == "refused":
            if replay is not None:
                pytest.fail(f"Conclair contract: {where} is refused but has a replay {replay!r}")
            # The shape only (PR #181 gate round 1, Obj-2): which status and
            # error Conclair answers with is Conclair's contract to keep.
            status = _required(refusal, "status", f"{where}.refused")
            error = _required(refusal, "error", f"{where}.refused")
            if type(status) is not int:
                pytest.fail(f"Conclair contract: {where}.refused.status is {status!r}")
            if type(error) is not str:
                pytest.fail(f"Conclair contract: {where}.refused.error is {error!r}")
        else:
            pytest.fail(f"Conclair contract: {where}.outcome is {outcome!r}")
        key: ConclairKey = (relation, override, sanction_kind)
        if key in out:
            pytest.fail(f"Conclair contract: {where} repeats the key {key!r}")
        out[key] = entry
    return out


def _producer_key(author: str, thread: dict[str, Any], result: dict[str, Any]) -> ConclairKey:
    """The contract key for what ``_enforce_close_policies`` sends Conclair.

    Its values are held to the same types the loader holds the fixture to
    (PR #181 gate round 1, Obj-1): an ``owner_override`` of 1 / 0 would
    otherwise hash equal to the fixture's ``true`` / ``false`` and pass the
    lookup. Pinned by
    ``tests/unit/test_close_authority.py::test_a_producer_value_outside_the_contract_types_is_refused``.
    """
    override = result["owner_override"]
    if not _is_bool(override):
        pytest.fail(f"producer owner_override is {override!r}, not a boolean")
    sanction = result["close_sanction"]
    kind = None if sanction is None else sanction["kind"]
    if not _is_str_or_none(kind):
        pytest.fail(f"producer close_sanction kind is {kind!r}, not a string or null")
    return ("author" if author == thread["owner"] else "other", override, kind)


def _write_contract(tmp_path: Path, data: Any) -> tuple[Path, Path]:
    contract = tmp_path / "replay_check_close_records.v1.json"
    contract.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    provenance = tmp_path / "provenance.json"
    provenance.write_text(
        json.dumps({"sha256_lf_text": _lf_text_sha256(contract)}), encoding="utf-8"
    )
    return contract, provenance


def _good_contract() -> dict[str, Any]:
    return json.loads(_CONCLAIR_CONTRACT.read_text(encoding="utf-8"))


def _stored(data: dict[str, Any]) -> dict[str, Any]:
    # Picked by outcome, not position: case order is not part of the contract.
    return next(c for c in data["cases"] if c["outcome"] == "stored")


def _refused(data: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in data["cases"] if c["outcome"] == "refused")


def _break_int_override(data: dict[str, Any]) -> None:
    _stored(data)["case"]["owner_override"] = 0


def _break_missing_replay(data: dict[str, Any]) -> None:
    del _refused(data)["replay"]


def _break_missing_sanction_kind(data: dict[str, Any]) -> None:
    del _stored(data)["case"]["sanction_kind"]


def _break_missing_stored_kind(data: dict[str, Any]) -> None:
    del _stored(data)["replay"]["close_sanction_kind"]


def _break_relation(data: dict[str, Any]) -> None:
    _stored(data)["case"]["owner_relation"] = "none"


def _break_outcome(data: dict[str, Any]) -> None:
    _stored(data)["outcome"] = "accepted"


def _break_int_stored_override(data: dict[str, Any]) -> None:
    _stored(data)["replay"]["owner_override"] = 1


def _break_refused_with_replay(data: dict[str, Any]) -> None:
    _refused(data)["replay"] = {"owner_override": False, "close_sanction_kind": None}


def _break_refused_without_refusal(data: dict[str, Any]) -> None:
    _refused(data)["refused"] = None


def _break_refusal_missing_status(data: dict[str, Any]) -> None:
    del _refused(data)["refused"]["status"]


def _break_refusal_missing_error(data: dict[str, Any]) -> None:
    del _refused(data)["refused"]["error"]


def _break_refusal_status_type(data: dict[str, Any]) -> None:
    _refused(data)["refused"]["status"] = "409"


def _break_refusal_error_type(data: dict[str, Any]) -> None:
    _refused(data)["refused"]["error"] = None


def _break_stored_with_refusal(data: dict[str, Any]) -> None:
    _stored(data)["refused"] = {"status": 409, "error": "ChatroomIntegrityError"}


def _break_duplicate(data: dict[str, Any]) -> None:
    data["cases"].append(json.loads(json.dumps(_stored(data))))


def _break_schema(data: dict[str, Any]) -> None:
    data["schema"] = "replay_check_close_records/v2"


@pytest.mark.parametrize(
    ("breaker", "message"),
    [
        (_break_int_override, "case.owner_override is 0"),
        (_break_missing_replay, "has no field 'replay'"),
        (_break_missing_sanction_kind, "has no field 'sanction_kind'"),
        (_break_missing_stored_kind, "has no field 'close_sanction_kind'"),
        (_break_relation, "case.owner_relation is 'none'"),
        (_break_outcome, "outcome is 'accepted'"),
        (_break_int_stored_override, "replay.owner_override is 1"),
        (_break_refused_with_replay, "is refused but has a replay"),
        (_break_refused_without_refusal, "refused is not an object"),
        (_break_refusal_missing_status, "has no field 'status'"),
        (_break_refusal_missing_error, "has no field 'error'"),
        (_break_refusal_status_type, "refused.status is '409'"),
        (_break_refusal_error_type, "refused.error is None"),
        (_break_stored_with_refusal, "is stored but has a refusal"),
        (_break_duplicate, "repeats the key"),
        (_break_schema, "schema"),
    ],
)
def test_a_malformed_conclair_contract_is_refused(
    tmp_path: Path, breaker: Any, message: str
) -> None:
    """Each way the contract can be broken fails the load, naming the place."""
    data = _good_contract()
    breaker(data)
    contract, provenance = _write_contract(tmp_path, data)
    with pytest.raises(pytest.fail.Exception, match=message.replace("(", r"\(")):
        _load_conclair_contract(contract, provenance)


def test_a_conclair_contract_edited_after_copying_is_refused(tmp_path: Path) -> None:
    contract, provenance = _write_contract(tmp_path, _good_contract())
    contract.write_text(contract.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match="does not match its provenance"):
        _load_conclair_contract(contract, provenance)


@pytest.mark.parametrize("override", [1, 0])
def test_a_producer_value_outside_the_contract_types_is_refused(override: int) -> None:
    """An int override must not look up the fixture's boolean case."""
    thread = {"owner": "human"}
    result = {"owner_override": override, "close_sanction": None}
    with pytest.raises(pytest.fail.Exception, match=f"owner_override is {override}"):
        _producer_key("human", thread, result)


def test_a_producer_sanction_kind_outside_the_contract_types_is_refused() -> None:
    result = {"owner_override": True, "close_sanction": {"kind": 3}}
    with pytest.raises(pytest.fail.Exception, match="kind is 3"):
        _producer_key("human", {"owner": "human"}, result)


def test_the_conclair_contract_copy_names_its_source() -> None:
    """The provenance says where the copy came from. Which commit that is
    lives in the provenance file alone (PR #181 gate round 1, Obj-5): a
    refresh edits that file and the fixture, not this test. The hash ties the
    copy to the provenance; that the bytes are the named commit's was checked
    when copying (``git show <commit>:<path>``) and is not re-checked here."""
    provenance = json.loads(_CONCLAIR_PROVENANCE.read_text(encoding="utf-8"))
    assert provenance["source_repo"] == "spirrow-conclair"
    assert provenance["source_path"] == "contracts/replay_check_close_records.v1.json"
    assert re.fullmatch(r"[0-9a-f]{40}", provenance["source_commit"])
    assert type(provenance["source_pr"]) is int
    assert _load_conclair_contract()


async def test_it_agrees_with_the_close_policies_on_every_allowed_close() -> None:
    """Walk the golden matrix. Wherever ``_enforce_close_policies`` lets a
    close through, ``_close_authority`` given the values Conclair records for
    that close (looked up in Conclair's contract fixture), and the same
    thread, allows the same author; so a replay of any close the first post
    permitted passes its permission check (Einstein msg-2327: the whole
    table, on the values Conclair returns).

    A proceed row whose key is not in the fixture fails the test rather than
    being skipped: Magickit sending something Conclair's contract does not
    cover is exactly the drift this guards against. Two kinds of row are
    not checked, and both are counted:

    - the ones the contract marks ``refused`` (a non-owner with no override):
      Conclair stores nothing, so there is nothing to replay. The matrix does
      reach them (1905 rows, measured at e444009 on 2026-12-16), and
      ``refused > 0`` keeps that path from silently disappearing;
    - the ``owner_none`` rows: ``threads.owner`` is NOT NULL in Conclair, so
      a close on an ownerless thread is never stored (msg-2740 §4). Only that
      golden kind may be ownerless; any other ownerless proceed row fails.
      How ``_close_authority`` judges an ownerless thread is pinned directly
      by ``test_settled_with_no_owner_is_unprovable_for_a_configured_closer``
      and ``test_the_human_replay_passes_even_after_the_owner_changes``.
    """
    contract = _load_conclair_contract()
    checked = 0
    unclaimed = 0
    refused = 0
    ownerless = 0
    for mode, author, kind in golden.GROUPS:
        if kind == "unreadable":
            continue
        for row in await golden.observe_group(mode, author, kind):
            result = row["result"]
            if result["action"] != "proceed":
                continue
            gated, _history, _reasons, _head = row["case"]
            thread = golden._thread(kind, author, gated)
            if thread["owner"] is None:
                if kind != "owner_none":
                    pytest.fail(
                        f"ownerless proceed row outside owner_none: "
                        f"{(mode, author, kind, row['case'])!r}"
                    )
                ownerless += 1
                continue
            key = _producer_key(author, thread, result)
            if key not in contract:
                pytest.fail(
                    f"no Conclair contract case for key {key!r} "
                    f"(mode={mode}, author={author}, kind={kind}, case={row['case']!r})"
                )
            entry = contract[key]
            if entry["outcome"] == "refused":
                refused += 1
                continue
            stored_override = entry["replay"]["owner_override"]
            stored_kind = entry["replay"]["close_sanction_kind"]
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
    assert ownerless > 0
    assert refused > 0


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
