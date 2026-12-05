"""systemd still reads the generated env files as recorded (host test, opt-in).

The unit tests check the systemd port against ``tests/data/envfile_systemd.txt``.
This checks that record against the systemd on this host, so a systemd
upgrade that changes the parsing shows up here (re-record with
``uv run python -m tests.envfile_corpus --record``, then fix the port).
Runs ``env -0`` in transient ``--user`` units: no sudo, no sandbox needed.
"""

from __future__ import annotations

import os

import pytest

from magickit.hosts import envfile
from tests import envfile_corpus as corpus

pytestmark = pytest.mark.skipif(
    os.environ.get("MAGICKIT_HOST_TESTS") != "1", reason="host test; set MAGICKIT_HOST_TESTS=1"
)


def test_systemd_sets_what_was_recorded(tmp_path):
    record = corpus.read_record()
    path = tmp_path / "x.env"
    for text, names in zip(corpus.generate(), record, strict=True):
        path.write_text(text, encoding="utf-8", newline="")
        live = corpus.systemd_names(path)
        assert live == names, repr(text)
        assert sorted(set(envfile.systemd_scan(text).keys)) == live, repr(text)
