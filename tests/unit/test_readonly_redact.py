# Baseline copied from spirrow-mindwire tests/test_readonly_redact.py at main
# daed1cd4af56a36c0948d5b96cdd30fb51efb106 (blob 459a49f220e95397852b773d1fbf53b4b8af1524)
# (T-duet-secretary-decision-api DECIDED-6a). Differences from that blob:
#   - the import path (spirrow_mindwire.magickit -> magickit.redact);
#   - test_decoder_normalisation_cannot_hide_a_value lost its ``nan-inf`` case and its ``1e400``
#     value: non-finite embedded numbers now fail closed (PR #201 gate round 1, Obj-1-10), and
#     test_non_finite_embedded_number_fails_closed covers them instead;
#   - every test after the "local changes" markers below is local, not upstream (PR #197 gate
#     round 1 and PR #201 gate rounds 1 to 4).
"""Read-time redaction of the role read-only Magickit tools (ADR-2026-12-06-26).

Every value here is fake: documentation address ranges (192.0.2.0/24, 2001:db8::/32), the
reserved ``.invalid`` / ``.example`` names, and token-shaped strings of placeholder characters.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from magickit.redact.readonly_redact import (
    REDACTED,
    RedactionError,
    redact_result,
)


def _text(value: str) -> str:
    out = redact_result(value)
    assert isinstance(out, str)
    return out


def test_url_with_host_becomes_one_endpoint_placeholder() -> None:
    assert _text("see http://192.0.2.10:8000/v1/x for it.") == "see <ENDPOINT_1> for it."
    assert _text("https://svc.example.invalid/health") == "<ENDPOINT_1>"


def test_chatroom_locator_is_not_an_endpoint() -> None:
    assert _text("chatroom://spirrow-mindwire/T-x") == "chatroom://spirrow-mindwire/T-x"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ip 192.0.2.10 here", "ip <IP_1> here"),
        ("end of sentence 192.0.2.10.", "end of sentence <IP_1>."),
        ("net 192.0.2.0/24", "net <IP_1>"),
        ("v6 2001:db8::1 here", "v6 <IP_1> here"),
        ("loop ::1 here", "loop <IP_1> here"),
    ],
)
def test_addresses_are_replaced(raw: str, expected: str) -> None:
    assert _text(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "at 12:34:56 local",
        "2026-12-06T12:34:56Z",
        "std::string and a::b::c",
        "version 1.2.3.400",
        "commit 0123456789abcdef0123456789abcdef01234567",
        "msg-5296 / T-agent-context-redaction-and-post-chokepoint",
        "edit src/spirrow_mindwire/conductor/handoff.py:2075",
        "read .claude/settings.local.json and install.sh",
        "GET /v1/projects/p/threads",
        "TIER-C-CHECK: none\nNEXT: Heisenberg",
    ],
)
def test_ordinary_spec_text_is_untouched(raw: str) -> None:
    assert _text(raw) == raw


def test_hostnames_and_localhost() -> None:
    assert _text("on svc.example.invalid and localhost:8080") == "on <HOST_1> and <HOST_2>"
    assert _text("box.corp.internal:9000 ok") == "<HOST_1> ok"


def test_host_identifying_paths() -> None:
    out = _text(r"in C:\Users\someone\repo and /home/someone/x and ~/y and \\share\dir\f")
    # Numbered in the order the rules run (drive, UNC, POSIX), not left to right.
    assert out == "in <PATH_1> and <PATH_3> and <PATH_4> and <PATH_2>"


def test_email_is_replaced() -> None:
    assert _text("mail a.b@example.invalid now") == "mail <EMAIL_1> now"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("tok ghp_" + "A" * 36 + " end", f"tok {REDACTED} end"),
        ("tok github_pat_" + "B" * 30, f"tok {REDACTED}"),
        ("key sk-ant-" + "c" * 30, f"key {REDACTED}"),
        ("Authorization: Bearer " + "d" * 20, f"Authorization: Bearer {REDACTED}"),
        ("MINDWIRE_X_TOKEN=abcd1234efgh", f"MINDWIRE_X_TOKEN={REDACTED}"),
        ('"password": "hunter2hunter2"', f'"password": "{REDACTED}"'),
        (
            "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY----- after",
            f"{REDACTED} after",
        ),
        ("-----BEGIN RSA PRIVATE KEY-----\nAAAA unterminated", REDACTED),
    ],
)
def test_secrets_are_redacted(raw: str, expected: str) -> None:
    assert _text(raw) == expected


def test_placeholders_are_stable_within_one_call_and_restart_across_calls() -> None:
    payload = {"a": "192.0.2.1 then 192.0.2.2", "b": ["192.0.2.1"]}
    assert redact_result(payload) == {"a": "<IP_1> then <IP_2>", "b": ["<IP_1>"]}
    assert redact_result({"c": "192.0.2.2"}) == {"c": "<IP_1>"}


def test_key_rules_replace_single_label_values_whole() -> None:
    """A single-label host in a structured field is caught by its key, not by a text pattern."""
    payload = {
        "targets": [
            {
                "name": "svc",
                "repo_path": "/srv/app",
                "health_url": "http://h:1/health",
                "host": "plainhost",
                "address": "plainhost",
                "api_token": "x",
                "services": ["svc-a"],
                "has_backup": True,
            }
        ],
        "ref": "origin/main",
    }
    assert redact_result(payload) == {
        "targets": [
            {
                "name": "svc",
                "repo_path": "<PATH_1>",
                "health_url": "<ENDPOINT_1>",
                "host": "<HOST_1>",
                "address": "<IP_1>",
                "api_token": REDACTED,
                "services": ["svc-a"],
                "has_backup": True,
            }
        ],
        "ref": "origin/main",
    }


def test_chatroom_thread_stays_readable_with_infra_values_replaced() -> None:
    thread: dict[str, Any] = {
        "thread": {
            "project": "spirrow-mindwire",
            "thread_id": "T-x",
            "title": "spec",
            "owner": "Bohr",
            "status": "active",
            "tags": ["design"],
            "chatroom_uri": "chatroom://spirrow-mindwire/T-x",
            "msg_count": 2,
        },
        "messages": [
            {
                "msg_id": "msg-1",
                "author": "Bohr",
                "created_at": "2026-12-06T01:02:03Z",
                "tags": ["spec"],
                "body": "Call http://svc.example.invalid:8000/mcp from 192.0.2.7, then edit "
                "src/x.py:12.\nNEXT: Einstein",
            }
        ],
        "mode": "full",
    }
    out = redact_result(thread)
    msg = out["messages"][0]
    assert msg["body"] == "Call <ENDPOINT_1> from <IP_1>, then edit src/x.py:12.\nNEXT: Einstein"
    assert {k: v for k, v in msg.items() if k != "body"} == {
        k: v for k, v in thread["messages"][0].items() if k != "body"
    }
    assert out["thread"] == thread["thread"]


def test_dict_keys_are_redacted_too() -> None:
    assert redact_result({"192.0.2.9": 1}) == {"<IP_1>": 1}


@pytest.mark.parametrize("value", [object(), {"a": {1, 2}}, [b"bytes"], {1: "int key"}])
def test_non_json_fails_closed(value: Any) -> None:
    with pytest.raises(RedactionError):
        redact_result(value)


def test_error_messages_carry_no_raw_value() -> None:
    with pytest.raises(RedactionError) as info:
        redact_result({"a": {"192.0.2.55"}})
    assert "192.0.2.55" not in str(info.value)


def test_unexpected_failure_inside_the_walk_fails_closed() -> None:
    class _Boom:
        def walk(self, value: Any) -> Any:
            raise KeyError("192.0.2.66")

    with pytest.raises(RedactionError) as info:
        redact_result({"a": "b"}, redactor_factory=_Boom)  # type: ignore[arg-type]
    assert "192.0.2.66" not in str(info.value)


def test_result_is_json_serialisable() -> None:
    json.dumps(redact_result({"a": [1, 2.5, None, True, "192.0.2.1"]}))


# --- PR #661 gate findings ----------------------------------------------------------------------


def test_mcp_text_envelope_with_json_host_is_redacted_structurally() -> None:
    """Finding 1: the enclosing key is ``text``, but the JSON inside it names a host field."""
    envelope = {"content": [{"type": "text", "text": json.dumps({"host": "prodnode"})}]}
    out = redact_result(envelope)
    text = out["content"][0]["text"]
    assert "prodnode" not in text
    assert json.loads(text) == {"host": "<HOST_1>"}


def test_message_body_quoting_a_json_config_is_redacted() -> None:
    body = (
        "Current config:\n```json\n"
        + json.dumps({"service": {"hostname": "nodeone", "repo_path": "srvdir"}, "port": 8000})
        + "\n```\nPlease review.\nNEXT: Einstein"
    )
    out = _text(body)
    assert "nodeone" not in out and "srvdir" not in out
    assert out.startswith("Current config:\n```json\n")
    assert out.endswith("\n```\nPlease review.\nNEXT: Einstein")
    inner = out.split("```json\n", 1)[1].split("\n```", 1)[0]
    assert json.loads(inner) == {
        "service": {"hostname": "<HOST_1>", "repo_path": "<PATH_1>"},
        "port": 8000,
    }


def test_json_in_json_in_a_string_is_redacted_at_every_level() -> None:
    innermost = json.dumps({"address": "plainbox"})
    middle = json.dumps({"payload": innermost})
    out = redact_result({"text": middle})
    assert "plainbox" not in json.dumps(out)
    assert json.loads(json.loads(out["text"])["payload"]) == {"address": "<IP_1>"}


def test_embedded_json_is_always_reserialised_from_the_inspected_value() -> None:
    """Round 2: never the original substring, even when nothing needed redacting."""
    raw = 'see {"a": [1, 2],   "b": "ok"} and [1] here'
    assert _text(raw) == 'see {"a": [1, 2], "b": "ok"} and [1] here'


# --- PR #661 gate round 2: duplicate keys and other decoder round-trip losses ------------------


def test_duplicate_key_hiding_an_earlier_host_fails_closed() -> None:
    with pytest.raises(RedactionError) as info:
        redact_result({"text": '{"host":"prodnode","host":""}'})
    assert "prodnode" not in str(info.value)


def test_duplicate_key_with_a_sensitive_earlier_value_fails_closed() -> None:
    body = 'config: {"api_token": "abcd1234efgh5678", "note": "x", "api_token": "none"} ok'
    with pytest.raises(RedactionError):
        redact_result({"body": body})


def test_nested_duplicate_key_fails_closed() -> None:
    inner = '{"service": {"address": "plainbox", "address": ""}}'
    with pytest.raises(RedactionError):
        redact_result({"text": json.dumps({"payload": inner})})
    with pytest.raises(RedactionError):
        redact_result({"text": '[{"ok": 1}, {"deep": {"host": "a", "host": "b"}}]'})


def test_non_duplicate_embedded_json_still_passes() -> None:
    out = redact_result({"text": '{"host":"prodnode","port":1}'})
    assert json.loads(out["text"]) == {"host": "<HOST_1>", "port": 1}


@pytest.mark.parametrize(
    "embedded",
    [
        '{"big": 123456789012345678901234567890, "f": 1.5e300, "host": "plainbox"}',
        '{"host": "plain\\u0062ox"}',
        '{"esc": "\\ud800", "host": "plainbox"}',
        '{"host": "plainbox"} trailing 192.0.2.5 data',
        '{"plainbox.example.app": 1, "host": "plainbox"}',
    ],
    ids=["big-numbers", "unicode-escape", "lone-surrogate", "trailing", "key-name"],
)
def test_decoder_normalisation_cannot_hide_a_value(embedded: str) -> None:
    """Every value the decoder normalises is still walked, and only the walked form is emitted."""
    out = redact_result({"text": f"cfg {embedded} end"})["text"]
    assert "plainbox" not in out
    assert "192.0.2.5" not in out
    # The original spelling is never echoed: an escaped value is emitted only after decoding.
    assert chr(92) + "u0062" not in out


def test_deeply_nested_structure_fails_closed() -> None:
    value: Any = "x"
    for _ in range(200):
        value = {"k": value}
    with pytest.raises(RedactionError):
        redact_result(value)


def test_deeply_embedded_json_fails_closed() -> None:
    value = json.dumps({"host": "plainbox"})
    for _ in range(20):
        value = json.dumps({"text": value})
    with pytest.raises(RedactionError) as info:
        redact_result({"text": value})
    assert "plainbox" not in str(info.value)


def test_json_too_deep_for_the_parser_fails_closed() -> None:
    with pytest.raises(RedactionError):
        redact_result("[" * 100_000 + "]" * 100_000)


@pytest.mark.parametrize(
    "raw",
    ["worker.example.app", "a.b.example.dev", "host.example.py", "box.example.zip:9000"],
)
def test_any_iana_tld_makes_a_hostname(raw: str) -> None:
    """Finding 2: the TLD set is the bundled snapshot, not a hand-picked list."""
    assert _text(f"on {raw} now") == "on <HOST_1> now"


@pytest.mark.parametrize("raw", ["foo.py", "README.md", "run.sh", "main.rs", "src/pkg/x.py"])
def test_plain_file_names_are_kept(raw: str) -> None:
    assert _text(f"edit {raw} now") == f"edit {raw} now"


def test_tld_snapshot_is_bundled_and_complete_enough() -> None:
    from magickit.redact.readonly_redact import TLDS

    assert {"com", "app", "dev", "py", "md", "zip", "jp", "invalid", "internal"} <= TLDS
    assert len(TLDS) > 1000


# --- local changes (PR #197 gate round 1); not in the upstream copy ------------------------------


@pytest.mark.parametrize(
    ("text", "raw"),
    [
        ("接続先は192.0.2.10です", "192.0.2.10"),
        ("接続先はsvc.example.invalidです", "svc.example.invalid"),
        ("接続先はsvc.example.invalid:8443です", "svc.example.invalid:8443"),
        ("宛先はhttps://svc.example.invalid/xです", "https://svc.example.invalid/x"),
        ("連絡はuser@example.invalidまで", "user@example.invalid"),
        ("アドレスは2001:db8::1です", "2001:db8::1"),
        ("パスはC:\\Users\\taro\\x.txtです", "C:\\Users\\taro"),
        ("ホストはlocalhost:8080です", "localhost:8080"),
    ],
)
def test_japanese_adjacent_values_are_redacted(text: str, raw: str) -> None:
    """Obj-1-7: Unicode ``\\w`` made Japanese characters count as word characters."""
    out = _text(text)
    assert raw not in out
    assert "<" in out


def test_japanese_adjacent_secret_assignment_is_redacted() -> None:
    out = _text("鍵はpassword=hunter2hunter2です")
    assert "hunter2" not in out


@pytest.mark.parametrize("raw", ["service.zip:8443", "build.py:8000", "notes.md:9000"])
def test_filename_exemption_refused_with_port(raw: str) -> None:
    """Obj-1-8: a bare ``name.ext`` with a port is an endpoint, not a file."""
    assert _text(f"on {raw} now") == "on <HOST_1> now"
    assert _text("接続はservice.zip:8443") == "接続は<HOST_1>"


@pytest.mark.parametrize("raw", ["src/x.py:12", "a/b/handoff.py:2075"])
def test_line_reference_in_a_path_is_kept(raw: str) -> None:
    assert _text(f"edit {raw} now") == f"edit {raw} now"


@pytest.mark.parametrize("raw", ["service.zip", "build.py", "notes.md"])
def test_filename_exemption_kept_without_port(raw: str) -> None:
    assert _text(f"on {raw} now") == f"on {raw} now"


def test_embedded_json_in_dict_key_is_walked() -> None:
    """Obj-1-9: a key gets the same structural inspection as a value."""
    out = redact_result({'{"host":"boxname"}': 1})
    assert isinstance(out, dict)
    assert all("boxname" not in k for k in out)


def test_embedded_json_keys_that_collapse_still_fail_closed() -> None:
    with pytest.raises(RedactionError):
        redact_result({'{"host":"boxa"}': 1, '{"host":"boxa"} ': 2, '{"host": "boxa"}': 3})


# --- local changes (PR #201 gate round 1); not in the upstream copy ------------------------------


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ("Authorization: Basic dTpw", "dTpw"),
        ("authorization: basic dTpw", "dTpw"),
        ("Authorization: Bearer abc", "abc"),
        ("Authorization: dTpw", "dTpw"),
        ("hdr Basic dTpw end", "dTpw"),
        ("hdr Bearer x9 end", "x9"),
    ],
)
def test_short_authorization_credentials_are_redacted(raw: str, secret: str) -> None:
    """Obj-1-1: the scheme already says it is a credential; length is not needed."""
    out = _text(raw)
    assert secret not in out
    assert REDACTED in out


def test_lower_case_scheme_words_in_prose_are_kept() -> None:
    assert _text("a basic idea and a bearer bond") == "a basic idea and a bearer bond"


@pytest.mark.parametrize(
    "payload",
    [
        {"host": {"primary": "buildnode", "secondary": "backupnode"}},
        {"hosts": [{"primary": "buildnode"}, {"x": ["backupnode"]}]},
        {"config": {"host": {"a": {"b": "buildnode"}}, "token": {"name": "backupnode"}}},
        {"token": {"host": "buildnode", "path": "backupnode"}},
    ],
)
def test_sensitive_category_is_inherited_by_nested_dicts(payload: dict[str, Any]) -> None:
    """Obj-1-2: a nested dict does not drop the sensitive parent key's protection."""
    out = json.dumps(redact_result(payload))
    assert "buildnode" not in out
    assert "backupnode" not in out


