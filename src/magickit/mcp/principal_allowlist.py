"""OAuth principal allowlist (T-oauth-principal-allowlist, design v6 msg-3064).

The eight ``on_request`` MCP methods (listed below) on the authenticated
(OAuth) instance are checked against an explicit list of ``google:<email>`` principals kept in one host file
(``Settings.oauth_principals_file``, env ``MAGICKIT_OAUTH_PRINCIPALS_FILE``).

- The file is read on every request; nothing is cached (Obj-1-1), so a
  principal removed from it is refused from the next request on, with the
  same token. Pinned by
  tests/unit/test_principal_allowlist.py::test_same_size_same_mtime_replacement_is_seen
  and tests/unit/test_principal_allowlist_integration.py::test_removed_principal_refused_same_token.
- Fail-closed: no file configured, a missing or unreadable file, one invalid
  line, zero principals, or no verified principal on the request -- each one
  refuses the request (one of the eight methods below; nothing else). Pinned by
  tests/unit/test_principal_allowlist.py::test_refusal_fail_closed.
- Scope of the guarantee (Obj-1-2, Obj-2-3): the eight methods FastMCP 2.14.3
  routes through ``on_request`` -- ``initialize``, ``tools/list``,
  ``tools/call``, ``resources/list``, ``resources/read``,
  ``resources/templates/list``, ``prompts/list``, ``prompts/get``. ``ping``,
  notifications, ``logging/setLevel`` and ``completion/complete`` are NOT
  guaranteed to be refused by this list (``logging/setLevel`` may change the
  session's log level). The OAuth HTTP endpoints (``/authorize``, ``/token``,
  ``/auth/callback``, ``/.well-known/*``) are not MCP requests and are not
  touched.
- The M-4 relay confinement (``RelayCredentialScopeMiddleware``) stays; a
  request must pass both. The relay principal is not implicitly allowed: it
  must be listed like anyone else.

This module is also the ``--check`` CLI the runbook
(docs/runbooks/principal-offboarding.md) uses; the CLI calls the same parser
as the server, so the two cannot disagree about what the file says.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Iterable
from typing import Any

import anyio
from fastmcp.server.middleware import Middleware, MiddlewareContext
from mcp.shared.exceptions import McpError
from mcp.types import INVALID_REQUEST, ErrorData

from magickit.config import Settings
from magickit.core.chatroom_relay import PRINCIPAL_GOOGLE_PREFIX
from magickit.utils.logging import get_logger

logger = get_logger(__name__)

#: The one refusal text a caller sees, whatever the internal reason.
REFUSAL_MESSAGE = "principal is not allowed"


class AllowlistError(Exception):
    """The allowlist file (or CLI input) cannot be used.

    The message never carries a line's content, only its number.
    """


def parse_principal_line(raw: str) -> str | None:
    """One line of the allowlist: the principal, None to skip, or raise.

    Leading/trailing whitespace (including a CR) is dropped first. Empty lines
    and lines starting with ``#`` are skipped. A valid line is ``google:``
    followed by ``<local>@<domain>``: no whitespace, exactly one ``@``, both
    parts non-empty, the domain contains a ``.`` and neither starts nor ends
    with one (Obj-1-7). Anything else raises ``ValueError``.
    """
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    if not line.startswith(PRINCIPAL_GOOGLE_PREFIX):
        raise ValueError("missing google: prefix")
    email = line[len(PRINCIPAL_GOOGLE_PREFIX) :]
    if any(ch.isspace() for ch in email):
        raise ValueError("whitespace in principal")
    if email.count("@") != 1:
        raise ValueError("principal must contain exactly one @")
    local, domain = email.split("@")
    if not local or not domain:
        raise ValueError("empty local part or domain")
    if "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise ValueError("malformed domain")
    return line


def parse_lines(lines: Iterable[str]) -> list[str]:
    """Every valid principal in ``lines``, in order, duplicates kept.

    Raises ``AllowlistError`` naming the first invalid line's number.
    """
    out: list[str] = []
    for number, raw in enumerate(lines, start=1):
        try:
            principal = parse_principal_line(raw)
        except ValueError as e:
            raise AllowlistError(f"invalid line {number}: {e}") from None
        if principal is not None:
            out.append(principal)
    return out


def load_allowlist(path: str) -> frozenset[str]:
    """The set of allowed principals in ``path``, read now (no cache).

    An empty set is a valid result (the operator meant "allow nobody"); the
    caller decides what zero means. Raises ``AllowlistError`` when no path is
    configured, the file cannot be read or decoded, or any line is invalid.
    """
    if not path:
        raise AllowlistError("oauth_principals_file is not configured")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise AllowlistError(f"cannot read allowlist file ({type(e).__name__})") from None
    return frozenset(parse_lines(text.splitlines()))


def allowlist_refusal(principal: str | None, path: str) -> str | None:
    """Why ``principal`` is refused, or None to let it through.

    The reason is for the operator log only; callers see REFUSAL_MESSAGE.
    """
    if principal is None:
        return "no verified principal"
    try:
        allowed = load_allowlist(path)
    except AllowlistError as e:
        return str(e)
    if not allowed:
        return "allowlist is empty"
    if principal not in allowed:
        return "principal not listed"
    return None


def _principal_digest(principal: str | None) -> str:
    if principal is None:
        return "none"
    return hashlib.sha256(principal.encode("utf-8")).hexdigest()[:12]


def current_principal() -> str | None:
    """The verified principal of the current request (indirection for tests)."""
    from magickit.mcp.tools.chatroom_relay import current_principal as _cp

    return _cp()


class PrincipalAllowlistMiddleware(Middleware):
    """Refuses every ``on_request`` method unless the principal is listed.

    Registered by ``create_mcp_server()`` on the OAuth instance only, before
    any tool and before the M-4 middleware, so it is the outermost check.
    """

    def __init__(self, settings: Settings) -> None:
        self._path = settings.oauth_principals_file

    async def on_request(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        # The principal is read here, on the request's own context; the file
        # read and parse run on a worker thread so a slow filesystem does not
        # stall the event loop. Still read on every request (no cache).
        principal = current_principal()
        reason = await anyio.to_thread.run_sync(allowlist_refusal, principal, self._path)
        if reason is not None:
            logger.warning(
                "oauth principal refused",
                method=context.method,
                principal_sha256=_principal_digest(principal),
                reason=reason,
            )
            raise McpError(ErrorData(code=INVALID_REQUEST, message=REFUSAL_MESSAGE))
        return await call_next(context)


def relay_unlisted_warning(settings: Settings) -> str | None:
    """Startup check: a configured relay principal missing from the list.

    Returns the warning text, or None. A file that cannot be read is reported
    too, but never stops startup; the eight protected methods are refused
    instead (see the module docstring for the scope).
    """
    try:
        allowed = load_allowlist(settings.oauth_principals_file)
    except AllowlistError as e:
        return (
            "oauth principal allowlist unusable, every allowlist-protected MCP method "
            f"(the eight on_request methods) will be refused: {e}"
        )
    relay = settings.chatroom_relay_principal
    if relay and relay not in allowed:
        return "chatroom_relay_principal is configured but not in the OAuth principal allowlist"
    return None


#: Logged once by ``install()`` after the middleware is added. The runbook
#: (Procedure B step 2) looks for this event in the running process's journal
#: as evidence that the running release has the allowlist active. Pinned by
#: tests/unit/test_principal_allowlist.py::test_install_logs_activation_event.
ACTIVATION_EVENT = "oauth principal allowlist active"


def install(mcp: Any, settings: Settings) -> None:
    """Add the middleware and log the startup check. OAuth instance only."""
    mcp.add_middleware(PrincipalAllowlistMiddleware(settings))
    # Warning level so the event survives a production log level up to WARNING.
    logger.warning(ACTIVATION_EVENT, path=settings.oauth_principals_file)
    warning = relay_unlisted_warning(settings)
    if warning is not None:
        logger.warning(warning)


# --- CLI ----------------------------------------------------------------------

EXIT_OK = 0
EXIT_PRESENT = 1
EXIT_INVALID = 2


def main(argv: list[str] | None = None, *, stdin: Any = None, stdout: Any = None) -> int:
    """``--check <path> [--assert-absent]``.

    Prints only counts and errors with line numbers, never a principal.
    ``--assert-absent`` reads stdin, which must be exactly one physical line
    (an LF or CRLF terminator is allowed) holding one valid principal. Blank
    lines, comment lines and any second line make it ``invalid input``
    (exit 2), even though the allowlist file itself skips them.
    Exit 1 when that principal is still listed, 0 when it is not.
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    parser = argparse.ArgumentParser(prog="python -m magickit.mcp.principal_allowlist")
    parser.add_argument("--check", metavar="PATH", required=True)
    parser.add_argument("--assert-absent", action="store_true")
    args = parser.parse_args(argv)

    try:
        allowed = load_allowlist(args.check)
    except AllowlistError as e:
        print(f"error: {e}", file=stdout)
        return EXIT_INVALID
    print(f"ok: {len(allowed)} principals", file=stdout)
    if not args.assert_absent:
        return EXIT_OK

    lines = stdin.read().splitlines()
    target: str | None = None
    if len(lines) == 1:
        try:
            target = parse_principal_line(lines[0])
        except ValueError:
            target = None
    if target is None:
        print("invalid input", file=stdout)
        return EXIT_INVALID
    present = 1 if target in allowed else 0
    print(f"present: {present} of 1", file=stdout)
    return EXIT_PRESENT if present else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
