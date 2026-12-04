"""Rate limits of the unauthenticated door (``hosts.limits``)."""

from __future__ import annotations

from magickit.hosts.limits import RateLimiter, Window


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_global_window():
    clock = Clock()
    lim = RateLimiter(global_windows=(Window(2, 60),), probe_windows={}, clock=clock)
    assert lim.admit("a") == 0 and lim.admit("b") == 0
    wait = lim.admit("c")
    assert 59 <= wait <= 60
    clock.t += 61
    assert lim.admit("c") == 0


def test_per_probe_window_on_top_of_global():
    clock = Clock()
    lim = RateLimiter(
        global_windows=(Window(100, 60),),
        probe_windows={"journal_summary": (Window(1, 60),)},
        clock=clock,
    )
    assert lim.admit("journal_summary") == 0
    assert lim.admit("journal_summary") > 0
    assert lim.admit("unit_state") == 0  # others are not held up


def test_a_refused_call_is_not_counted():
    clock = Clock()
    lim = RateLimiter(global_windows=(Window(1, 60),), probe_windows={}, clock=clock)
    assert lim.admit("a") == 0
    for _ in range(10):
        assert lim.admit("a") > 0
    clock.t += 61
    assert lim.admit("a") == 0


def test_hour_window():
    clock = Clock()
    lim = RateLimiter(
        global_windows=(Window(100, 60), Window(3, 3600)), probe_windows={}, clock=clock
    )
    for _ in range(3):
        assert lim.admit("a") == 0
        clock.t += 61
    assert lim.admit("a") > 3000
