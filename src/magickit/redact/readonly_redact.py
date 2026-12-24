# Copied verbatim from spirrow-mindwire (T-duet-secretary-decision-api, Bohr v6 DECIDED-6a,
# msg-3081): src/spirrow_mindwire/magickit/readonly_redact.py at spirrow-mindwire main
# daed1cd4af56a36c0948d5b96cdd30fb51efb106 (blob 5c4d93dfe5731530d5ead40edbbd94f86f96c0cc),
# with data/tlds.txt (blob b37458f831b3f4bedd1c1c7347dfe1cb78018c27). Copied rather than
# imported: mindwire is a different repository and service (same as hosts/secretscan.py and
# Lexora). LOCAL CHANGES against that blob (PR #197 gate round 1; the same defects are in the
# upstream copy and must be carried back to spirrow-mindwire):
#   - every pattern with ``\w`` / ``\b`` is compiled with ``re.ASCII``, so Japanese text
#     written right against a host / address / URL / e-mail / path / secret no longer hides it
#     (Obj-1-7; tests/unit/test_readonly_redact.py::test_japanese_adjacent_values_are_redacted);
#   - the ``name.ext`` file exemption applies to a match carrying a port (``x.py:12``) only when
#     it is the last segment of a path (``src/x.py:12``); a bare ``service.zip:8443`` is a host
#     (Obj-1-8);
#   - dict keys go through ``Redactor.string`` (embedded-JSON inspection), not ``text`` (Obj-1-9).
# LOCAL CHANGES from the PR #201 gate round 1 (same carry-back duty):
#   - ``Basic`` / ``Bearer`` credentials of any length, and the whole ``Authorization:`` value
#     (Obj-1-1); a sensitive key's category is inherited by every container under it (Obj-1-2);
#   - bracketed IPv6 URL authorities and bracketed query parts stay inside the URL (Obj-1-3),
#     and embedded JSON is never split out of a URL (Obj-1-8);
#   - IPv6 candidates take eight colons (Obj-1-4) and a dotted IPv4 tail (Obj-1-5);
#   - one-digit ports, and ``//host.ext:port`` network paths, are hosts (Obj-1-6);
#   - a quoted absolute host path is replaced through its closing quote (Obj-1-7);
#   - only ``JSONDecodeError`` means "not JSON"; any other decoder failure, and a number that
#     does not survive the round trip (``1e400``, ``NaN``), fails closed (Obj-1-9, Obj-1-10);
#   - ``RedactionError`` is raised ``from None`` so a traceback carries no raw value (Obj-1-11).
# LOCAL CHANGES from the PR #201 gate round 2 (same carry-back duty):
#   - the ``Authorization:`` value is replaced through the end of the line, keeping only a
#     registered scheme name (Obj-2-1);
#   - a credential candidate never stops in front of ``://`` (``Basic https://...``) (Obj-2-2);
#   - embedded JSON is never split out of a quoted host path either (Obj-2-3);
#   - the URL end tracks balanced ``()`` / ``[]`` / ``{}`` at any depth (Obj-2-4);
#   - a float literal whose value changes on the round trip (``1e-400``, ``2**53 + 1``) fails
#     closed (Obj-2-5).
# LOCAL CHANGES from the PR #201 gate round 3 (same carry-back duty):
#   - embedded JSON is never split out of an ``Authorization:`` value (Obj-3-1);
#   - an unmatched closer followed by more URL characters stays in the URL (Obj-3-2);
#   - whole URLs are replaced before any rule that inserts ``<REDACTED>`` (Obj-3-3);
#   - the kept auth scheme names are a short list (Obj-3-4).
# LOCAL CHANGES from the PR #201 gate round 4 (same carry-back duty):
#   - protected spans are re-measured on the not-yet-consumed text after each embedded JSON
#     value, so a span from a walked object cannot shield a later one (Obj-4-1);
#   - the Authorization rule runs before URLs, so a URL cannot swallow the header name (Obj-4-2);
#   - a run of unmatched URL closers is scanned once, not once per closer (Obj-4-3).
# When a redaction rule is fixed, check that the fix was applied in BOTH spirrow-mindwire and
# magickit (msg-3082 Obj-6-3).
"""Read-time redaction for the role read-only Magickit tools (ADR-2026-12-06-26).

Every result the ``mindwire-readonly`` server returns to a role session passes through
:func:`redact_result` first. The point is that a real infrastructure value — a hostname, an
address, an endpoint, a host-identifying filesystem path, a token — never enters the role's
context through these tools, so it cannot be quoted back into the chatroom (which is replicated
off the host and read by an external model). It is applied at READ time; the post-time chokepoint
of ``T-agent-context-redaction-and-post-chokepoint`` (E1/E2/E3) is a separate, still-open piece.

The result is walked as parsed JSON. Every string leaf (and every dict key) is rewritten by the
pattern rules below; numbers, booleans and ``null`` are left as they are. A string leaf under a
key that names a host / address / path / secret (:func:`_key_category`) is replaced whole,
whatever it looks like — that is what catches a single-label hostname in a structured field, which
no text pattern can tell from an ordinary word.

Placeholders are ``<HOST_n>`` / ``<IP_n>`` / ``<ENDPOINT_n>`` / ``<PATH_n>`` / ``<EMAIL_n>`` /
``<REDACTED>``. Within one call the same raw value always gets the same placeholder, so a reader
can still see that two fields name the same host; across calls the numbering restarts, so nothing
is learnt by comparing calls.

JSON inside a string (an MCP ``text`` envelope, a message body quoting a config) is parsed and
walked with the same key rules, recursively, within :data:`MAX_DEPTH` / :data:`MAX_EMBED_LEVELS` /
:data:`MAX_JSON_CANDIDATES`; past any bound the call fails closed. Hostnames in free text are
dotted names whose last label is in the bundled TLD snapshot (``data/tlds.txt``), except a plain
``name.ext`` whose extension is in :data:`FILE_EXTENSIONS`. A dotless single-label hostname in free
text is NOT detectable and remains a residual risk (only the key rules catch it).

Chatroom message bodies, tags, ids, authors and timestamps stay readable — reading specs is what
these tools are for — but the same patterns are applied to them.

**Fail closed.** A value that is not a JSON tree (``dict`` / ``list`` / ``str`` / ``int`` /
``float`` / ``bool`` / ``None``), or anything raising inside the walk, makes :func:`redact_result`
raise :class:`RedactionError`; the caller then returns a fixed error string, never the payload.

**Output discipline (C-42 / C-8').** Nothing in this module logs or raises with a raw value; the
error says which category of fault occurred and nothing else.
"""

