"""The ported env file readers match the real ones (PR-gate #143, msg-1979).

``env_keys`` is only as safe as these ports: a port that misreads where its
reader's values end lets a value line through as a key name. So each port
is checked against its real reader on generated files that are built out
of the cases the readers disagree on (``tests/envfile_corpus.py``):

- python-dotenv: live, through ``dotenv_values(path)`` as pydantic-settings
  calls it. This runs against whichever python-dotenv is installed, so a
  parser change in a new release fails here.
- systemd: against the record of what systemd 255 set on the services host.
  ``tests/host/test_envfile_systemd.py`` re-checks the record live.
"""

from __future__ import annotations

import io
import logging
from collections import Counter
from pathlib import Path

import pytest
from dotenv import dotenv_values
from dotenv.parser import parse_stream

from magickit.hosts import envfile, fields, probes
from tests import envfile_corpus as corpus

FILES = corpus.generate()
MORE = corpus.generate(2000, seed=7)


@pytest.fixture(autouse=True)
def _quiet_dotenv():
    # python-dotenv logs every statement it gives up on.
    logger = logging.getLogger("dotenv.main")
    level = logger.level
    logger.setLevel(logging.ERROR)
    yield
    logger.setLevel(level)


def _dotenv_names(tmp: Path, text: str) -> set[str]:
    """The names python-dotenv sets from ``text``, read the way pydantic-settings reads it."""
    path = tmp / "x.env"
    path.write_text(text, encoding="utf-8", newline="")
    return {k for k, v in dotenv_values(path, encoding="utf8").items() if v is not None}


def test_the_files_exercise_the_disagreements():
    # A corpus the readers agree on would prove nothing about the boundary.
    differ = sum(envfile.dotenv_scan(t).sets != envfile.systemd_scan(t).sets for t in FILES)
    assert differ >= len(FILES) // 2
    # ... and a name undone by a later bare NAME line (msg-1986).
    undone = sum(
        bool(set(envfile.dotenv_scan(t).keys) - envfile.dotenv_scan(t).sets) for t in FILES
    )
    assert undone >= 20


def test_the_dotenv_port_matches_python_dotenv(tmp_path):
    for text in FILES + MORE + ["ZQ_A=1\nZQ_A\n", "ZQ_A=1\nZQ_A\nZQ_A=2\n", "ZQ_A\nZQ_A=1\n"]:
        port = envfile.dotenv_scan(text)
        assert port.sets == _dotenv_names(tmp_path, text), repr(text)
        # Order and repeats too, which the dict above cannot show.
        normalised = text.replace("\r\n", "\n").replace("\r", "\n")
        bindings = parse_stream(io.StringIO(normalised))
        assert port.keys == [b.key for b in bindings if b.key and b.value is not None], repr(text)


def test_the_systemd_port_matches_the_record():
    record = corpus.read_record()
    assert len(record) == len(FILES) == corpus.COUNT
    for text, names in zip(FILES, record, strict=True):
        assert sorted(envfile.systemd_scan(text).sets) == names, repr(text)


def test_env_keys_returns_exactly_the_names_both_real_readers_set(tmp_path):
    # The property the gate asked for, against the real readers rather than
    # the ports: no name one reader does not set as a key comes back.
    for text, systemd in zip(FILES, corpus.read_record(), strict=True):
        omitted: Counter[str] = Counter()
        keys = probes.parse_env_keys(text.encode(), omitted)["keys"]
        agreed = _dotenv_names(tmp_path, text) & set(systemd)
        assert keys == sorted(k for k in agreed if fields.env_key(k)), repr(text)


def test_a_bare_name_undoes_an_earlier_assignment_for_dotenv_only():
    # msg-1986, measured 2026-12-05: python-dotenv gives a later bare NAME
    # None (pydantic-settings: not set); systemd ignores the bare line.
    # The other order (msg-1987): a bare ZQ_D first, then ZQ_D=1, sets it.
    text = "ZQ_A=1\nZQ_A\nZQ_B=1\nZQ_B\nZQ_B=2\nZQ_C=1\nZQ_C # c\nZQ_D\nZQ_D=1\n"
    assert envfile.dotenv_scan(text).sets == {"ZQ_B", "ZQ_D"}
    assert envfile.systemd_scan(text).sets == {"ZQ_A", "ZQ_B", "ZQ_C", "ZQ_D"}
    omitted: Counter[str] = Counter()
    result = probes.parse_env_keys(text.encode(), omitted)
    assert result["keys"] == ["ZQ_B", "ZQ_D"]
    assert result["duplicate_keys"] == 1
    assert omitted["env_keys.one_reader_only"] == 2


def test_a_nul_byte_makes_systemd_refuse_the_file():
    # "Failed to load environment files: Bad message" (measured 2026-12-05).
    assert envfile.systemd_scan("A=1\nB=x\0y\nC=2\n").keys == []
    omitted: Counter[str] = Counter()
    assert probes.parse_env_keys(b"A=1\nB=x\0y\nC=2\n", omitted)["keys"] == []
    assert omitted["env_keys.one_reader_only"] == 3


def test_a_file_that_is_not_utf8_sets_nothing():
    # pydantic-settings opens env files as strict UTF-8 and fails on this.
    omitted: Counter[str] = Counter()
    result = probes.parse_env_keys(b"A=1\nB=\xff\n", omitted)
    assert result["keys"] == []
    assert omitted["env_keys.not_utf8"] == 1


def test_lines_are_indexed_alike():
    text = "a\r\nb\rc\n\nd"
    assert envfile.split_lines(text) == ["a", "b", "c", "", "d"]
    assert len(envfile.line_starts(text)) == 5
    assert envfile.split_lines("a\n") == ["a"]