def test_secret_category_wins_over_a_nested_key() -> None:
    assert redact_result({"token": {"host": "buildnode"}}) == {"token": {"host": REDACTED}}
    assert redact_result({"host": {"api_key": "x1"}}) == {"host": {"api_key": REDACTED}}


@pytest.mark.parametrize(
    "raw",
    [
        "https://[2001:db8::1]:8443/private/opaqueCredential",
        "https://svc.example.invalid/search?ids=[1,2]&ticket=opaqueCredential",
        "http://[::1]/x?y=(z)&ticket=opaqueCredential",
    ],
)
def test_bracketed_parts_stay_inside_the_url(raw: str) -> None:
    """Obj-1-3: the URL does not stop at a closing bracket inside it."""
    assert _text(f"see {raw} now") == "see <ENDPOINT_1> now"


def test_url_in_markdown_brackets_keeps_the_closing_bracket() -> None:
    assert _text("[link](https://svc.example.invalid/x) end") == "[link](<ENDPOINT_1>) end"


@pytest.mark.parametrize(
    "raw",
    [
        '{"u": "https://svc.example.invalid/search?ids=[1,2]&ticket=opaqueCredential"}',
        "see https://svc.example.invalid/search?ids=[1,2]&ticket=opaqueCredential now",
    ],
)
def test_json_inside_a_url_does_not_split_it(raw: str) -> None:
    """Obj-1-8: embedded-JSON scanning never cuts a URL into pieces."""
    out = redact_result({"text": raw})["text"]
    assert "opaqueCredential" not in out
    assert "svc.example.invalid" not in out