from __future__ import annotations

import decimal
import ipaddress
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

__all__ = [
    "FILE_EXTENSIONS",
    "MAX_DEPTH",
    "MAX_EMBED_LEVELS",
    "MAX_JSON_CANDIDATES",
    "REDACTED",
    "TLDS",
    "RedactionError",
    "Redactor",
    "redact_result",
]

REDACTED = "<REDACTED>"
"""A secret is replaced by this fixed string: unlike a host, there is nothing to correlate."""


class RedactionError(Exception):
    """The result could not be redacted, so it must not be returned (fail closed)."""


# --- secrets ------------------------------------------------------------------------------------

# Whole PEM blocks, including an unterminated one (cut at the end of the string).
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE|PGP PRIVATE KEY BLOCK)-----"
    r"(?:.*?-----END [A-Z0-9 ]*-----|.*\Z)",
    re.DOTALL,
)

# Well-known token shapes. Deliberately NOT a generic entropy rule: commit SHAs and ULIDs are what
# the chatroom is full of, and they must stay readable.
_TOKEN_SHAPES = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"gh[pousr]_[A-Za-z0-9]{20,}"  # GitHub classic tokens
    r"|github_pat_[A-Za-z0-9_]{20,}"  # GitHub fine-grained tokens
    r"|sk-[A-Za-z0-9_-]{20,}"  # Anthropic / OpenAI style API keys
    r"|AKIA[0-9A-Z]{16}"  # AWS access key id
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack tokens
    r"|AIza[0-9A-Za-z_-]{30,}"  # Google API keys
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"  # JWT
    r")"
)

# ``Authorization: [scheme] <credentials>``: everything after the header name goes, through the
# end of the line, quoted and comma-separated parameters included (``Digest username="a",
# nonce="b"``), however short (PR #201 gate round 1, Obj-1-1; round 2, Obj-2-1;
# tests/unit/test_readonly_redact.py::test_short_authorization_credentials_are_redacted,
# tests/unit/test_readonly_redact.py::test_whole_authorization_value_is_redacted).
# Only a common HTTP auth scheme name is kept in front of the placeholder; any other first word
# (a less common scheme included) could be the credential itself, so it goes too. The list is
# kept short on purpose: a missing scheme costs only its name, never a credential (PR #201 gate
# round 3, Obj-3-4).
_AUTH_SCHEMES = r"Basic|Bearer|Digest|Negotiate|NTLM|token"
_AUTH_HEADER = re.compile(
    r"(?i)\b(Authorization\s*[:=]\s*(?:(?:" + _AUTH_SCHEMES + r")[ \t]+)?)([^\r\n]+)",
    re.ASCII,
)
# A credential candidate is taken whole and never stops in front of ``://``: ``Basic https://...``
# is prose about a URL, and eating ``https`` would hide the URL from the URL rule (PR #201 gate
# round 2, Obj-2-2;
# tests/unit/test_readonly_redact.py::test_scheme_word_before_a_url_keeps_the_url).
_CREDENTIAL_END = r"(?![A-Za-z0-9._~+/=-]|://)"
# ``Basic x`` / ``Bearer x`` written as the HTTP scheme (capitalised): any non-empty credential.
# Lower-case ``basic`` / ``bearer`` / ``token`` are ordinary words too, so they keep the 12-char
# threshold.
_BEARER = re.compile(r"\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]+)" + _CREDENTIAL_END, re.ASCII)
_TOKEN_WORD = re.compile(
    r"(?i)\b(Bearer|Basic|token)\s+([A-Za-z0-9._~+/=-]{12,})" + _CREDENTIAL_END, re.ASCII
)

