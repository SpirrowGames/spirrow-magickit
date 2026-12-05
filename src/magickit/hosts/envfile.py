"""Where the readers of a registered env file see values, line by line.

``env_keys`` returns key names and never a value -- not even part of one.
Which text is part of a value is decided by whoever reads the file, and
the two readers of a registered file do not agree (PR-gate #143,
msg-1976 / msg-1979; measured on the services host 2026-12-05):

- **systemd** ``EnvironmentFile=`` (255): a character state machine. No
  escapes inside single quotes. Inside double quotes a backslash escapes
  the next character (so ``\\\\"`` is a backslash, then the closing quote).
  Outside quotes a backslash before the newline continues the value on the
  next line. Quotes are only special where a value starts or right after a
  closing quote.
- **python-dotenv** (1.2, what pydantic-settings reads ``env_file`` with):
  regular expressions over the whole stream. A quoted value is
  ``'((?:\\\\'|[^'])*)'`` / ``"((?:\\\\"|[^"])*)"``: every backslash followed by
  the quote counts as an escaped quote whatever precedes it, so ``\\\\\\\\'``
  does not close the value. Unquoted values never continue.

Each reader is *ported* here, not described: :func:`dotenv_scan` follows
``dotenv.parser.parse_stream`` behind pydantic-settings' ``open()`` and
:func:`systemd_scan` follows systemd's ``parse_env_file_internal`` and the
name check ``EnvironmentFile=`` applies after it. Each returns the keys its
reader sets, and is checked against the real reader on generated files
(``tests/envfile_corpus.py``): python-dotenv live in the unit tests, systemd
from a record taken on the host (and live in ``tests/host/``).
``env_keys`` returns only names that **both** readers set, so a line that
either reader reads as part of a value never becomes a key name.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field

_LINE_BREAK = re.compile(r"\r\n|\n|\r")


def line_starts(text: str) -> list[int]:
    """Offsets where each line of ``text`` starts (``\\r\\n``, ``\\n`` and ``\\r`` break lines)."""
    return [0] + [m.end() for m in _LINE_BREAK.finditer(text) if m.end() < len(text)]


@dataclass
class Scan:
    """One reader's view of a file.

    Attributes:
        sets: the names this reader ends up setting. For python-dotenv a
            later bare ``NAME`` line (no ``=``) undoes an earlier
            assignment: ``dotenv_values`` gives it ``None`` and
            pydantic-settings reads ``None`` as not set (PR-gate #143
            msg-1986; measured 2026-12-05). systemd ignores such a line.
        keys: the assignments, in file order (repeats kept), for counting
            duplicates and for checking the order against the real reader.
        key_lines: indexes (into :func:`line_starts`) of the lines those
            assignments start on.
        inside: indexes of the lines that start inside a value.
        unterminated: a quoted value was never closed.
    """

    sets: set[str] = field(default_factory=set)
    keys: list[str] = field(default_factory=list)
    key_lines: set[int] = field(default_factory=set)
    inside: set[int] = field(default_factory=set)
    unterminated: bool = False


def split_lines(text: str) -> list[str]:
    """The lines of ``text``, indexed like :func:`line_starts`."""
    return _LINE_BREAK.split(text)[: len(line_starts(text))]


def _lines_within(starts: list[int], begin: int, end: int) -> set[int]:
    """Lines whose start lies strictly inside ``(begin, end)``."""
    return {i for i, s in enumerate(starts) if begin < s < end}


# -- python-dotenv (dotenv/parser.py, 1.2) ------------------------------------

_DE_MULTILINE_WS = re.compile(r"\s*", re.UNICODE | re.MULTILINE)
_DE_WS = re.compile(r"[^\S\r\n]*", re.UNICODE)
_DE_EXPORT = re.compile(r"(?:export[^\S\r\n]+)?", re.UNICODE)
_DE_SQ_KEY = re.compile(r"'([^']+)'", re.UNICODE)
_DE_UNQ_KEY = re.compile(r"([^=\#\s]+)", re.UNICODE)
_DE_EQ = re.compile(r"(=[^\S\r\n]*)", re.UNICODE)
_DE_SQ_VALUE = re.compile(r"'((?:\\'|[^'])*)'", re.UNICODE)
_DE_DQ_VALUE = re.compile(r'"((?:\\"|[^"])*)"', re.UNICODE)
_DE_UNQ_VALUE = re.compile(r"([^\r\n]*)", re.UNICODE)
_DE_COMMENT = re.compile(r"(?:[^\S\r\n]*#[^\r\n]*)?", re.UNICODE)
_DE_EOL = re.compile(r"[^\S\r\n]*(?:\r\n|\n|\r|$)", re.UNICODE)
_DE_REST = re.compile(r"[^\r\n]*(?:\r|\n|\r\n)?", re.UNICODE)


class _NoMatchError(Exception):
    pass


def _de_match(regex: re.Pattern[str], text: str, pos: int) -> re.Match[str]:
    m = regex.match(text, pos)
    if m is None:
        raise _NoMatchError
    return m


def dotenv_scan(text: str) -> Scan:
    """python-dotenv's reading: ``parse_stream``, binding by binding.

    ``dotenv_values`` opens the file in text mode, so ``\\r\\n`` and ``\\r``
    arrive as ``\\n``; the line count does not change.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = Scan()
    starts = line_starts(text)
    pos = 0
    while pos < len(text):
        try:
            pos = _de_match(_DE_MULTILINE_WS, text, pos).end()
            if pos >= len(text):
                break
            pos = _de_match(_DE_EXPORT, text, pos).end()
            key: str | None
            key_line = bisect_right(starts, pos) - 1
            if text[pos : pos + 1] == "#":
                key = None
            else:
                m = _de_match(_DE_SQ_KEY if text[pos : pos + 1] == "'" else _DE_UNQ_KEY, text, pos)
                key, pos = m.group(1), m.end()
            pos = _de_match(_DE_WS, text, pos).end()
            assigned = False
            if text[pos : pos + 1] == "=":
                pos = _de_match(_DE_EQ, text, pos).end()
                assigned = True
                quote = text[pos : pos + 1]
                if quote in ("'", '"'):
                    try:
                        m = _de_match(_DE_SQ_VALUE if quote == "'" else _DE_DQ_VALUE, text, pos)
                    except _NoMatchError:
                        out.unterminated = True
                        raise
                    out.inside |= _lines_within(starts, pos, m.end())
                    pos = m.end()
                elif quote not in ("", "\n", "\r"):
                    pos = _de_match(_DE_UNQ_VALUE, text, pos).end()
            pos = _de_match(_DE_COMMENT, text, pos).end()
            pos = _de_match(_DE_EOL, text, pos).end()
            if key is not None and assigned:
                out.keys.append(key)
                out.key_lines.add(key_line)
                out.sets.add(key)
            elif key is not None:
                out.sets.discard(key)  # a bare NAME: dotenv_values gives it None
        except _NoMatchError:
            pos = _de_match(_DE_REST, text, pos).end()
    return out