@pytest.mark.parametrize(
    "raw",
    [
        'see https://svc.example.invalid/q?a=[1, "buildnode"] end',
        'see https://svc.example.invalid/q?f={"a":1}&ticket=opaqueCredential now',
    ],
)
def test_json_overlapping_a_url_fails_closed(raw: str) -> None:
    """Obj-1-8: JSON that starts inside a URL and runs past its end is refused, not split."""
    with pytest.raises(RedactionError):
        redact_result({"text": raw})


def test_json_enclosing_a_url_is_still_walked_structurally() -> None:
    out = redact_result({"text": 'cfg {"host": "buildnode", "u": "https://svc.example.invalid/x"}'})
    assert "buildnode" not in out["text"]
    assert "svc.example.invalid" not in out["text"]


@pytest.mark.parametrize(
    ("raw", "leak"),
    [
        ("2001:db8:1:2:3:4:5::", "2001"),
        ("::1:2:3:4:5:6:7", ":7"),
        ("::ffff:192.0.2.10", ".0.2.10"),
        ("64:ff9b::192.0.2.33/120", "192.0.2.33"),
    ],
)
def test_long_and_mapped_ipv6_are_replaced_whole(raw: str, leak: str) -> None:
    """Obj-1-4 / Obj-1-5: a valid address is matched whole, never cut short."""
    out = _text(f"addr {raw} now")
    assert out == "addr <IP_1> now"
    assert leak not in out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("on service.zip:9 now", "on <HOST_1> now"),
        ("on //service.zip:8443/health now", "on //<HOST_1>/health now"),
        ("on localhost:9 now", "on <HOST_1> now"),
    ],
)
def test_one_digit_ports_and_network_paths_are_hosts(raw: str, expected: str) -> None:
    """Obj-1-6: a one-digit port and a ``//`` network-path authority are endpoints."""
    assert _text(raw) == expected