# ``password=x`` / ``api_key: x`` / ``"secret": "x"`` in free text: keep the name, drop the value.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([A-Za-z0-9_-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credential)s?)"
    r"(\s*[\"']?\s*[:=]\s*[\"']?)"
    r"([^\s\"'<>,;]{4,})",
    re.ASCII,
)

# --- endpoints, addresses, paths, hosts ---------------------------------------------------------

# Any ``scheme://...`` — the whole thing, so a host cannot survive inside a path or query.
# ``chatroom://<project>/<thread>`` is mindwire's own thread locator (no host in it) and is kept.
# The end is found by :func:`_url_spans`, which tracks ``()`` / ``[]`` / ``{}`` as balanced pairs
# at any depth, so a bracketed IPv6 authority, ``?ids=[1,2]`` or ``/a(b(c)d)/x`` stays inside the
# URL. An unmatched closing bracket ends the URL only when nothing but closers and sentence
# punctuation follows it before the end of the candidate (markdown ``(url)``, ``(url).``); an
# internal one (``/a)b/x``) is a URI character and the URL goes on (PR #201 gate round 1,
# Obj-1-3; round 2, Obj-2-4; round 3, Obj-3-2;
# tests/unit/test_readonly_redact.py::test_bracketed_parts_stay_inside_the_url,
# tests/unit/test_readonly_redact.py::test_url_in_markdown_brackets_keeps_the_closing_bracket,
# tests/unit/test_readonly_redact.py::test_internal_unmatched_closer_stays_inside_the_url).
_URL_START = re.compile(r"(?i)\b(?!chatroom://)[a-z][a-z0-9+.-]{1,15}://", re.ASCII)
_URL_STOP = frozenset(" \t\r\n\f\v\"'<>`")
_URL_PAIRS = {")": "(", "]": "[", "}": "{"}
_URL_TRAIL = frozenset(")]}.,;:!?")


def _url_trail_end(text: str, i: int) -> tuple[int, bool]:
    """Skip the closers / sentence punctuation from ``i``: ``(index after them, trails off)``.

    It trails off when the candidate ends right after the run.
    """
    while i < len(text) and text[i] in _URL_TRAIL:
        i += 1
    return i, (i == len(text) or text[i] in _URL_STOP or text[i].isspace())


def _url_spans(text: str) -> list[tuple[int, int]]:
    """``(start, end)`` of every URL in ``text``, left to right, non-overlapping."""
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        match = _URL_START.search(text, pos)
        if match is None:
            return spans
        i = match.end()
        stack: list[str] = []
        # End of a punctuation run already found to continue into more URL: an unmatched closer
        # before it continues too, so the run is scanned once, not once per closer (PR #201 gate
        # round 4, Obj-4-3;
        # tests/unit/test_readonly_redact.py::test_long_closer_run_inside_a_url_scans_linearly).
        continues_until = -1
        while i < len(text):
            c = text[i]
            if c in _URL_STOP or c.isspace():
                break
            if c in "([{":
                stack.append(c)
            elif c in _URL_PAIRS:
                if stack and stack[-1] == _URL_PAIRS[c]:
                    stack.pop()
                elif i >= continues_until:
                    run_end, trails_off = _url_trail_end(text, i)
                    if trails_off:
                        break  # a trailing unmatched closer belongs to the text around the URL
                    continues_until = run_end
            i += 1
        if i > match.end():
            spans.append((match.start(), i))
        pos = max(i, match.end())


_EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+\b", re.ASCII)

# Absolute filesystem paths that identify a host or a user: Windows drive paths, UNC paths, and
# POSIX paths under the usual host roots. Repo-relative paths (``src/x.py``) and API routes
# (``/v1/projects/...``) are not touched.
_WINDOWS_PATH = re.compile(r"(?i)(?<![\w/\\])[a-z]:[\\/][^\s\"'<>|*?`]*", re.ASCII)
_UNC_PATH = re.compile(r"(?<![\w\\])\\\\[^\s\\\"'<>|]+\\[^\s\"'<>|`]*", re.ASCII)
_POSIX_HOST_PATH = re.compile(
    r"(?<![\w./~-])(?:~/[^\s\"'<>|`]*|/(?:home|Users|root|srv|opt|var|etc|mnt|media|data|tmp|"
    r"private|usr/local)(?:/[^\s\"'<>|`]*)?(?=$|[\s\"'<>|`,;)\]}]))",
    re.ASCII,
)