# -- systemd (src/basic/env-file.c, parse_env_file_internal, 255) -------------

(
    _PRE_KEY,
    _KEY,
    _PRE_VALUE,
    _VALUE,
    _VALUE_ESCAPE,
    _SINGLE_QUOTE_VALUE,
    _DOUBLE_QUOTE_VALUE,
    _DOUBLE_QUOTE_VALUE_ESCAPE,
    _COMMENT,
    _COMMENT_ESCAPE,
) = range(10)
_SD_NEWLINE = "\n\r"
_SD_WHITESPACE = " \t\n\r"
_SD_COMMENTS = "#;"
_SD_QUOTED = (_SINGLE_QUOTE_VALUE, _DOUBLE_QUOTE_VALUE, _DOUBLE_QUOTE_VALUE_ESCAPE)
_SD_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def systemd_scan(text: str) -> Scan:
    """systemd's reading: one character at a time through its state machine.

    ``keys`` are the assignments ``EnvironmentFile=`` would apply: the key
    with trailing whitespace trimmed, kept only if it is a valid variable
    name. A file with a NUL byte is refused whole ("Failed to load
    environment files: Bad message", measured 2026-12-05). Control
    characters in values are kept, not refused (measured the same day).
    """
    out = Scan()
    if "\0" in text:
        return out
    starts = set(line_starts(text))
    line = 0
    key_line = 0
    state = _PRE_KEY
    key: list[str] = []

    def push() -> None:
        name = "".join(key).rstrip(_SD_WHITESPACE)
        if _SD_ENV_NAME.fullmatch(name):
            out.keys.append(name)
            out.key_lines.add(key_line)

    for i, c in enumerate(text):
        if i in starts and i:
            line += 1
            if state != _PRE_KEY:
                out.inside.add(line)
        if state == _PRE_KEY:
            if c in _SD_COMMENTS:
                state = _COMMENT
            elif c not in _SD_WHITESPACE:
                state = _KEY
                key = [c]
                key_line = line
        elif state == _KEY:
            if c in _SD_NEWLINE:
                state = _PRE_KEY
            elif c == "=":
                state = _PRE_VALUE
            else:
                key.append(c)
        elif state == _PRE_VALUE:
            if c in _SD_NEWLINE:
                push()
                state = _PRE_KEY
            elif c == "'":
                state = _SINGLE_QUOTE_VALUE
            elif c == '"':
                state = _DOUBLE_QUOTE_VALUE
            elif c == "\\":
                state = _VALUE_ESCAPE
            elif c not in _SD_WHITESPACE:
                state = _VALUE
        elif state == _VALUE:
            if c in _SD_NEWLINE:
                push()
                state = _PRE_KEY
            elif c == "\\":
                state = _VALUE_ESCAPE
        elif state == _VALUE_ESCAPE:
            state = _VALUE
        elif state == _SINGLE_QUOTE_VALUE:
            if c == "'":
                state = _PRE_VALUE
        elif state == _DOUBLE_QUOTE_VALUE:
            if c == '"':
                state = _PRE_VALUE
            elif c == "\\":
                state = _DOUBLE_QUOTE_VALUE_ESCAPE
        elif state == _DOUBLE_QUOTE_VALUE_ESCAPE:
            state = _DOUBLE_QUOTE_VALUE
        elif state == _COMMENT:
            if c == "\\":
                state = _COMMENT_ESCAPE
            elif c in _SD_NEWLINE:
                state = _PRE_KEY
        elif state == _COMMENT_ESCAPE:
            state = _PRE_KEY if c in _SD_NEWLINE else _COMMENT
    if state in (_PRE_VALUE, _VALUE, _VALUE_ESCAPE) or state in _SD_QUOTED:
        push()  # end of file ends the last assignment too
    out.unterminated = state in _SD_QUOTED
    out.sets = set(out.keys)
    return out
