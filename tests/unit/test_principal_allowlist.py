"""T-oauth-principal-allowlist (design v6 msg-3064): the allowlist file, the
refusal decision and the ``--check`` CLI, without a server.

The HTTP path through the production provider is in
test_principal_allowlist_integration.py.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import McpError

from magickit.config import Settings
from magickit.mcp import principal_allowlist as pa

ALICE = "google:alice@example.com"
CAROL = "google:carol@example.com"  # same length as ALICE
BOB = "google:bob@example.org"


def _write(tmp_path: Path, text: str, name: str = "principals") -> str:
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    return str(p)


# --- the line syntax (Obj-1-7) ------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [ALICE, "  " + ALICE, ALICE + "  ", ALICE + "\r", "\t" + ALICE + "\t", "google:a.b+c@x.y.z"],
)
def test_valid_line(line: str) -> None:
    assert pa.parse_principal_line(line) == line.strip()


@pytest.mark.parametrize("line", ["", "   ", "\r", "# comment", "  # indented comment"])
def test_skipped_line(line: str) -> None:
    assert pa.parse_principal_line(line) is None


@pytest.mark.parametrize(
    "line",
    [
        "google:",
        "google: ",
        "google:abc",
        "alice@example.com",
        "Google:alice@example.com",
        "google:alice@@example.com",
        "google:a@b@example.com",
        "google:@example.com",
        "google:alice@",
        "google:alice@example",
        "google:alice@.example.com",
        "google:alice@example.com.",
        "google:al ice@example.com",
        "google: alice@example.com",
    ],
)
def test_invalid_line(line: str) -> None:
    with pytest.raises(ValueError):
        pa.parse_principal_line(line)


def test_one_invalid_line_invalidates_the_file(tmp_path: Path) -> None:
    path = _write(tmp_path, f"{ALICE}\ngoogle:\n{BOB}\n")
    with pytest.raises(pa.AllowlistError, match="line 2") as e:
        pa.load_allowlist(path)
    assert "google" not in str(e.value)  # the line's content is never echoed


def test_load_strips_and_skips(tmp_path: Path) -> None:
    path = _write(tmp_path, f"# header\n\n  {ALICE}  \r\n{BOB}\r\n{ALICE}\n")
    assert pa.load_allowlist(path) == frozenset({ALICE, BOB})


def test_comment_only_file_is_valid_and_empty(tmp_path: Path) -> None:
    assert pa.load_allowlist(_write(tmp_path, "# nobody\n")) == frozenset()


# --- the refusal decision ------------------------------------------------------


def test_refusal_fail_closed(tmp_path: Path) -> None:
    good = _write(tmp_path, ALICE + "\n")
    # Allowed: exact match.
    assert pa.allowlist_refusal(ALICE, good) is None
    # No principal on the request.
    assert pa.allowlist_refusal(None, good) is not None
    # Not configured.
    assert pa.allowlist_refusal(ALICE, "") is not None
    # Missing file.
    assert pa.allowlist_refusal(ALICE, str(tmp_path / "absent")) is not None
    # A broken line.
    assert pa.allowlist_refusal(ALICE, _write(tmp_path, f"{ALICE}\ngoogle:abc\n", "b")) is not None
    # Zero principals.
    assert pa.allowlist_refusal(ALICE, _write(tmp_path, "# none\n", "z")) is not None
    # Not listed.
    assert pa.allowlist_refusal(BOB, good) is not None
    # Case is not folded.
    assert pa.allowlist_refusal("google:Alice@example.com", good) is not None
    # Undecodable file.
    bad = tmp_path / "binary"
    bad.write_bytes(b"\xff\xfe\x00")
    assert pa.allowlist_refusal(ALICE, str(bad)) is not None


def test_removed_line_is_refused_on_the_next_call(tmp_path: Path) -> None:
    path = _write(tmp_path, f"{ALICE}\n{BOB}\n")
    assert pa.allowlist_refusal(ALICE, path) is None
    _write(tmp_path, f"{BOB}\n")
    assert pa.allowlist_refusal(ALICE, path) is not None
    assert pa.allowlist_refusal(BOB, path) is None


def test_same_size_same_mtime_replacement_is_seen(tmp_path: Path) -> None:
    """Obj-1-1: no cache keyed on size/mtime can hide a replacement."""
    assert len(ALICE) == len(CAROL)
    path = _write(tmp_path, ALICE + "\n")
    assert pa.allowlist_refusal(ALICE, path) is None
    before = os.stat(path)
    _write(tmp_path, CAROL + "\n")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert pa.allowlist_refusal(ALICE, path) is not None
    assert pa.allowlist_refusal(CAROL, path) is None


def test_unreadable_after_success_is_refused(tmp_path: Path) -> None:
    """A read failure never falls back to an earlier, successful read."""
    path = _write(tmp_path, ALICE + "\n")
    assert pa.allowlist_refusal(ALICE, path) is None
    os.remove(path)
    assert pa.allowlist_refusal(ALICE, path) is not None


async def test_middleware_refuses_before_call_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path, ALICE + "\n")
    mw = pa.PrincipalAllowlistMiddleware(Settings(oauth_principals_file=path))
    calls: list[object] = []

    async def call_next(ctx: object) -> str:
        calls.append(ctx)
        return "ran"

    ctx = SimpleNamespace(method="tools/call")
    monkeypatch.setattr(pa, "current_principal", lambda: BOB)
    with pytest.raises(McpError, match=pa.REFUSAL_MESSAGE):
        await mw.on_request(ctx, call_next)  # type: ignore[arg-type]
    assert calls == []
    monkeypatch.setattr(pa, "current_principal", lambda: ALICE)
    assert await mw.on_request(ctx, call_next) == "ran"  # type: ignore[arg-type]
    assert calls == [ctx]


def test_relay_unlisted_warning(tmp_path: Path) -> None:
    relay = "google:relay@example.com"
    listed = _write(tmp_path, f"{ALICE}\n{relay}\n", "l")
    unlisted = _write(tmp_path, f"{ALICE}\n", "u")
    assert (
        pa.relay_unlisted_warning(
            Settings(oauth_principals_file=listed, chatroom_relay_principal=relay)
        )
        is None
    )
    assert (
        pa.relay_unlisted_warning(
            Settings(oauth_principals_file=unlisted, chatroom_relay_principal=relay)
        )
        is not None
    )
    assert (
        pa.relay_unlisted_warning(
            Settings(oauth_principals_file=unlisted, chatroom_relay_principal="")
        )
        is None
    )
    assert pa.relay_unlisted_warning(Settings(oauth_principals_file="")) is not None


# --- the --check CLI (Obj-2-4, Obj-3-1, Obj-3-2, Obj-4-1, Obj-5-2) ------------------


def _run(argv: list[str], stdin: str = "") -> tuple[int, str]:
    out = io.StringIO()
    code = pa.main(argv, stdin=io.StringIO(stdin), stdout=out)
    return code, out.getvalue()


def test_check_reports_count_only(tmp_path: Path) -> None:
    path = _write(tmp_path, f"{ALICE}\n{BOB}\n{ALICE}\n")
    code, out = _run(["--check", path])
    assert (code, out) == (0, "ok: 2 principals\n")


def test_check_zero_is_ok(tmp_path: Path) -> None:
    code, out = _run(["--check", _write(tmp_path, "# emergency stop\n")])
    assert (code, out) == (0, "ok: 0 principals\n")


def test_check_invalid_file(tmp_path: Path) -> None:
    code, out = _run(["--check", _write(tmp_path, f"{ALICE}\ngoogle:abc\n")])
    assert code == 2
    assert "line 2" in out
    assert "alice" not in out and "abc" not in out


def test_check_missing_file(tmp_path: Path) -> None:
    code, out = _run(["--check", str(tmp_path / "absent")])
    assert code == 2
    assert out.startswith("error:")


@pytest.mark.parametrize(
    "line",
    ["  " + ALICE, ALICE + "   ", ALICE + "\r", "\t" + ALICE],
    ids=["lead", "trail", "crlf", "tab"],
)
def test_assert_absent_sees_padded_lines_as_present(tmp_path: Path, line: str) -> None:
    """Obj-3-1: a padded or CRLF line is a listed principal to the server, so
    the check must report it present too."""
    path = tmp_path / "principals"
    path.write_bytes(f"{BOB}\n{line}\n{CAROL}\n".encode())
    code, out = _run(["--check", str(path), "--assert-absent"], stdin=ALICE + "\n")
    assert code == 1
    assert out == "ok: 3 principals\npresent: 1 of 1\n"


def test_assert_absent_ok_when_removed(tmp_path: Path) -> None:
    path = _write(tmp_path, f"{BOB}\n")
    code, out = _run(["--check", path, "--assert-absent"], stdin=f"  {ALICE}\r\n")
    assert code == 0
    assert out == "ok: 1 principals\npresent: 0 of 1\n"
    assert "alice" not in out


@pytest.mark.parametrize(
    "stdin",
    [
        "",
        "\n",
        "   \n",
        "# only a comment\n",
        "alice@example.com\n",
        f"{ALICE}\n{BOB}\n",
        f"{ALICE}\n{ALICE}\n",
        "google:\n",
    ],
    ids=["eof", "empty-line", "blank", "comment", "no-prefix", "two", "duplicate", "bare-prefix"],
)
def test_assert_absent_requires_exactly_one_valid_principal(tmp_path: Path, stdin: str) -> None:
    path = _write(tmp_path, f"{ALICE}\n")
    code, out = _run(["--check", path, "--assert-absent"], stdin=stdin)
    assert code == 2
    assert out.endswith("invalid input\n")
    assert "alice" not in out