@pytest.mark.parametrize("raw", ["src/x.py:1", "a/b/notes.md:9"])
def test_one_digit_line_reference_in_a_path_is_kept(raw: str) -> None:
    assert _text(f"edit {raw} now") == f"edit {raw} now"


@pytest.mark.parametrize(
    ("raw", "leak"),
    [
        ('cfg "C:\\Users\\Alice Smith\\private" end', "Smith"),
        ('cfg "/home/Alice Smith/private" end', "Smith"),
        ("cfg '/srv/My Repo/secret plan' end", "plan"),
        ('cfg "~/Alice Smith/x" end', "Smith"),
        ('cfg "\\\\share host\\dir name" end', "name"),
    ],
)
def test_quoted_paths_with_spaces_are_replaced_whole(raw: str, leak: str) -> None:
    """Obj-1-7: a quoted absolute host path is a path up to its closing quote."""
    out = _text(raw)
    assert leak not in out
    assert out.startswith("cfg ")
    assert out.endswith(" end")
    assert "<PATH_1>" in out


def test_apostrophes_in_prose_do_not_pair_with_a_path() -> None:
    assert _text("it's fine, don't worry") == "it's fine, don't worry"


def test_decoder_limit_failure_fails_closed() -> None:
    """Obj-1-9: a ValueError that is not a syntax miss is a refusal, not prose.

    The int string-conversion limit is set here and restored, so the test does not depend on the
    runner's own setting (PR #201 gate round 2, Obj-2-6).
    """
    import sys

    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        embedded = '{"host":"buildnode","counter":' + "1" * 5000 + "}"
        with pytest.raises(RedactionError):
            redact_result({"text": f"cfg {embedded} end"})
    finally:
        sys.set_int_max_str_digits(previous)


