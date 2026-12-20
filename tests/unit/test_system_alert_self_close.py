"""System-alert self-close carve-out (SpirrowGames/spirrow-magickit#180).

Design: spirrow-magickit T-system-alert-self-close-carve-out v0.3 (msg-2898,
amended by msg-2900 and msg-2902). mindwire half: SpirrowGames/spirrow-mindwire#690
(merge commit 587950f8).

The weight is on refusals. Each test breaks one condition, and the wrapper
tests check that a refusal returns the *original* closeable_roles envelope
unchanged (design v0.2 Obj-1-3) and never reaches Conclair's close.

Limit of the contract test: the "isolated store" is a fake Conclair whose
``close_thread`` applies the same owner check Conclair does (author == owner)
and nothing else. It is not Conclair; the owner-closes-own-thread path it
stands in for is unchanged by this PR.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from magickit.config import Settings
from magickit.mcp import system_alert_self_close as sasc
from magickit.mcp.system_alert_self_close import assess_system_alert_self_close
from magickit.mcp.tools import chatroom as chatroom_tools

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mindwire"
PAYLOAD_FIXTURE = FIXTURES / "system_alert_self_close_payload.json"
PAYLOAD_PROVENANCE = FIXTURES / "system_alert_self_close_payload.provenance.json"

GATE_TAG = "gate:naysayer"
AUTHOR = "orchestrator"
PRINCIPAL = "google:sweeper@example.com"
PROJECT = "spirrow-example"
THREAD = "T-gate-bootstrap-example"
SHA = "0123456789abcdef0123456789abcdef01234567"
TAGS = ["system-alert", "gate-bootstrap"]

DEFAULT_KINDS = Settings().system_alert_self_close_kinds
DEFAULT_CLOSERS = Settings().system_alert_self_close_closers


def _trailer(
    *,
    author: str = AUTHOR,
    kind: str = "gate-bootstrap",
    verdict: str = "declared",
    ref: str = "worktree",
    sha: str = SHA,
) -> str:
    return (
        f"[system-alert-self-close] author={author} kind={kind} "
        f"verdict={verdict} ref={ref} sha={sha}"
    )


def _summary(trailer: str | None = None) -> str:
    return "System alert resolved.\n\n- verdict: `declared`\n\n" + (
        _trailer() if trailer is None else trailer
    )


def _thread(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "thread_id": THREAD,
        "title": "gate missing",
        "owner": AUTHOR,
        "status": "active",
        "tags": list(TAGS),
        "last_msg_id": "msg-1",
    }
    base.update(kw)
    return base


def _assess(
    *,
    author: str = AUTHOR,
    thread: dict[str, Any] | None = None,
    summary: str | None = None,
    closers: list[str] | None = None,
    kinds: dict[str, dict[str, list[str]]] | None = None,
) -> sasc.Verdict:
    return assess_system_alert_self_close(
        author=author,
        thread=thread if thread is not None else _thread(),
        summary_content=summary if summary is not None else _summary(),
        closers=DEFAULT_CLOSERS if closers is None else closers,
        kinds=DEFAULT_KINDS if kinds is None else kinds,
    )


# --------------------------------------------------------------------------- #
# the pure predicate
# --------------------------------------------------------------------------- #


def test_the_default_case_is_closable() -> None:
    assert _assess() == sasc.Verdict(True)


@pytest.mark.parametrize("verdict", ["declared", "stale_worktree"])
@pytest.mark.parametrize("ref", ["worktree", "origin/HEAD", "origin/main", "origin/develop"])
def test_every_approved_verdict_and_ref_is_closable(verdict: str, ref: str) -> None:
    assert _assess(summary=_summary(_trailer(verdict=verdict, ref=ref))).closable is True


def test_trailing_blank_lines_and_crlf_are_tolerated() -> None:
    summary = _summary().replace("\n", "\r\n") + "\r\n\n  \n"
    assert _assess(summary=summary).closable is True


@pytest.mark.parametrize("owner", [None, "", 1, ["orchestrator"], {"orchestrator": 1}])
def test_a_malformed_owner_is_refused(owner: Any) -> None:
    assert _assess(thread=_thread(owner=owner)).reason == sasc.REASON_OWNER_MALFORMED


def test_a_missing_owner_is_refused() -> None:
    thread = _thread()
    del thread["owner"]
    assert _assess(thread=thread).reason == sasc.REASON_OWNER_MALFORMED


@pytest.mark.parametrize(
    "tags",
    [
        # The substring trap (Einstein msg-2899 Obj-1-1): a str would satisfy
        # both ``in`` tests without either tag being present.
        "not-system-alert gate-bootstrap-extra",
        {"system-alert": 1, "gate-bootstrap": 1},
        None,
        ["system-alert", "gate-bootstrap", 1],
        ("system-alert", "gate-bootstrap"),
    ],
)
def test_malformed_tags_are_refused(tags: Any) -> None:
    assert _assess(thread=_thread(tags=tags)).reason == sasc.REASON_TAGS_MALFORMED


def test_missing_tags_are_refused() -> None:
    thread = _thread()
    del thread["tags"]
    assert _assess(thread=thread).reason == sasc.REASON_TAGS_MALFORMED


def test_owner_other_than_author_is_refused() -> None:
    assert _assess(thread=_thread(owner="Fermi")).reason == sasc.REASON_OWNER_MISMATCH


def test_an_owner_that_is_not_a_configured_closer_is_refused() -> None:
    verdict = _assess(
        author="Fermi",
        thread=_thread(owner="Fermi"),
        summary=_summary(_trailer(author="Fermi")),
    )
    assert verdict.reason == sasc.REASON_CLOSER_NOT_CONFIGURED


def test_closers_match_exactly() -> None:
    assert _assess(closers=["Orchestrator"]).reason == sasc.REASON_CLOSER_NOT_CONFIGURED


def test_without_the_system_alert_tag_it_is_refused() -> None:
    verdict = _assess(thread=_thread(tags=["gate-bootstrap"]))
    assert verdict.reason == sasc.REASON_NOT_SYSTEM_ALERT


def test_no_kind_tag_is_refused() -> None:
    verdict = _assess(thread=_thread(tags=["system-alert"]))
    assert verdict.reason == sasc.REASON_KIND_TAG_COUNT


def test_two_kind_tags_are_refused() -> None:
    kinds = {
        **DEFAULT_KINDS,
        "other-alert": {"verdicts": ["declared"], "refs": ["worktree"]},
    }
    verdict = _assess(
        thread=_thread(tags=["system-alert", "gate-bootstrap", "other-alert"]), kinds=kinds
    )
    assert verdict.reason == sasc.REASON_KIND_TAG_COUNT


@pytest.mark.parametrize(
    "summary",
    [
        "",
        "\n\n",
        "no trailer at all",
        # the trailer exists but is not on the last non-empty line
        _trailer() + "\n\nthanks",
        # surrounding whitespace is not forgiven
        "body\n " + _trailer(),
        "body\n" + _trailer() + " ",
        # sha forms the regex refuses
        _summary(_trailer(sha="none")),
        _summary(_trailer(sha=SHA[:7])),
        _summary(_trailer(sha=SHA.upper())),
        _summary(_trailer(sha=SHA + "0")),
        # an extra field
        _summary(_trailer() + " extra=1"),
    ],
)
def test_a_missing_or_malformed_trailer_is_refused(summary: str) -> None:
    assert _assess(summary=summary).reason == sasc.REASON_TRAILER_MISSING


def test_two_trailer_lines_are_refused() -> None:
    summary = _trailer() + "\n\n" + _trailer()
    assert _assess(summary=summary).reason == sasc.REASON_TRAILER_DUPLICATED


def test_a_marker_elsewhere_in_the_body_is_refused() -> None:
    summary = "quoting [system-alert-self-close] here\n" + _trailer()
    assert _assess(summary=summary).reason == sasc.REASON_TRAILER_DUPLICATED


def test_a_trailer_author_other_than_the_caller_is_refused() -> None:
    verdict = _assess(summary=_summary(_trailer(author="Fermi")))
    assert verdict.reason == sasc.REASON_TRAILER_AUTHOR_MISMATCH


def test_a_trailer_kind_other_than_the_tag_is_refused() -> None:
    verdict = _assess(summary=_summary(_trailer(kind="other-alert")))
    assert verdict.reason == sasc.REASON_TRAILER_KIND_MISMATCH


@pytest.mark.parametrize("verdict", ["missing", "Declared", "clare"])
def test_a_verdict_outside_the_allow_list_is_refused(verdict: str) -> None:
    result = _assess(summary=_summary(_trailer(verdict=verdict)))
    assert result.reason == sasc.REASON_VERDICT_NOT_ALLOWED


@pytest.mark.parametrize("ref", ["main", "origin/feature/x", "HEAD", "origin/HEADX"])
def test_a_ref_outside_the_allow_list_is_refused(ref: str) -> None:
    assert _assess(summary=_summary(_trailer(ref=ref))).reason == sasc.REASON_REF_NOT_ALLOWED


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #


def _load(tmp_path: Any, body: str) -> Settings:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    return Settings.from_yaml(path)


def test_the_carve_out_ships_disabled_with_180s_initial_values() -> None:
    settings = Settings()
    assert settings.system_alert_self_close_enabled is False
    assert settings.system_alert_self_close_closers == ["orchestrator"]
    assert settings.system_alert_self_close_kinds == {
        "gate-bootstrap": {
            "verdicts": ["declared", "stale_worktree"],
            "refs": ["worktree", "origin/HEAD", "origin/main", "origin/develop"],
        }
    }
    # No closer is bound to a verified principal, so nothing is admitted
    # until a person configures one (PR-gate #188 round 2).
    assert settings.system_alert_self_close_principals == {}


def test_the_shipped_config_file_leaves_it_disabled() -> None:
    root = Path(__file__).resolve().parents[2]
    settings = Settings.from_yaml(root / "config" / "magickit_config.yaml")
    assert settings.system_alert_self_close_enabled is False


def test_yaml_enables_it_with_a_real_bool(tmp_path: Any) -> None:
    settings = _load(tmp_path, "system_alert_self_close:\n  enabled: true\n")
    assert settings.system_alert_self_close_enabled is True
    assert settings.system_alert_self_close_closers == ["orchestrator"]
    assert settings.system_alert_self_close_kinds == DEFAULT_KINDS


@pytest.mark.parametrize("value", ["'true'", "1", "'yes'", "null", "[true]"])
def test_a_non_bool_enabled_loads_as_false(tmp_path: Any, value: str) -> None:
    with patch("magickit.config._config_logger") as log:
        settings = _load(tmp_path, f"system_alert_self_close:\n  enabled: {value}\n")
    assert settings.system_alert_self_close_enabled is False
    assert log.warning.called


def test_a_well_formed_principals_block_is_loaded(tmp_path: Any) -> None:
    settings = _load(
        tmp_path,
        f"system_alert_self_close:\n  principals:\n    orchestrator: {PRINCIPAL}\n"
        f"  confined_principals: [{PRINCIPAL}]\n",
    )
    assert settings.system_alert_self_close_principals == {AUTHOR: PRINCIPAL}
    assert settings.system_alert_self_close_confined_principals == [PRINCIPAL]


@pytest.mark.parametrize(
    "value",
    [
        "google:sweeper@example.com",
        "[orchestrator]",
        "'null-valued'",
        "\n    orchestrator: ''",
        "\n    orchestrator: 'google:a b'",
        "\n    orchestrator: [google:x]",
        "\n    orchestrator: 1",
        "\n    'release bot': google:x",
    ],
)
def test_a_malformed_principals_block_is_refused(tmp_path: Any, value: str) -> None:
    with pytest.raises(ValueError, match="principals"):
        _load(tmp_path, f"system_alert_self_close:\n  principals: {value}\n")


def test_a_present_but_empty_principals_key_is_refused(tmp_path: Any) -> None:
    with pytest.raises(ValueError, match="principals is present but empty"):
        _load(tmp_path, "system_alert_self_close:\n  principals:\n")


def test_yaml_without_the_block_keeps_the_defaults(tmp_path: Any) -> None:
    settings = _load(tmp_path, "mcp:\n  port: 8114\n")
    assert settings.system_alert_self_close_enabled is False
    assert settings.system_alert_self_close_kinds == DEFAULT_KINDS


@pytest.mark.parametrize("value", ["[enabled]", "enabled", "1", "null", ""])
def test_a_block_that_is_not_a_mapping_is_refused(tmp_path: Any, value: str) -> None:
    with pytest.raises(ValueError, match="system_alert_self_close must be a mapping"):
        _load(tmp_path, f"system_alert_self_close: {value}\n")


@pytest.mark.parametrize(
    "value",
    [
        "orchestrator",
        "[orchestrator, 1]",
        "[orchestrator, null]",
        "['']",
        "[' orchestrator']",
        "['release bot']",
        "['release\tbot']",
        "{orchestrator: x}",
        "null",
    ],
)
def test_a_malformed_closers_list_is_refused(tmp_path: Any, value: str) -> None:
    with pytest.raises(ValueError, match="system_alert_self_close[._]closers"):
        _load(tmp_path, f"system_alert_self_close:\n  closers: {value}\n")


_GOOD_SPEC = "{verdicts: [declared], refs: [worktree]}"


@pytest.mark.parametrize(
    "kinds",
    [
        "null",
        "gate-bootstrap",
        "[gate-bootstrap]",
        "{gate-bootstrap: null}",
        "{gate-bootstrap: [declared]}",
        "{system-alert: " + _GOOD_SPEC + "}",
        "{'': " + _GOOD_SPEC + "}",
        "{'gate bootstrap': " + _GOOD_SPEC + "}",
        "{1: " + _GOOD_SPEC + "}",
        # missing / extra keys
        "{gate-bootstrap: {verdicts: [declared]}}",
        "{gate-bootstrap: {refs: [worktree]}}",
        "{gate-bootstrap: {verdicts: [declared], refs: [worktree], shas: [x]}}",
        # the scalar trap (Einstein msg-2899 Obj-1-2)
        "{gate-bootstrap: {verdicts: [declared], refs: origin/main}}",
        "{gate-bootstrap: {verdicts: declared, refs: [worktree]}}",
        # mapping, non-str, empty, blank or spaced elements, empty list
        "{gate-bootstrap: {verdicts: {declared: 1}, refs: [worktree]}}",
        "{gate-bootstrap: {verdicts: [declared, 1], refs: [worktree]}}",
        "{gate-bootstrap: {verdicts: [declared], refs: ['']}}",
        "{gate-bootstrap: {verdicts: [declared], refs: ['origin main']}}",
        "{gate-bootstrap: {verdicts: [], refs: [worktree]}}",
        "{gate-bootstrap: {verdicts: [declared], refs: []}}",
        "{gate-bootstrap: {verdicts: [declared], refs: null}}",
    ],
)
def test_a_malformed_kinds_block_is_refused(tmp_path: Any, kinds: str) -> None:
    with pytest.raises(ValueError, match="system_alert_self_close[._]kinds"):
        _load(tmp_path, f"system_alert_self_close:\n  kinds: {kinds}\n")


def test_a_well_formed_kinds_block_is_loaded(tmp_path: Any) -> None:
    settings = _load(
        tmp_path, f"system_alert_self_close:\n  kinds: {{gate-bootstrap: {_GOOD_SPEC}}}\n"
    )
    assert settings.system_alert_self_close_kinds == {
        "gate-bootstrap": {"verdicts": ["declared"], "refs": ["worktree"]}
    }


# --------------------------------------------------------------------------- #
# wrapper: what chatroom_close_thread does with it
# --------------------------------------------------------------------------- #


def _settings(
    *,
    enabled: Any = True,
    gate_enabled: bool = True,
    principals: dict[str, str] | None = None,
    confined: list[str] | None = None,
) -> Settings:
    settings = Settings(
        conclair_url="http://localhost:8115",
        conclair_timeout=5.0,
        naysayer_gate_enabled=gate_enabled,
        naysayer_gate_tag=GATE_TAG,
        naysayer_identities=["Einstein"],
        system_alert_self_close_principals=(
            {AUTHOR: PRINCIPAL} if principals is None else principals
        ),
        # A bound principal must be confined (design v0.4 Obj-2-1).
        system_alert_self_close_confined_principals=(
            [PRINCIPAL] if confined is None else confined
        ),
    )
    # Set after construction so a non-bool value reaches the wrapper as is,
    # exactly as the "is not True" check in the hook has to treat it.
    object.__setattr__(settings, "system_alert_self_close_enabled", enabled)
    return settings


def _capture_tools(settings: Settings) -> dict[str, Any]:
    registered: dict[str, Any] = {}

    def fake_tool(*_args: Any, **_kwargs: Any):
        def decorator(fn):
            registered[fn.__name__] = fn
            return fn

        return decorator

    mock_mcp = MagicMock()
    mock_mcp.tool = fake_tool
    chatroom_tools.register_tools(mock_mcp, settings)
    return registered


class FakeConclair:
    """An isolated thread store with Conclair's owner check, and nothing more.

    It holds one thread, addressed by ``project`` and the thread's own
    ``thread_id``; a read or close sent anywhere else is a not-found, so a
    wrapper that forwards the wrong destination cannot pass the contract test.
    """

    def __init__(
        self,
        thread: dict[str, Any],
        messages: list[dict[str, Any]] | None = None,
        *,
        project: str = PROJECT,
    ):
        self.project = project
        self.thread = thread
        self.messages = messages or []
        self.get_thread = AsyncMock(side_effect=self._get_thread)
        self.close_thread = AsyncMock(side_effect=self._close_thread)
        self.post_message = AsyncMock(return_value={"msg_id": "msg-9"})
        self.close = AsyncMock()

    def _misrouted(self, project: str, thread_id: str) -> dict[str, Any] | None:
        if (project, thread_id) != (self.project, self.thread.get("thread_id")):
            return {"error_type": "ChatroomNotFoundError", "error": "no such thread"}
        return None

    async def _get_thread(self, *, project: str, thread_id: str, mode: str = "full") -> Any:
        if (missing := self._misrouted(project, thread_id)) is not None:
            return missing
        return {"thread": dict(self.thread), "messages": list(self.messages), "mode": mode}

    async def _close_thread(self, **kwargs: Any) -> dict[str, Any]:
        if (missing := self._misrouted(kwargs["project"], kwargs["thread_id"])) is not None:
            return missing
        if kwargs["author"] != self.thread["owner"] and not kwargs["owner_override"]:
            return {"error_type": "ChatroomPermissionError", "error": "not the owner"}
        if self.thread["status"] not in ("active", "awaiting_reply"):
            return {"error_type": "ChatroomConflictError", "error": "already resolved"}
        self.thread["status"] = "resolved"
        return {
            "thread": dict(self.thread),
            "decide_msg": {"author": kwargs["author"], "role": kwargs["role"]},
        }


def _prismind(registry: dict[str, Any] | None = None, *, outage: bool = False) -> MagicMock:
    table: dict[str, Any] = {
        AUTHOR: {
            "success": True,
            "found": True,
            "message": "ok",
            "identity": {"allowed_roles": []},
        },
    }
    if registry:
        table.update(registry)

    async def get_identity(*, identity_name: str) -> Any:
        if outage:
            raise RuntimeError("prismind down")
        answer = table.get(identity_name)
        if answer is None:
            return {"success": True, "found": False, "identity": None, "message": "none"}
        return answer

    prismind = MagicMock()
    prismind.get_identity = AsyncMock(side_effect=get_identity)
    return prismind


async def _close(
    *,
    settings: Settings | None = None,
    store: Any = None,
    prismind: MagicMock | None = None,
    principal: str | None = PRINCIPAL,
    **payload: Any,
) -> tuple[dict[str, Any], Any]:
    tools = _capture_tools(settings or _settings())
    store = store if store is not None else FakeConclair(_thread())
    kwargs: dict[str, Any] = {
        "project": PROJECT,
        "thread_id": THREAD,
        "summary_content": _summary(),
        "author": AUTHOR,
        "embodiment": "unknown",
    }
    kwargs.update(payload)
    with (
        patch.object(chatroom_tools, "_adapter", return_value=store),
        patch.object(chatroom_tools, "_prismind_adapter", return_value=prismind or _prismind()),
        patch.object(chatroom_tools, "current_principal", return_value=principal),
    ):
        result = await tools["chatroom_close_thread"](**kwargs)
    return result, store


async def _original_refusal(**payload: Any) -> dict[str, Any]:
    """What closeable_roles answers with the carve-out disabled."""
    result, _ = await _close(settings=_settings(enabled=False), **payload)
    assert result["error_type"] == "RoleNotAllowedToClose", result
    return result


# --- E. the contract test: mindwire's golden payloads ---------------------- #


def _lf_text_sha256(path: Path) -> str:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _golden_cases() -> list[dict[str, Any]]:
    provenance = json.loads(PAYLOAD_PROVENANCE.read_text(encoding="utf-8"))
    assert _lf_text_sha256(PAYLOAD_FIXTURE) == provenance["sha256_lf_text"], (
        "system_alert_self_close_payload.json was edited after it was copied. Re-copy it "
        "with `git show <source_commit>:<source_path>` in spirrow-mindwire and update "
        "the provenance."
    )
    return json.loads(PAYLOAD_FIXTURE.read_text(encoding="utf-8"))["cases"]


def test_the_fixture_provenance_names_a_full_commit() -> None:
    provenance = json.loads(PAYLOAD_PROVENANCE.read_text(encoding="utf-8"))
    assert provenance["source_repo"] == "spirrow-mindwire"
    assert provenance["source_path"] == "tests/fixtures/system_alert_self_close_payload.json"
    assert len(provenance["source_commit"]) == 40
    assert provenance["source_commit"].startswith("587950f8")
    assert provenance["source_pr"] == 690
    assert len(_golden_cases()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _golden_cases(), ids=lambda c: c["name"])
async def test_mindwires_golden_payload_closes_its_own_alert(case: dict[str, Any]) -> None:
    payload = case["payload"]
    store = FakeConclair(
        _thread(thread_id=payload["thread_id"], owner=payload["author"], tags=list(TAGS)),
        project=payload["project"],
    )
    result, store = await _close(store=store, **payload)

    assert "error_type" not in result, result
    for call in (*store.get_thread.await_args_list, store.close_thread.await_args):
        assert call.kwargs["project"] == payload["project"]
        assert call.kwargs["thread_id"] == payload["thread_id"]
    assert result["thread"]["status"] == "resolved"
    kwargs = store.close_thread.await_args.kwargs
    assert kwargs["role"] is None
    assert kwargs["owner_override"] is False
    assert kwargs["close_sanction"] is None
    assert kwargs["summary_content"] == payload["summary_content"]
    # The close carries the verified principal to Conclair, so the resolution
    # is attributed to the authenticated sweeper, not to the claimed name only.
    assert kwargs["authenticated_principal"] == PRINCIPAL


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _golden_cases(), ids=lambda c: c["name"])
async def test_the_golden_payload_is_refused_with_the_carve_out_disabled(
    case: dict[str, Any],
) -> None:
    payload = case["payload"]
    store = FakeConclair(_thread(owner=payload["author"], tags=list(TAGS)))
    result, store = await _close(settings=_settings(enabled=False), store=store, **payload)

    assert result["error_type"] == "RoleNotAllowedToClose"
    store.get_thread.assert_not_awaited()
    store.close_thread.assert_not_awaited()


# --- A. not evaluated ------------------------------------------------------ #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings_kw", "payload"),
    [
        ({"enabled": False}, {}),
        ({"enabled": "true"}, {}),
        ({"enabled": 1}, {}),
        ({"enabled": None}, {}),
        ({}, {"role": "implementer"}),
        ({}, {"settled_head_msg_id": "msg-1"}),
        ({}, {"owner_override_reason": "because"}),
        ({}, {"naysayer_override_reason": "because"}),
    ],
)
async def test_outside_its_preconditions_the_original_refusal_is_returned_unread(
    settings_kw: dict[str, Any], payload: dict[str, Any]
) -> None:
    expected = await _original_refusal()
    spy = MagicMock(wraps=assess_system_alert_self_close)
    with patch.object(chatroom_tools, "assess_system_alert_self_close", spy):
        result, store = await _close(settings=_settings(**settings_kw), **payload)

    if "role" in payload:
        # A named role the record denies is RoleNotAllowed (stage 1), which is
        # not the refusal the carve-out may override.
        assert result["error_type"] == "RoleNotAllowed"
    else:
        assert result == expected
    store.get_thread.assert_not_awaited()
    store.close_thread.assert_not_awaited()
    spy.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_outage_and_role_claim_refusals_are_not_evaluated() -> None:
    result, store = await _close(prismind=_prismind(outage=True))
    assert result["error_type"] == "CloseRoleValidationUnavailableError"
    store.get_thread.assert_not_awaited()
    store.close_thread.assert_not_awaited()

    result, store = await _close(role="proposer")
    assert result["error_type"] == "RoleNotAllowed"
    store.get_thread.assert_not_awaited()
    store.close_thread.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_author_with_a_closing_role_is_untouched() -> None:
    """No refusal, nothing to override: the carve-out never reads the thread."""
    prismind = _prismind(
        {
            AUTHOR: {
                "success": True,
                "found": True,
                "message": "ok",
                "identity": {"allowed_roles": ["integrator"]},
            }
        }
    )
    spy = MagicMock(wraps=assess_system_alert_self_close)
    with patch.object(chatroom_tools, "assess_system_alert_self_close", spy):
        # An ordinary (unconfined) caller: a confined one could not take an
        # ordinary close at all (tests/unit/test_confined_principal.py).
        result, _ = await _close(prismind=prismind, principal="google:integrator@example.com")
    assert result["thread"]["status"] == "resolved"
    spy.assert_not_called()


# --- B. evaluated, not closable -------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_kw", "summary", "reason"),
    [
        ({"owner": "Fermi"}, None, sasc.REASON_OWNER_MISMATCH),
        ({"owner": None}, None, sasc.REASON_OWNER_MALFORMED),
        ({"tags": "not-system-alert gate-bootstrap-extra"}, None, sasc.REASON_TAGS_MALFORMED),
        ({"tags": {"system-alert": 1, "gate-bootstrap": 1}}, None, sasc.REASON_TAGS_MALFORMED),
        ({"tags": None}, None, sasc.REASON_TAGS_MALFORMED),
        ({"tags": ["system-alert", 1]}, None, sasc.REASON_TAGS_MALFORMED),
        ({"tags": ["gate-bootstrap"]}, None, sasc.REASON_NOT_SYSTEM_ALERT),
        ({"tags": ["system-alert"]}, None, sasc.REASON_KIND_TAG_COUNT),
        ({}, _trailer() + "\nmore", sasc.REASON_TRAILER_MISSING),
        ({}, _trailer() + "\n" + _trailer(), sasc.REASON_TRAILER_DUPLICATED),
        ({}, _summary(_trailer(author="Fermi")), sasc.REASON_TRAILER_AUTHOR_MISMATCH),
        ({}, _summary(_trailer(verdict="missing")), sasc.REASON_VERDICT_NOT_ALLOWED),
        ({}, _summary(_trailer(ref="main")), sasc.REASON_REF_NOT_ALLOWED),
        ({}, _summary(_trailer(sha="none")), sasc.REASON_TRAILER_MISSING),
    ],
)
async def test_a_failed_condition_returns_the_original_refusal(
    thread_kw: dict[str, Any], summary: str | None, reason: str
) -> None:
    payload = {} if summary is None else {"summary_content": summary}
    expected = await _original_refusal(**payload)
    store = FakeConclair(_thread(**thread_kw))
    spy = MagicMock(wraps=assess_system_alert_self_close)
    with (
        patch.object(chatroom_tools, "assess_system_alert_self_close", spy),
        patch.object(chatroom_tools, "logger") as log,
    ):
        result, store = await _close(store=store, **payload)

    assert result == expected
    assert "system_alert_self_close" not in result.get("details", {})
    store.close_thread.assert_not_awaited()
    assert spy.call_count == 1
    assert any(c.kwargs.get("reason") == reason for c in log.info.call_args_list)


# --- C. unreadable or malformed read --------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "view",
    [
        {"error_type": "ChatroomNotFoundError", "error": "no such thread"},
        {"thread": None, "messages": []},
        {"thread": ["not", "a", "dict"], "messages": []},
        {"thread": "a thread", "messages": []},
        {"messages": []},
    ],
    ids=["error", "thread-none", "thread-list", "thread-str", "thread-key-missing"],
)
async def test_an_unreadable_thread_keeps_the_original_refusal(view: dict[str, Any]) -> None:
    expected = await _original_refusal()
    store = FakeConclair(_thread())
    store.get_thread = AsyncMock(return_value=view)
    spy = MagicMock(wraps=assess_system_alert_self_close)
    with (
        patch.object(chatroom_tools, "assess_system_alert_self_close", spy),
        patch.object(chatroom_tools, "logger") as log,
    ):
        result, store = await _close(store=store)

    assert result == expected
    spy.assert_not_called()
    store.close_thread.assert_not_awaited()
    assert any(
        c.kwargs.get("reason") == sasc.REASON_THREAD_UNREADABLE for c in log.info.call_args_list
    )


# --- D. admitted past stage 2, refused later -------------------------------- #


@pytest.mark.asyncio
async def test_the_naysayer_gate_still_runs_after_the_carve_out() -> None:
    """The carve-out removes stage 2 only. A gated thread without a fresh
    APPROVE is refused by ``_enforce_close_policies`` and never closed."""
    store = FakeConclair(_thread(tags=[*TAGS, GATE_TAG]))
    result, store = await _close(store=store)

    assert result["error_type"] == "NaysayerReviewRequiredError", result
    store.close_thread.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_owner_check_is_not_bypassed() -> None:
    """Even if the store's owner changed after the read, the close is sent
    without owner_override, so Conclair's owner check answers it."""
    store = FakeConclair(_thread())
    reads = AsyncMock(return_value={"thread": _thread(), "messages": [], "mode": "full"})
    store.get_thread = reads
    store.thread["owner"] = "Fermi"  # what the close sees
    result, store = await _close(store=store)

    assert result["error_type"] == "ChatroomPermissionError"
    assert store.close_thread.await_args.kwargs["owner_override"] is False