# A quoted absolute host path may hold spaces: everything up to the matching quote is the path
# (PR #201 gate round 1, Obj-1-7;
# tests/unit/test_readonly_redact.py::test_quoted_paths_with_spaces_are_replaced_whole).
_QUOTED_HOST_PATH = re.compile(
    r"([\"'])((?:[A-Za-z]:[\\/]|\\\\|~/|/(?:home|Users|root|srv|opt|var|etc|mnt|media|data|tmp|"
    r"private|usr/local)(?=[/\"'\s]))[^\r\n]*?)\1",
    re.ASCII,
)

_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?!\w|\.\d)", re.ASCII)
# Candidates only; each is confirmed with :mod:`ipaddress`, so ``12:34:56`` or ``std::x`` stay.
# Up to eight colons (``2001:db8:1:2:3:4:5::``, Obj-1-4) and an optional dotted IPv4 tail
# (``::ffff:192.0.2.10``, Obj-1-5), so a valid address is never cut short (PR #201 gate round 1;
# tests/unit/test_readonly_redact.py::test_long_and_mapped_ipv6_are_replaced_whole).
_IPV6 = re.compile(
    r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,8}(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9A-Fa-f]{0,4})"
    r"(?:%[\w.]+)?(?:/\d{1,3})?(?![\w:]|\.\d)",
    re.ASCII,
)


# Hostnames: any dotted name whose last label is a top-level domain from the bundled snapshot
# (``data/tlds.txt``; source and date in its header and in ADR-2026-12-06-26 §D-4), plus bare
# ``localhost``. Read from the installed package at import; never fetched at runtime.
def _load_tlds() -> frozenset[str]:
    text = (resources.files(__package__) / "data" / "tlds.txt").read_text(encoding="utf-8")
    tlds = frozenset(
        line.strip().lower() for line in text.splitlines() if line.strip() and line[0] != "#"
    )
    if not tlds:
        raise RuntimeError("readonly_redact: the bundled TLD snapshot is empty")
    return tlds


# Names that are not delegated in the root zone, so no TLD list carries them, but that name real
# hosts on private networks: special-use names (RFC 2606 / RFC 6761 / RFC 6762 / RFC 9476), ICANN's
# private-use ``.internal``, and suffixes in common private use. Added, never subtracted: toward
# hiding.
SPECIAL_USE_TLDS: frozenset[str] = frozenset(
    {
        "example", "invalid", "test", "localhost", "local", "onion", "alt", "internal",
        "localdomain", "lan", "home", "corp", "intranet", "private",
    }
)  # fmt: skip

TLDS: frozenset[str] = _load_tlds() | SPECIAL_USE_TLDS

# File-name carve-out (ADR-2026-12-06-26 §D-4). Many file extensions are also TLDs (``.py``,
# ``.md``, ``.sh``, ``.rs``, ``.zip``, ``.mov``, ``.pl``, ``.so``, ...). A name is kept as a FILE
# only when it is exactly ``name.ext`` — ONE dot — and ``ext`` is in this set. More dotted
# structure (``host.example.py``) is treated as a hostname: when it is ambiguous, hide it.
# Extensions that are not TLDs never match the hostname rule at all and need no entry; they are
# listed anyway so the set reads as "file extensions", not as a TLD subset that can silently drift.
FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "py", "pyi", "md", "rst", "txt", "sh", "bash", "ps1", "psm1", "bat", "cmd", "rs", "go",
        "ts", "tsx", "js", "jsx", "mjs", "json", "yaml", "yml", "toml", "ini", "cfg", "conf",
        "lock", "log", "csv", "xml", "html", "css", "sql", "c", "h", "cc", "cpp", "hpp", "cs",
        "java", "kt", "rb", "php", "pl", "pm", "lua", "swift", "zip", "gz", "tar", "mov", "mp4",
        "png", "jpg", "svg", "pdf", "so", "dll", "exe", "bin", "dat", "uasset", "umap", "ipynb",
    }
)  # fmt: skip

_DOTTED_NAME = re.compile(
    r"(?i)(?<![\w.@-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z][a-z0-9-]{0,62})"
    r"(?::\d{1,5})?(?![\w-])(?!\.\w)",
    re.ASCII,
)
_LOCALHOST = re.compile(r"(?i)(?<![\w.-])localhost(?::\d{1,5})?\b", re.ASCII)

# Bounds on JSON found inside strings (an MCP text envelope, a message body holding a config).
# Exceeding any of them FAILS CLOSED with RedactionError — never a raw pass-through.
MAX_DEPTH = 64
"""Nesting depth of one walk, counting containers inside embedded JSON too."""
MAX_EMBED_LEVELS = 8
"""JSON inside a string inside JSON inside a string ... at most this many times."""
MAX_JSON_CANDIDATES = 10_000
"""``{`` / ``[`` positions tried as JSON starts in one string."""