def test_non_json_candidates_are_still_skipped_as_prose() -> None:
    assert _text("a [b] and {c} and [1, 2") == "a [b] and {c} and [1, 2"


@pytest.mark.parametrize(
    "embedded",
    [
        '{"measurement":1e400}',
        '{"n": NaN, "host": "plainbox"}',
        '{"i": -Infinity, "host": "plainbox"}',
    ],
)
def test_non_finite_embedded_number_fails_closed(embedded: str) -> None:
    """Obj-1-10: a number that would not survive re-serialisation is refused."""
    with pytest.raises(RedactionError):
        redact_result({"text": f"cfg {embedded} end"})


def test_finite_embedded_numbers_survive() -> None:
    out = redact_result({"text": 'cfg {"a": 1.5e300, "b": -2, "c": 0.25} end'})
    assert json.loads(out["text"][4:-4]) == {"a": 1.5e300, "b": -2, "c": 0.25}


def test_formatted_traceback_carries_no_raw_value() -> None:
    """Obj-1-11: the raw value of the inner failure is not chained into the traceback."""
    import traceback

    class _Boom:
        def walk(self, value: Any) -> Any:
            raise ValueError("private-host.internal")

    with pytest.raises(RedactionError) as info:
        redact_result({"a": "b"}, redactor_factory=_Boom)  # type: ignore[arg-type]
    formatted = "".join(traceback.format_exception(info.value))
    assert "private-host.internal" not in formatted
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