# --- scope: closes_thread on post_message is not covered ------------------- #


@pytest.mark.asyncio
async def test_closes_thread_on_post_message_is_not_covered() -> None:
    tools = _capture_tools(_settings())
    store = FakeConclair(_thread())
    with (
        patch.object(chatroom_tools, "_adapter", return_value=store),
        patch.object(chatroom_tools, "_prismind_adapter", return_value=_prismind()),
    ):
        result = await tools["chatroom_post_message"](
            project=PROJECT,
            thread_id=THREAD,
            msg_type="decide",
            author=AUTHOR,
            content=_summary(),
            closes_thread=THREAD,
            embodiment="unknown",
        )

    assert result["error_type"] == "RoleNotAllowedToClose"
    store.post_message.assert_not_awaited()
    store.get_thread.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["get_thread", "close"])
@pytest.mark.parametrize("exc", [TimeoutError("read timed out"), RuntimeError("boom")])
async def test_a_raising_read_or_close_keeps_the_original_refusal(
    where: str, exc: Exception
) -> None:
    """PR-gate #188 round 1 objection 1: an exception from the read (or from
    releasing the adapter after a failed read) must not escape; the caller
    gets the original refusal."""
    expected = await _original_refusal()
    store = FakeConclair(_thread())
    store.get_thread = AsyncMock(side_effect=exc)
    if where == "close":
        store.close = AsyncMock(side_effect=exc)
    spy = MagicMock(wraps=assess_system_alert_self_close)
    with (
        patch.object(chatroom_tools, "assess_system_alert_self_close", spy),
        patch.object(chatroom_tools, "logger") as log,
    ):
        result, store = await _close(store=store)

    assert result == expected
    spy.assert_not_called()
    store.close_thread.assert_not_awaited()
    assert any(
        c.kwargs.get("reason") == sasc.REASON_THREAD_UNREADABLE for c in log.info.call_args_list
    )


