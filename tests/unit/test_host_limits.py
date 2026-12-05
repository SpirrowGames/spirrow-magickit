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


def test_the_window_boundary_is_half_open():
    # PR-gate #142 Obj-1-1: calls exactly one window old were counted
    # (age <= seconds) while the retry delay for them came out as 0. Now a
    # call counts while its age is < seconds, and not from then on.
    clock = Clock()
    lim = RateLimiter(global_windows=(Window(2, 60),), probe_windows={}, clock=clock)
    assert lim.admit("a") == 0 and lim.admit("a") == 0
    clock.t = 1059.5
    assert lim.admit("a") == 0.5  # both still count
    clock.t = 1060.0
    # Exactly one window later the first two no longer count ...
    assert lim.admit("a") == 0 and lim.admit("a") == 0
    # ... and the two just admitted fill the window, however often asked.
    for _ in range(5):
        assert lim.admit("a") == 60
    assert [len(q) for q in lim._calls.values()] == [2]  # the expired pair is pruned


def test_a_full_window_never_answers_wait_zero():
    clock = Clock()
    lim = RateLimiter(
        global_windows=(Window(3, 60), Window(5, 3600)), probe_windows={}, clock=clock
    )
    for step in range(400):
        clock.t = 1000.0 + step * 7.5  # lands exactly on window edges
        wait = lim.admit("a")
        if wait:
            assert wait > 0
        else:
            assert sum(1 for t in lim._calls["*"] if clock.t - t < 60) <= 3
            assert sum(1 for t in lim._calls["*"] if clock.t - t < 3600) <= 5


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