def _refuse_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook``: a duplicate key fails closed (PR #661 gate, round 2).

    Python's decoder keeps only the LAST value of a repeated key, so an earlier value would never
    be inspected. Embedded JSON is always re-serialised from what was inspected (see
    :meth:`Redactor.string`), so a dropped value could not reach the session anyway; refusing the
    duplicate makes the loss loud instead of silent, at every depth, keys included.
    """
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise RedactionError("embedded JSON repeats a key")
        out[key] = value
    return out


class _Unpreservable:
    """What the decoder yields for a number that a float cannot carry unchanged.

    ``1e400`` / ``NaN`` (not finite), ``1e-400`` (underflows to ``0.0``), ``9007199254740993.0``
    (rounds to ``...992.0``), a literal with more digits than a float keeps. It is not a JSON type,
    so :meth:`Redactor.walk` refuses it: re-serialising it would change the value or produce
    invalid JSON (PR #201 gate round 1, Obj-1-10; round 2, Obj-2-5;
    tests/unit/test_readonly_redact.py::test_non_finite_embedded_number_fails_closed,
    tests/unit/test_readonly_redact.py::test_value_changing_embedded_float_fails_closed).
    """


_UNPRESERVABLE = _Unpreservable()


def _parse_float(raw: str) -> float | _Unpreservable:
    number = float(raw)
    if not math.isfinite(number):
        return _UNPRESERVABLE
    # ``json.dumps`` writes ``repr(number)``: the value is kept only if that decimal equals the
    # one that was read.
    if decimal.Decimal(raw) != decimal.Decimal(repr(number)):
        return _UNPRESERVABLE
    return number


_DECODER = json.JSONDecoder(
    object_pairs_hook=_refuse_duplicate_keys,
    parse_float=_parse_float,
    parse_constant=lambda _raw: _UNPRESERVABLE,
)

# --- keys -----------------------------------------------------------------------------------------

_SECRET_KEY = re.compile(
    r"(?i)^(?:.*[_-])?(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credentials?|authorization|cookie)s?$"
)
_ENDPOINT_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:url|uri|endpoint|webhook)s?$")
_HOST_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:host|hostname|fqdn|server)s?$")
_IP_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:ip|ips|ip_address|address|addr)$")
_PATH_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:path|paths|dir|directory|cwd|root|file|filename)$")

# Keys whose value is a chatroom locator, never an endpoint (``chatroom_uri`` on a thread).
_LOCATOR_KEYS = frozenset({"chatroom_uri"})


def _key_category(key: str) -> str | None:
    """The placeholder category for every string under ``key``, or ``None`` for pattern rules."""
    if key in _LOCATOR_KEYS:
        return None
    if _SECRET_KEY.match(key):
        return "SECRET"
    if _ENDPOINT_KEY.match(key):
        return "ENDPOINT"
    if _HOST_KEY.match(key):
        return "HOST"
    if _IP_KEY.match(key):
        return "IP"
    if _PATH_KEY.match(key):
        return "PATH"
    return None


def _inherit(parent: str | None, key: str) -> str | None:
    """The category for a value under ``key`` inside a container whose category is ``parent``."""
    own = _key_category(key)
    if parent == "SECRET" or own == "SECRET":
        return "SECRET"
    return own if own is not None else parent


@dataclass
class Redactor:
    """One call's redaction state: raw value → placeholder, numbered per category."""

    _seen: dict[tuple[str, str], str] = field(default_factory=dict)
    _counts: dict[str, int] = field(default_factory=dict)

    def placeholder(self, category: str, raw: str) -> str:
        if category == "SECRET":
            return REDACTED
        key = (category, raw)
        found = self._seen.get(key)
        if found is not None:
            return found
        n = self._counts.get(category, 0) + 1
        self._counts[category] = n
        value = f"<{category}_{n}>"
        self._seen[key] = value
        return value

    def _sub(self, pattern: re.Pattern[str], category: str, text: str) -> str:
        return pattern.sub(lambda m: self.placeholder(category, m.group(0)), text)

    def text(self, value: str) -> str:
        """Apply every pattern rule to one string."""
        out = _PEM.sub(REDACTED, value)
        # The Authorization rule goes before URLs: a URL can swallow the header name
        # (``https://svc/Authorization: Digest nonce="..."``), and the value after it would then
        # have no trigger left. Run first, it takes the header through the line end; a URL in
        # front of the header is cut at the inserted ``<``, and its part before that still goes to
        # the URL rule, so the two are redacted as their union. A URL cannot cross a line, so no
        # URL tail survives past the header's replacement (PR #201 gate round 4, Obj-4-2;
        # tests/unit/test_readonly_redact.py::test_url_swallowing_the_authorization_name_is_redacted).
        # A header whose name sits inside a quoted host path would take the path's closing quote
        # with it, and the quoted-path rule would then miss the path; so the path and the header
        # are measured together on this same text and replaced as their union (PR #201 gate
        # round 5, Obj-5-1;
        # tests/unit/test_readonly_redact.py::test_authorization_inside_a_quoted_path_takes_the_whole_path).
        out = self._auth_headers(out)
        # Whole URLs go before every later rule that inserts ``<REDACTED>`` (token shapes and the
        # credential words): the inserted ``<`` is a URL terminator, so a token shape inside a URL
        # would otherwise cut it and leave its tail out of the URL rule (PR #201 gate round 3,
        # Obj-3-3; tests/unit/test_readonly_redact.py::test_token_inside_a_url_does_not_cut_it).
        # The Authorization rule above is the one exception, so where a header overlaps a URL the
        # URL spans seen here differ from the ones the embedded-JSON scanner measured; the header
        # replacement then covers the union of the two (round 4, Obj-4-2, and round 5, Obj-5-3).
        out = self._urls(out)
        out = _TOKEN_SHAPES.sub(REDACTED, out)
        out = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
        out = _TOKEN_WORD.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
        out = _SECRET_ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
        out = _QUOTED_HOST_PATH.sub(
            lambda m: f"{m.group(1)}{self.placeholder('PATH', m.group(2))}{m.group(1)}", out
        )
        out = self._sub(_EMAIL, "EMAIL", out)
        out = self._sub(_WINDOWS_PATH, "PATH", out)
        out = self._sub(_UNC_PATH, "PATH", out)
        out = self._sub(_POSIX_HOST_PATH, "PATH", out)
        out = _IPV6.sub(self._ipv6, out)
        out = _IPV4.sub(self._ipv4, out)
        out = _DOTTED_NAME.sub(self._dotted, out)
        return self._sub(_LOCALHOST, "HOST", out)

    def _auth_headers(self, text: str) -> str:
        """Replace each Authorization value through its line end, unioned with a quoted path.

        If the header name starts inside a quoted host path, the path from its first character
        through the header's line end is replaced (``"<REDACTED>``): the header's replacement
        would otherwise consume the path's closing quote and leave the path to the unquoted
        fallback, which stops at the first space. Both spans are measured on ``text``.

        That union gets the fixed marker, never a numbered ``PATH`` placeholder: any part of the
        path can hold a credential (the one after ``Authorization`` or, before it, a ``Bearer x``
        the later rules have not yet seen), and a number keyed on it would let a role test a
        guessed credential by comparing numbers. Path correlation is given up for this case
        (PR #201 gate round 6, Obj-6-1; round 7, Obj-7-1, fix_cut;
        tests/unit/test_readonly_redact.py::test_path_number_does_not_depend_on_the_credential,
        tests/unit/test_readonly_redact.py::test_credential_before_the_header_does_not_number_the_path).
        Paths and headers are both in position order, so one advancing index finds the covering
        path (round 6, Obj-6-2;
        tests/unit/test_readonly_redact.py::test_many_paths_and_headers_scan_linearly).
        """
        paths = [(m.start(2), m.end()) for m in _QUOTED_HOST_PATH.finditer(text)]
        pieces: list[str] = []
        last = 0
        k = 0
        for m in _AUTH_HEADER.finditer(text):
            while k < len(paths) and paths[k][1] <= m.start():
                k += 1  # quoted paths do not overlap one another: an ended one never covers again
            cover = paths[k] if k < len(paths) and paths[k][0] <= m.start() else None
            if cover is not None and cover[0] >= last:
                pieces.append(text[last : cover[0]])
                pieces.append(REDACTED)
            else:
                pieces.append(text[last : m.start(2)])
                pieces.append(REDACTED)
            last = m.end()
        pieces.append(text[last:])
        return "".join(pieces)

    def _dotted(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        last = match.group(1).lower()
        if last not in TLDS:
            return raw  # ``conductor.handoff``, ``settings.local.json``: not a TLD at the end
        if last in FILE_EXTENSIONS and raw.split(":", 1)[0].count(".") == 1:
            # A plain ``name.ext`` is a file. With a ``:NNN`` suffix it is a file only as the
            # last segment of a path (``src/x.py:12``, a line reference); a bare
            # ``service.zip:8443`` is a host and port (PR #197 gate round 1, Obj-1-8;
            # tests/unit/test_readonly_redact.py::test_filename_exemption_refused_with_port).
            # ``//name.ext:port`` is a network-path authority, not a repository file
            # (PR #201 gate round 1, Obj-1-6;
            # tests/unit/test_readonly_redact.py::test_filename_exemption_refused_with_port).
            if ":" not in raw:
                return raw
            start = match.start()
            before = match.string[max(0, start - 2) : start]
            if before.endswith("/") and before != "//":
                return raw
        return self.placeholder("HOST", raw)

    def _urls(self, text: str) -> str:
        pieces: list[str] = []
        last = 0
        for start, end in _url_spans(text):
            pieces.append(text[last:start])
            pieces.append(self._url(text[start:end]))
            last = end
        pieces.append(text[last:])
        return "".join(pieces)

    def _url(self, raw: str) -> str:
        # Trailing sentence punctuation is not part of the URL.
        stripped = raw.rstrip(".,;:!?")
        return self.placeholder("ENDPOINT", stripped) + raw[len(stripped) :]

    def _ipv4(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            ipaddress.ip_network(raw, strict=False)
        except ValueError:
            return raw  # e.g. a four-part version number with an octet over 255
        return self.placeholder("IP", raw)

    def _ipv6(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        if not any(c in "0123456789abcdefABCDEF" for c in raw):
            return raw  # a bare ``::`` (C++ / Rust scope operator), not an address
        address = raw.split("%", 1)[0].split("/", 1)[0]
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            return raw
        return self.placeholder("IP", raw)

    def walk(
        self, value: Any, *, category: str | None = None, depth: int = 0, embed: int = 0
    ) -> Any:
        """Return a redacted copy of a JSON tree; raise :class:`RedactionError` on anything else.

        ``category`` is the one the nearest sensitive key above ``value`` named. It is inherited
        through nested lists AND dicts, so ``{"host": {"primary": "x"}}`` loses ``x``; a secret
        category wins over any other (PR #201 gate round 1, Obj-1-2;
        tests/unit/test_readonly_redact.py::test_sensitive_category_is_inherited_by_nested_dicts).
        """
        if depth > MAX_DEPTH:
            raise RedactionError("result nests deeper than the redaction bound")
        if isinstance(value, str):
            if category is not None and value:
                return self.placeholder(category, value)
            return self.string(value, embed=embed, depth=depth)
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, list):
            return [
                self.walk(item, category=category, depth=depth + 1, embed=embed) for item in value
            ]
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise RedactionError("result has a non-string key")
                # A key gets the same structural inspection as a value, so JSON embedded in a
                # key is walked with the key rules too (PR #197 gate round 1, Obj-1-9;
                # tests/unit/test_readonly_redact.py::test_embedded_json_in_dict_key_is_walked).
                new_key = self.string(key, embed=embed, depth=depth)
                if new_key in out:
                    raise RedactionError("two keys collapsed to one placeholder")
                out[new_key] = self.walk(
                    item, category=_inherit(category, key), depth=depth + 1, embed=embed
                )
            return out
        raise RedactionError(f"result holds a {type(value).__name__}, not JSON")

    def string(self, value: str, *, embed: int = 0, depth: int = 0) -> str:
        """Redact one free-text string, checking any JSON object / array inside it structurally.

        A JSON value inside text (an MCP ``text`` envelope, a message body that quotes a config)
        is parsed and walked with the same key rules as the outer result, so ``{"host": "x"}``
        loses ``x`` even though the enclosing key is ``text`` or ``body``. The text around it gets
        the plain-text rules. The JSON is always re-serialised from the inspected value.
        """
        if "{" not in value and "[" not in value:
            return self.text(value)
        if embed >= MAX_EMBED_LEVELS:
            raise RedactionError("JSON is embedded in strings deeper than the redaction bound")
        # JSON found inside a URL or a quoted host path is part of it: splitting it out would
        # leave the rest (``&ticket=...``, ``/private repo``) outside the rule that replaces the
        # whole span (PR #201 gate round 1, Obj-1-8; round 2, Obj-2-3;
        # tests/unit/test_readonly_redact.py::test_json_inside_a_url_does_not_split_it,
        # tests/unit/test_readonly_redact.py::test_json_inside_a_quoted_path_does_not_split_it).
        #
        # Every protected span is measured on the text not yet consumed (``value[plain_from:]``),
        # the same text the plain-text rules will see. A span measured on the whole string can
        # start inside a JSON object already walked and stretch over a later one, which would
        # then be skipped as "inside the span" with no trigger left in the plain text to remove
        # it (PR #201 gate round 4, Obj-4-1;
        # tests/unit/test_readonly_redact.py::test_authorization_in_one_object_does_not_hide_the_next).
        spans = _protected_spans(value, 0)
        lo = 0  # spans[:lo] start before ``plain_from`` and are spent
        # An Authorization value runs to the end of its line. JSON that starts inside it is part
        # of it (``username="a[1]"``): wholly inside, the header rule replaces it with the rest
        # of the line; running past the line end, it fails closed. JSON that starts before the
        # header holds the header inside one of its strings, where the walk's text rules apply
        # (PR #201 gate round 3, Obj-3-1;
        # tests/unit/test_readonly_redact.py::test_json_inside_an_authorization_value_does_not_split_it).
        pieces: list[str] = []
        plain_from = 0
        pos = 0
        tried = 0
        while True:
            starts = [i for i in (value.find("{", pos), value.find("[", pos)) if i >= 0]
            if not starts:
                break
            start = min(starts)
            tried += 1
            if tried > MAX_JSON_CANDIDATES:
                raise RedactionError("too many JSON candidates in one string")
            try:
                parsed, end = _DECODER.raw_decode(value, start)
            except json.JSONDecodeError:
                pos = start + 1
                continue
            except RecursionError:
                raise RedactionError("embedded JSON nests deeper than the parser allows") from None
            except ValueError:
                # Valid syntax the decoder still could not convert (an integer past the int
                # string-conversion limit): it is JSON we cannot inspect, not prose (PR #201 gate
                # round 1, Obj-1-9;
                # tests/unit/test_readonly_redact.py::test_decoder_limit_failure_fails_closed).
                raise RedactionError("embedded JSON could not be decoded") from None
            if not isinstance(parsed, dict | list):
                pos = start + 1
                continue
            # Only spans starting before ``end`` can contain or overlap ``[start, end)``; they are
            # a run from ``lo`` in the start-ordered list (PR #201 gate round 6, Obj-6-3;
            # tests/unit/test_readonly_redact.py::test_many_small_json_values_scan_linearly).
            # Candidate starts only increase, so a span ending at or before ``start`` can never
            # matter again: the leading run of those is dropped, which keeps successive
            # skipped candidates from re-walking ended spans (round 7, Obj-7-2;
            # tests/unit/test_readonly_redact.py::test_json_inside_many_urls_scans_linearly).
            while lo < len(spans) and spans[lo][1] <= start:
                lo += 1
            near = lo
            while near < len(spans) and spans[near][0] < end:
                near += 1
            protected = [(a, b) for a, b, auth in spans[lo:near] if not auth]
            auth_values = [(a, b) for a, b, auth in spans[lo:near] if auth]
            if any(a <= start and end <= b for a, b in protected):
                pos = start + 1
                continue  # wholly inside the span: its own rule replaces it with the span
            if any(start < b and a < end and not (start <= a and b <= end) for a, b in protected):
                raise RedactionError("embedded JSON overlaps a URL or a quoted path")
            if any(a <= start < b for a, b in auth_values):
                if any(a <= start and end <= b for a, b in auth_values):
                    pos = start + 1
                    continue
                raise RedactionError("embedded JSON overlaps an Authorization value")
            redacted = self.walk(parsed, depth=depth + 1, embed=embed + 1)
            pieces.append(self.text(value[plain_from:start]))
            # ALWAYS the re-serialised inspected value, never ``value[start:end]`` (PR #661 gate,
            # round 2). Keeping the original substring is safe only if the decoder loses nothing it
            # read, and it does lose things: an earlier duplicate key's value, number spellings,
            # escape sequences, whitespace. Serialising what was walked makes the output a
            # function of inspected values only. Cost: embedded JSON loses its original layout.
            pieces.append(json.dumps(redacted, ensure_ascii=False, allow_nan=False))
            plain_from = pos = end
            # Re-measure only when a span crosses ``end``: a span from the inspected JSON reaching
            # past it (an Authorization value runs to its line end) is stale for the text after.
            # Otherwise the spans at or after ``end`` are the ones the suffix would give, since
            # the decoded value ends in ``}`` or ``]`` and no rule's match starts in it, so the
            # remaining spans are just filtered (PR #201 gate round 4, Obj-4-1, and round 5,
            # Obj-5-2; tests/unit/test_readonly_redact.py::test_authorization_in_one_object_does_not_hide_the_next,
            # tests/unit/test_readonly_redact.py::test_many_small_json_values_scan_linearly).
            if any(b > end for _, b, _ in spans[lo:near]):
                spans = _protected_spans(value, plain_from)
                lo = 0
            else:
                lo = near
        pieces.append(self.text(value[plain_from:]))
        return "".join(pieces)


def _protected_spans(value: str, offset: int) -> list[tuple[int, int, bool]]:
    """URL / quoted-path / Authorization value spans of ``value[offset:]``, in ``value``.

    Measured on the slice, as the plain-text rules see it after ``offset``. Each entry is
    ``(start, end, is_authorization)``, the list ordered by start.
    """
    rest = value[offset:]
    spans = [(a + offset, b + offset, False) for a, b in _url_spans(rest)]
    for m in _QUOTED_HOST_PATH.finditer(rest):
        spans.append((m.start() + offset, m.end() + offset, False))
    for m in _AUTH_HEADER.finditer(rest):
        spans.append((m.start(2) + offset, m.end(2) + offset, True))
    spans.sort()
    return spans


def redact_result(value: Any, *, redactor_factory: Callable[[], Redactor] = Redactor) -> Any:
    """Redact one tool result. Raises :class:`RedactionError` (only) if it cannot be done safely."""
    try:
        return redactor_factory().walk(value)
    except RedactionError:
        raise
    except Exception as exc:  # anything else in the walk is still a refusal, never a pass-through
        # ``from None``: a chained cause would carry the raw value into any logged traceback
        # (PR #201 gate round 1, Obj-1-11;
        # tests/unit/test_readonly_redact.py::test_formatted_traceback_carries_no_raw_value).
        raise RedactionError(f"redaction failed: {type(exc).__name__}") from None