# --- local changes (PR #201 gate round 2); not in the upstream copy ------------------------------


@pytest.mark.parametrize(
    ("raw", "leaks"),
    [
        (
            'Authorization: Digest username="alice", realm="private", nonce="abc123", '
            'response="abcdef"\nnext line',
            ["alice", "private", "abc123", "abcdef"],
        ),
        ("Authorization: AWS4-HMAC-SHA256 Credential=AKID/x, Signature=f00d", ["AKID", "f00d"]),
        ("Authorization: X-Custom-9 opaqueCredential\nnext line", ["X-Custom-9", "opaqueCred"]),
        ("authorization=dTpw extra words\nnext line", ["dTpw", "extra"]),
    ],
)
def test_whole_authorization_value_is_redacted(raw: str, leaks: list[str]) -> None:
    """Obj-2-1: the header value goes through the end of its line, parameters and all."""
    out = _text(raw)
    for leak in leaks:
        assert leak not in out
    assert REDACTED in out
    if "\n" in raw:
        assert out.endswith("\nnext line")


def test_registered_scheme_name_is_kept_before_the_placeholder() -> None:
    assert _text('Authorization: Digest a="b"') == f"Authorization: Digest {REDACTED}"


@pytest.mark.parametrize(
    "raw",
    [
        "Basic https://svc.example.invalid/private/opaqueCredential",
        "Bearer http://svc.example.invalid/private/opaqueCredential",
        "token https://svc.example.invalid/private/opaqueCredential",
    ],
)
def test_scheme_word_before_a_url_keeps_the_url(raw: str) -> None:
    """Obj-2-2: a credential match never eats the URL scheme, so the URL rule still applies."""
    out = _text(raw)
    assert "opaqueCredential" not in out
    assert "private" not in out
    assert "<ENDPOINT_1>" in out


@pytest.mark.parametrize(
    ("raw", "leak"),
    [
        ('cfg "/home/Alice [1]/private repo" end', "private"),
        ("cfg '/srv/x {\"a\": 1}/secret plan' end", "plan"),
        ('cfg "C:\\Users\\Bob [2]\\p q" end', "Bob"),
    ],
)
def test_json_inside_a_quoted_path_does_not_split_it(raw: str, leak: str) -> None:
    """Obj-2-3: embedded-JSON scanning never cuts a quoted host path into pieces."""
    out = redact_result({"text": raw})["text"]
    assert leak not in out
    assert out.startswith("cfg ")
    assert out.endswith(" end")
    assert "<PATH_1>" in out


def test_json_overlapping_a_quoted_path_fails_closed() -> None:
    with pytest.raises(RedactionError):
        redact_result({"text": 'cfg "/home/a [1, "x"] end'})


@pytest.mark.parametrize(
    "raw",
    [
        "https://svc.example.invalid/a(b(c)d)/private/opaqueCredential",
        "https://svc.example.invalid/a[b[c]d]/private/opaqueCredential",
        "https://svc.example.invalid/q?f={a{b}c}&ticket=opaqueCredential",
    ],
)
def test_nested_url_brackets_stay_inside_the_url(raw: str) -> None:
    """Obj-2-4: balanced brackets at any depth are part of the URL."""
    assert _text(f"see {raw} now") == "see <ENDPOINT_1> now"


def test_unmatched_closer_still_ends_the_url() -> None:
    assert _text("(see https://svc.example.invalid/a(b)c) end") == "(see <ENDPOINT_1>) end"


@pytest.mark.parametrize(
    "embedded",
    [
        '{"measurement":1e-400}',
        '{"n": 9007199254740993.0, "host": "plainbox"}',
        '{"pi": 3.14159265358979323846}',
    ],
)
def test_value_changing_embedded_float_fails_closed(embedded: str) -> None:
    """Obj-2-5: a float literal the round trip would change is refused, not rewritten."""
    with pytest.raises(RedactionError):
        redact_result({"text": f"cfg {embedded} end"})