@pytest.mark.asyncio
async def test_a_raising_adapter_release_after_a_good_read_is_cleanup_only() -> None:
    """The carve-out's own adapter release failing (first ``close`` call)
    does not change a verdict reached on a good read."""
    store = FakeConclair(_thread())
    store.close = AsyncMock(side_effect=[RuntimeError("release failed"), None])
    result, store = await _close(store=store)

    assert "error_type" not in result, result
    assert result["thread"]["status"] == "resolved"
    store.close_thread.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "principals"),
    [
        (None, None),  # no verified principal (e.g. the instance without auth)
        ("google:someone-else@example.com", None),  # a different principal
        (PRINCIPAL, {}),  # nothing configured: the default
        (PRINCIPAL, {"Fermi": PRINCIPAL}),  # bound, but to another closer
    ],
)
async def test_an_impersonated_sweeper_with_a_valid_trailer_is_refused_unread(
    principal: str | None, principals: dict[str, str] | None
) -> None:
    """PR-gate #188 round 2: a claimed ``author=orchestrator`` is not enough.

    The trailer, owner and tags all satisfy the carve-out; only the caller's
    verified principal is wrong or unbound. The original refusal comes back
    unchanged, the thread is not read, nothing is closed, and the reason is
    ``caller_unverified``.
    """
    original = await _original_refusal()
    store = FakeConclair(_thread())
    with patch.object(chatroom_tools, "logger") as log:
        result, store = await _close(
            settings=_settings(principals=principals), store=store, principal=principal
        )

    assert result == original
    store.get_thread.assert_not_awaited()
    store.close_thread.assert_not_awaited()
    assert store.thread["status"] == "active"
    assert any(
        c.kwargs.get("reason") == sasc.REASON_CALLER_UNVERIFIED for c in log.info.call_args_list
    )
