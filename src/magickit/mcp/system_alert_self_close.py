"""System-alert self-close carve-out -- "may the sweeper close its own alert?"

SpirrowGames/spirrow-magickit#180; design spirrow-magickit
T-system-alert-self-close-carve-out v0.3 (msg-2898, as amended by msg-2900
and msg-2902). The mindwire half is SpirrowGames/spirrow-mindwire#690
(merge commit 587950f8), designed in spirrow-mindwire
T-sweeper-cannot-close-its-own-system-alerts msg-11937; the scope was approved
by Takahito in msg-11860.

## The problem this closes

mindwire's gate-bootstrap sweeper runs as ``orchestrator``, a registered
identity with ``allowed_roles=[]``. It opens a ``system-alert`` thread when a
project has no ``.mindwire-gate`` and closes it once one appears -- but the
close is refused at the closeable_roles stage with ``RoleNotAllowedToClose``,
because none of its (zero) roles is a closing role.

## The rule

The hook in ``chatroom_close_thread`` overrides only that refusal, and only
when the carve-out is enabled, the close names no ``role`` and requests no
other carve-out or override, AND the request's verified principal
(``current_principal()``, read only from the verified access token) equals
the principal configured for ``author`` in
``system_alert_self_close.principals`` (see
``chatroom._system_alert_self_close_admits``). That map is empty by default,
and an instance without auth never has a principal: in either case nothing
is admitted, whatever the thread and the trailer say. Pinned by
``tests/unit/test_system_alert_self_close.py::test_an_impersonated_sweeper_with_a_valid_trailer_is_refused_unread``.
Only then does :func:`assess_system_alert_self_close` decide, from the
thread as read and the summary as sent:

1. ``thread.owner`` is a non-empty str and equals ``author``;
2. ``author`` is one of the configured ``closers`` (exact match);
3. ``thread.tags`` is a list of str containing ``system-alert`` and exactly one
   of the configured ``kinds``;
4. the last non-empty line of ``summary_content`` is exactly the trailer
   ``[system-alert-self-close] author=<A> kind=<K> verdict=<V> ref=<R> sha=<S>``
   and no other line carries the marker, where ``A == author``, ``K`` is the
   kind matched in 3, ``V`` and ``R`` are in that kind's allow-lists, and
   ``S`` is a 40-hex lowercase sha.

Every other outcome keeps the original refusal (pinned by
``tests/unit/test_system_alert_self_close.py::test_a_failed_condition_returns_the_original_refusal``).
The naysayer gate and Conclair's owner check still run after an admitted
close: this carve-out removes the closeable_roles stage and nothing else, so
it is not an owner bypass (``owner_override`` stays False and no
``close_sanction`` is claimed). Pinned by
``::test_the_naysayer_gate_still_runs_after_the_carve_out``,
``::test_the_owner_check_is_not_bypassed`` and
``::test_mindwires_golden_payload_closes_its_own_alert``.

## What this does not establish

- Magickit checks the trailer's form and that author, owner and tags agree.
  Whether ``.mindwire-gate`` is really at that ref and sha is NOT checked here;
  mindwire's ``gate_bootstrap.py`` is what guarantees it.
- ``author`` on its own is not authenticated at the MCP layer (see the note
  on ``CLOSEABLE_ROLES``), so this carve-out does not trust it: the hook
  binds it to a verified principal before the thread is read (see "The rule"
  above; PR-gate #188 rounds 1-2). This module's predicate is pure and checks
  only the thread and the trailer; it does no authentication itself.
- The tag condition is judged on the thread as read before the close. It is
  not re-checked at close time. If a second kind is ever configured, a tag
  merely *added* between the read and the close can break "exactly one kind";
  and Conclair's owner check guarantees only that the owner matches, not that
  the tag condition still holds. No lock is taken for this (design v0.3,
  Obj-2-2).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: The tag every thread this carve-out may close carries.
SYSTEM_ALERT_TAG = "system-alert"

#: The marker that starts the trailer line.
TRAILER_MARKER = "[system-alert-self-close]"

_TRAILER_RE = re.compile(
    "^"
    + re.escape(TRAILER_MARKER)
    + r" author=(\S+) kind=(\S+) verdict=(\S+) "
    r"ref=(\S+) sha=([0-9a-f]{40})$"
)

# Refusal codes. They are returned by the predicate and logged by the hook;
# the MCP response is the original RoleNotAllowedToClose envelope, unchanged
# (design v0.2 Obj-1-3: no new response contract).
REASON_OWNER_MALFORMED = "owner_malformed"
REASON_TAGS_MALFORMED = "tags_malformed"
REASON_OWNER_MISMATCH = "owner_mismatch"
REASON_CLOSER_NOT_CONFIGURED = "closer_not_configured"
REASON_NOT_SYSTEM_ALERT = "not_system_alert"
REASON_KIND_TAG_COUNT = "kind_tag_count"
REASON_TRAILER_MISSING = "trailer_missing"
REASON_TRAILER_DUPLICATED = "trailer_duplicated"
REASON_TRAILER_AUTHOR_MISMATCH = "trailer_author_mismatch"
REASON_TRAILER_KIND_MISMATCH = "trailer_kind_mismatch"
REASON_VERDICT_NOT_ALLOWED = "verdict_not_allowed"
REASON_REF_NOT_ALLOWED = "ref_not_allowed"
#: Assigned by the hook, not by the predicate: the thread read failed or did
#: not return a thread mapping, so the predicate was never called.
REASON_THREAD_UNREADABLE = "thread_unreadable"
#: Assigned by the hook, not by the predicate: the request carries no verified
#: principal, or not the one configured for the claimed closer, so the thread
#: is not even read (PR-gate #188 round 2).
REASON_CALLER_UNVERIFIED = "caller_unverified"


@dataclass(frozen=True)
class Verdict:
    """``closable`` True only when every condition held; else ``reason`` names
    the first one that did not."""

    closable: bool
    reason: str | None = None


def _refuse(reason: str) -> Verdict:
    return Verdict(False, reason)


def _is_str_list(value: Any) -> bool:
    return type(value) is list and all(type(item) is str for item in value)


def _last_non_empty_line(lines: list[str]) -> int | None:
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip():
            return index
    return None


def assess_system_alert_self_close(
    *,
    author: str,
    thread: dict[str, Any],
    summary_content: str,
    closers: list[str],
    kinds: dict[str, dict[str, list[str]]],
) -> Verdict:
    """Decide whether ``author`` may close ``thread`` under this carve-out.

    Pure: no I/O. ``closers`` and ``kinds`` are the loaded settings, whose
    shapes ``Settings`` validates at load time. ``thread`` comes from
    Conclair and is not trusted: ``owner`` and ``tags`` are type-checked
    before any comparison, so a string ``tags`` can never satisfy a
    membership test by substring (design v0.2 Obj-1-1). Pinned by
    ``tests/unit/test_system_alert_self_close.py::test_malformed_tags_are_refused``.
    """
    owner = thread.get("owner")
    if type(owner) is not str or not owner:
        return _refuse(REASON_OWNER_MALFORMED)
    tags = thread.get("tags")
    if not _is_str_list(tags):
        return _refuse(REASON_TAGS_MALFORMED)
    if author != owner:
        return _refuse(REASON_OWNER_MISMATCH)
    if author not in closers:
        return _refuse(REASON_CLOSER_NOT_CONFIGURED)
    if SYSTEM_ALERT_TAG not in tags:
        return _refuse(REASON_NOT_SYSTEM_ALERT)
    matched = [kind for kind in kinds if kind in tags]
    if len(matched) != 1:
        return _refuse(REASON_KIND_TAG_COUNT)
    kind = matched[0]

    # Split on "\n" only, then drop a single trailing "\r" so a CRLF body
    # reads the same; no other surrounding whitespace is forgiven.
    lines = [line[:-1] if line.endswith("\r") else line for line in summary_content.split("\n")]
    last = _last_non_empty_line(lines)
    if last is None:
        return _refuse(REASON_TRAILER_MISSING)
    match = _TRAILER_RE.fullmatch(lines[last])
    if match is None:
        return _refuse(REASON_TRAILER_MISSING)
    if any(TRAILER_MARKER in line for line in lines[:last] + lines[last + 1 :]):
        return _refuse(REASON_TRAILER_DUPLICATED)
    trailer_author, trailer_kind, verdict, ref, _sha = match.groups()
    if trailer_author != author:
        return _refuse(REASON_TRAILER_AUTHOR_MISMATCH)
    if trailer_kind != kind:
        return _refuse(REASON_TRAILER_KIND_MISMATCH)
    allowed = kinds[kind]
    if verdict not in allowed["verdicts"]:
        return _refuse(REASON_VERDICT_NOT_ALLOWED)
    if ref not in allowed["refs"]:
        return _refuse(REASON_REF_NOT_ALLOWED)
    return Verdict(True)