def test_exact_embedded_floats_survive() -> None:
    out = redact_result({"text": 'cfg {"a": 1e5, "b": -0.0, "c": 0.1, "d": 2.50} end'})
    assert json.loads(out["text"][4:-4]) == {"a": 1e5, "b": -0.0, "c": 0.1, "d": 2.5}


# --- PR #201 gate round 3 (local) ----------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        'Authorization: Digest username="alice[1]", nonce="abc123", response="abcdef"',
        'Authorization: Digest username="a", realm={"r":1}, nonce="abc123", response="abcdef"',
    ],
)
def test_json_inside_an_authorization_value_does_not_split_it(raw: str) -> None:
    """Obj-3-1: embedded-JSON scanning never cuts an Authorization value into pieces."""
    out = redact_result({"text": raw})["text"]
    for leak in ("alice", "abc123", "abcdef", "nonce", "response"):
        assert leak not in out
    assert out == f"Authorization: Digest {REDACTED}"


def test_json_running_past_an_authorization_line_fails_closed() -> None:
    raw = 'Authorization: Digest nonce=["abc123",\n"x"] response="abcdef"'
    with pytest.raises(RedactionError):
        redact_result({"text": raw})


def test_authorization_inside_a_json_string_is_still_redacted() -> None:
    raw = 'cfg {"headers": "Authorization: Bearer abc"} end'
    out = redact_result({"text": raw})["text"]
    assert "abc\"" not in out
    assert REDACTED in out


@pytest.mark.parametrize(
    "raw",
    [
        "see https://svc.example.invalid/a)b/tenant/opaqueCredential now",
        "see https://svc.example.invalid/a)).b/tenant/opaqueCredential now",
        "see https://svc.example.invalid/a]b/tenant/opaqueCredential now",
    ],
)
def test_internal_unmatched_closer_stays_inside_the_url(raw: str) -> None:
    """Obj-3-2: an unmatched closer followed by more URL characters is part of the URL."""
    out = _text(raw)
    assert out == "see <ENDPOINT_1> now"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("(https://svc.example.invalid/x)", "(<ENDPOINT_1>)"),
        ("(https://svc.example.invalid/x).", "(<ENDPOINT_1>)."),
        ("(see https://svc.example.invalid/x), ok", "(see <ENDPOINT_1>), ok"),
    ],
)
def test_trailing_unmatched_closer_still_ends_the_url(raw: str, expected: str) -> None:
    assert _text(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://svc.example.invalid/eyJAAAAAAAA.AAAAAAAA.AAAAAAAA/tenant/opaqueCredential",
        "https://svc.example.invalid/ghp_AAAAAAAAAAAAAAAAAAAAAAAA/tenant/opaqueCredential",
    ],
)
def test_token_inside_a_url_does_not_cut_it(raw: str) -> None:
    """Obj-3-3: URLs are replaced whole before any rule inserts a ``<`` terminator."""
    assert _text(raw) == "<ENDPOINT_1>"
    out = redact_result({"text": f"cfg {raw}?ids=[1,2]&t=x end"})["text"]
    assert out == "cfg <ENDPOINT_1> end"


# --- PR #201 gate round 4 (local) ----------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        'cfg {"headers":"Authorization: Bearer abc"} {"host":"privatebox"}',
        'cfg {"headers":"Authorization: Bearer abc"} then {"host":"privatebox"} end',
        'cfg ["Authorization: Digest nonce=1"] [{"host":"privatebox"}]',
    ],
)
def test_authorization_in_one_object_does_not_hide_the_next(raw: str) -> None:
    """Obj-4-1: an Authorization span from a walked object does not shield a later object."""
    out = redact_result({"text": raw})["text"]
    assert "privatebox" not in out
    assert "abc" not in out
    assert "nonce=1" not in out


@pytest.mark.parametrize(
    "raw",
    [
        'https://svc.example.invalid/Authorization: Digest username="alice", nonce="abc123", '
        'response="abcdef"',
        "see https://svc.example.invalid/x?Authorization=Bearer abc123 /tenant/opaqueCredential",
        'cfg {"a":1} https://svc.example.invalid/Authorization: Digest nonce="abc123"',
    ],
)
def test_url_swallowing_the_authorization_name_is_redacted(raw: str) -> None:
    """Obj-4-2: a URL that takes in the header name does not leave the header value behind."""
    out = redact_result({"text": raw})["text"]
    for leak in ("alice", "abc123", "abcdef", "svc.example", "opaqueCredential"):
        assert leak not in out
    assert REDACTED in out


def test_url_before_an_authorization_header_is_still_an_endpoint() -> None:
    out = _text("GET https://svc.example.invalid/tenant Authorization: Bearer abc")
    assert out == f"GET <ENDPOINT_1> Authorization: Bearer {REDACTED}"


