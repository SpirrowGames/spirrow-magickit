"""``stop_ledger_watch_interval_seconds`` must be a positive int.

Thread T-main-stops-and-stop-ledger-watch-defects (Bohr msg-1950 §4). With 0 or
a negative interval, ``watch_forever``'s ``asyncio.sleep(interval)`` and
``wait_for(..., timeout=interval * 0.8)`` return at once, so the watcher spins
logging failures and never watches. A bool is refused too: pydantic's lax int
would read ``true`` as a one-second interval.

Pinned for both inputs the setting is read from: the env var and the YAML key
``stop_ledger.watch_interval_seconds``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from magickit.config import Settings

ENV = "MAGICKIT_STOP_LEDGER_WATCH_INTERVAL_SECONDS"


@pytest.fixture(autouse=True)
def _no_stray_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)


def _yaml(tmp_path: Path, value: str) -> Path:
    path = tmp_path / "magickit_config.yaml"
    path.write_text(f"stop_ledger:\n  watch_interval_seconds: {value}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("value", ["0", "-1", "true"])
def test_env_refuses_a_non_positive_or_bool_interval(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(ENV, value)
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("value", ["0", "-1", "true"])
def test_yaml_refuses_a_non_positive_or_bool_interval(tmp_path: Path, value: str) -> None:
    with pytest.raises(ValidationError):
        Settings.from_yaml(_yaml(tmp_path, value))


def test_env_accepts_a_positive_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "60")
    assert Settings().stop_ledger_watch_interval_seconds == 60


def test_yaml_accepts_a_positive_interval(tmp_path: Path) -> None:
    assert Settings.from_yaml(_yaml(tmp_path, "1")).stop_ledger_watch_interval_seconds == 1


def test_default_is_unchanged() -> None:
    assert Settings().stop_ledger_watch_interval_seconds == 300