def test_long_closer_run_inside_a_url_scans_linearly() -> None:
    """Obj-4-3: a long run of unmatched closers inside a URL is scanned once, not per closer."""
    import time

    from magickit.redact.readonly_redact import _url_spans

    n = 200_000
    text = "https://svc.example.invalid/a" + ")" * n + "/x end"
    started = time.perf_counter()
    spans = _url_spans(text)
    elapsed = time.perf_counter() - started
    assert spans == [(0, len(text) - len(" end"))]
    # Quadratic scanning of 200k closers takes minutes; a linear scan takes well under a second.
    assert elapsed < 5.0
    assert _text(text) == "<ENDPOINT_1> end"


# --- PR #201 gate round 5 (local) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        'open "/home/alice/private project/tenant42/https://svc.example.invalid/Authorization=abc"',
        'open "/home/alice/private project/tenant42/Authorization: Digest nonce=abc" x="secretval"',
        "open '/home/alice/private project/{\"host\":\"privatebox\"}/"
        "https://svc.example.invalid/Authorization=abc'",
    ],
)
def test_authorization_inside_a_quoted_path_takes_the_whole_path(text: str) -> None:
    """Obj-5-1: a header inside a quoted path is replaced together with the whole path."""
    out = _text(text)
    for leaked in ("alice", "private", "project", "tenant42", "abc", "secretval", "privatebox"):
        assert leaked not in out
    assert out.startswith("open ")
    assert out.split(" ", 1)[1][1:].startswith("<REDACTED>")
    assert "<PATH_" not in out


def test_authorization_after_a_quoted_path_keeps_the_path_rule() -> None:
    """Obj-5-1: a header after a closed quoted path leaves the path to its own rule."""
    out = _text('cfg "/home/alice/private project" Authorization: Digest nonce="abc"')
    assert out == 'cfg "<PATH_1>" Authorization: Digest <REDACTED>'


def test_many_small_json_values_scan_linearly() -> None:
    """Obj-5-2: spans are filtered, not re-measured, after each value that crosses none."""
    import time

    text = "{} " * 5_000 + "cfg " * 50_000
    started = time.perf_counter()
    out = _text(text)
    elapsed = time.perf_counter() - started
    assert out == text
    assert elapsed < 5.0


def test_path_number_does_not_depend_on_the_credential() -> None:
    """Obj-6-1: changing only the credential in a quoted path leaves its number unchanged."""
    out = _text(
        '"/home/alice/Authorization=abc"\n'
        '"/home/alice/Authorization=xyz"\n'
        '"/home/alice/Authorization=abc"'
    )
    assert out.split("\n") == ['"<REDACTED>'] * 3
    for leaked in ("alice", "abc", "xyz"):
        assert leaked not in out


# --- PR #201 gate round 7 (local) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "first, second",
    [
        ("Bearer abc", "Bearer xyz"),
        ("password=abcdef", "password=uvwxyz"),
        ("ghp_" + "a" * 30, "ghp_" + "b" * 30),
    ],
)
def test_credential_before_the_header_does_not_number_the_path(first: str, second: str) -> None:
    """Obj-7-1: a credential before the header inside a quoted path yields no numbered PATH."""
    lines = [
        f'"/home/alice/{first} Authorization=constant"',
        f'"/home/alice/{second} Authorization=constant"',
        f'"/home/alice/{first} Authorization=constant"',
    ]
    out = _text("\n".join(lines))
    assert out.split("\n") == ['"<REDACTED>'] * 3
    for leaked in (first, second, "alice", "constant"):
        assert leaked not in out


def test_json_inside_many_urls_scans_linearly() -> None:
    """Obj-7-2: skipped JSON inside successive URLs does not re-walk ended spans."""
    import time

    text = "https://svc.invalid/x?ids=[1] " * 10_000
    started = time.perf_counter()
    out = _text(text)
    elapsed = time.perf_counter() - started
    assert out == "<ENDPOINT_1> " * 10_000
    assert elapsed < 5.0


def test_many_paths_and_headers_scan_linearly() -> None:
    """Obj-6-2: each header finds its covering path with one advancing index."""
    import time

    text = '"/home/alice/project" Authorization: Bearer abc\n' * 10_000
    started = time.perf_counter()
    out = _text(text)
    elapsed = time.perf_counter() - started
    assert out.count("<PATH_1>") == 10_000
    assert "abc" not in out and "alice" not in out
    assert elapsed < 5.0


def test_many_json_values_before_many_urls_scan_linearly() -> None:
    """Obj-6-3: spans after the JSON values are not visited once per value."""
    import time

    text = "{} " * 5_000 + "https://svc.invalid/x " * 10_000
    started = time.perf_counter()
    out = _text(text)
    elapsed = time.perf_counter() - started
    assert "svc.invalid" not in out
    assert out.startswith("{} " * 5_000)
    assert elapsed < 5.0
