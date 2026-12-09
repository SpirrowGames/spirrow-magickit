"""Unit-test-scoped fixtures.

The tree-wide fixtures live in ``tests/conftest.py`` (``temp_db_path``,
``state_manager``, ``task_queue``, ``event_loop``). This file adds the
one thing that is unit-specific: **isolating the S5'' decision material
store per test**, so a test that only cares about the D-26' branches
does not leak a SQLite file into the repo's ``data/`` dir, and tests
that DO care get a fresh empty store.

The mechanism is a small autouse patch on ``decisions._get_material_store``
returning a ``DecisionMaterialStore`` bound to a ``tmp_path`` file. Tests
that want to seed materials call ``material_store()`` from this fixture
to obtain the same store instance the handler will see.
"""

from __future__ import annotations

import os
import tempfile
from typing import Callable
from unittest.mock import AsyncMock

import pytest

from magickit.core.decision_materials import DecisionMaterialStore
from magickit.mcp.tools import chatroom as chatroom_tools
from magickit.web import board as board_module
from magickit.web import decisions as decisions_module

#: The production ``_get_material_store`` captured at **import time**
#: (T-material-store-per-request-sync-io / msg-326 M1).
#:
#: Deliberately not read inside the fixture: by the time a fixture body
#: runs, an outer-scope fixture may already have swapped the module
#: attribute for a stub, and we would capture *that* — clearing a cache
#: the production function does not own, silently. Reading it here binds
#: the real callable structurally, before any patching can occur.
#:
#: ``tests/unit/test_decision_material_store_singleton.py`` captures the
#: same reference the same way ∴ this is a unification with an existing
#: pattern, not a new one.
_REAL_GET_MATERIAL_STORE = decisions_module._get_material_store


@pytest.fixture(autouse=True)
def fresh_board_pr_read(monkeypatch):
    """Start every test with no cached board PR read.

    ``board._PR_READ`` holds the last GitHub read for
    ``board_pr_refresh_seconds`` (300 by default), and tests swap
    ``pr_watch.collect_pr_snapshots`` per test ∴ without this reset a test
    would be served the snapshots the previous test's fake returned.
    """
    monkeypatch.setattr(board_module, "_PR_READ", None)


@pytest.fixture(autouse=True)
def no_loop_merge_read(monkeypatch):
    """The inbox reads ``/dashboard/prs``'s overview for the ループ merge 停滞
    card; in the unit env that would be a github-mcp round trip per test.

    Default: an empty overview (no open PRs, no notice). Tests of the card
    itself restore the real seam (``tests/unit/test_loop_merge_stuck.py``).
    """
    from datetime import datetime, timezone

    from magickit.web import prs as prs_module

    async def _empty(settings):
        return prs_module.Overview(
            checked_at=datetime.now(timezone.utc), rows=[], approved=set(), notices=[]
        ), []

    monkeypatch.setattr(board_module, "_loop_merge_overview", _empty)


@pytest.fixture(autouse=True)
def stub_decision_identity_lookup(monkeypatch):
    """Default the *decision page's* identity lookup to "registered".

    Scoped to ``decisions_module._resolve_identity`` (the local wrapper
    added by I-19 / msg-146 §3), so the fixture does **not** interfere
    with the role / next_participant / pr-gate tests that drive
    ``chatroom_tools._lookup_identity`` through a mocked
    ``_prismind_adapter``. Those tests share the identity registry the
    real POST-time gate uses; the decision page wrapper is a separate
    binding for exactly this test-isolation reason.

    Why the default is "registered" rather than the real Prismind call:
    the real call is a connection-refused per candidate in the unit
    env, which is (a) ~4s per test at the render-budget cap and (b) a
    behaviour swap unrelated tests were not written for (the select
    empties, ``parked_author`` is dropped, etc). Tests that WANT to
    observe UNKNOWN / UNREGISTERED branches override with
    ``patch.object(chatroom_tools, "_lookup_identity", side_effect=...)``
    (that is the surface the decision-page wrapper calls into).

    The stubbed verdict is "registered with no allowed_roles" — the
    same shape ``_identity_response`` uses in
    ``test_next_participant_gate``: ``found=True`` satisfies the select
    filter, ``allowed_roles=()`` is inert because the filter does not
    read it.
    """
    async def _stub(name: str):
        return chatroom_tools._IdentityLookup(
            unavailable_reason=None, found=True, allowed_roles=()
        )

    monkeypatch.setattr(decisions_module, "_resolve_identity", _stub)
    yield _stub


@pytest.fixture(autouse=True)
def isolated_material_store(monkeypatch) -> Callable[[], DecisionMaterialStore]:
    """Redirect ``decisions._get_material_store`` to a per-test temp file.

    Return value: a callable that yields the isolated store, so tests
    that want to seed materials write via the same DB the handler will
    read. Autouse so tests that don't care get isolation for free.

    The temp file is cleaned up when the test ends (regardless of
    success/failure) **after the ``yield`` below** — this is a yield
    fixture, not a ``request.addfinalizer`` one. We use a plain
    ``NamedTemporaryFile`` rather than pytest's ``tmp_path`` so the
    fixture stays usable in non-async tests that don't take ``tmp_path``
    directly.

    **cache_clear safety net** (T-material-store-per-request-sync-io): the
    production ``_get_material_store`` is now ``functools.lru_cache``-
    wrapped so `get_settings()` / `mkdir` run once per process. Every test
    replaces the function whole via ``monkeypatch.setattr`` below ∴ the
    cache on the original is inert during patched calls, but we still
    clear it around each test as defence in depth (any test that reaches
    the real function must not observe a store cached from an earlier
    test whose settings differed). Both clears go through
    ``_REAL_GET_MATERIAL_STORE``, never through the module attribute.
    """
    # Defence in depth: reset the singleton cache before patching.
    # Unconditional on purpose (msg-326 M3): the precondition this used to
    # guard with ``hasattr`` -- production keeping its lru_cache decorator
    # -- is already pinned by ``test_get_material_store_is_lru_cached`` ∴ a
    # guard here is a second copy whose only effect is to turn a broken
    # premise into silence. Louder beats silent: if the decorator ever goes,
    # every unit test fails with AttributeError instead of nothing happening.
    _REAL_GET_MATERIAL_STORE.cache_clear()

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    store = DecisionMaterialStore(db_path=db_path)

    monkeypatch.setattr(decisions_module, "_get_material_store", lambda: store)

    def factory() -> DecisionMaterialStore:
        return store

    yield factory

    # Cleanup: aiosqlite closes the connection per call ∴ no lingering
    # handle. Deleting the file is safe.
    if os.path.exists(db_path):
        try:
            os.unlink(db_path)
        except OSError:
            # On Windows a stray handle can prevent unlink. Test isolation
            # still holds (each test got its own file) ∴ leave it for the
            # OS temp reaper rather than failing the run.
            pass

    # Clear again on the way out, so state the real function accreted via
    # code paths that bypass the module attribute does not leak forward.
    #
    # Measured, not assumed (msg-326 §1): at THIS point monkeypatch has not
    # undone anything yet. This fixture takes ``monkeypatch`` as an argument
    # ∴ monkeypatch is set up first and torn down last (LIFO), so
    # ``decisions_module._get_material_store`` is still the lambda stub
    # here. Reading the module attribute would find a stub with no
    # ``cache_clear`` -- which is exactly the silent no-op this line used to
    # be. Clear the reference captured at import time instead.
    _REAL_GET_MATERIAL_STORE.cache_clear()


@pytest.fixture
def owner_check_passes(monkeypatch):
    """Let ``chatroom_open_thread`` past the D-8 (1) owner existence check.

    For open-thread tests about something else (delegation, role gate,
    next_participant, mojibake) whose fake registry does not carry the
    owner. The owner check itself is tested in
    ``tests/unit/test_open_thread_owner_check.py``.
    """
    monkeypatch.setattr(chatroom_tools, "_check_owner_exists", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def isolated_label_store(monkeypatch):
    """Redirect ``escalation_labels._get_label_store`` to a per-test temp file.

    Same shape as ``isolated_material_store``: the escalation label store
    (T-decision-page-escalation-feedback-label) shares the SQLite file in
    production, and an unpatched test would write into the repo's ``data/``.
    Returns a callable yielding the store the handlers will see.
    """
    from magickit.core.escalation_labels import EscalationLabelStore
    from magickit.web import escalation_labels as labels_module

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    store = EscalationLabelStore(db_path=db_path)
    monkeypatch.setattr(labels_module, "_get_label_store", lambda: store)

    yield lambda: store

    if os.path.exists(db_path):
        try:
            os.unlink(db_path)
        except OSError:
            pass


#: The production ``decision_next.schedule_for_material`` captured at import
#: time (same reason as ``_REAL_GET_MATERIAL_STORE``). Tests of the scheduler
#: itself call this.
from magickit.web import decision_next as _decision_next_module  # noqa: E402

REAL_SCHEDULE_FOR_MATERIAL = _decision_next_module.schedule_for_material


@pytest.fixture(autouse=True)
def isolate_decision_next_hints(monkeypatch, tmp_path):
    """「次の担当」の推定を、本物の Lexora と ``data/magickit.db`` から切り離す。

    推定は判断 UI を描くたびに (新鮮な材料があれば) 走る ∴ これが無いと
    判断ページを描くだけのテストが本物の Lexora light (:8110) を叩き、
    作業ツリーの ``data/magickit.db`` に結果を書く (2026-12-06 に実際に起きた)。

    - 推定 (``infer_hints``) は既定で「推定なし」(``{}``) を返す AsyncMock。
      推定を見たいテストは ``isolate_decision_next_hints.return_value = {...}``
      か ``side_effect`` を差し替える (fixture の戻り値がその mock)。
    - 保存先はテストごとの一時ファイル。
    - 材料 PUT 後の裏の推定 (Conclair を読む) は既定で何もしない。
      試すときは ``REAL_SCHEDULE_FOR_MATERIAL`` を使う。
    """
    from magickit.core.decision_next_hints import DecisionNextHintStore

    store = DecisionNextHintStore(db_path=str(tmp_path / "decision_next_hints.db"))
    monkeypatch.setattr(_decision_next_module, "_store", lambda settings: store)
    infer = AsyncMock(return_value={})
    monkeypatch.setattr(_decision_next_module, "infer_hints", infer)
    monkeypatch.setattr(
        _decision_next_module, "schedule_for_material", lambda *a, **k: None
    )
    _decision_next_module._INFLIGHT.clear()
    _decision_next_module._LATEST.clear()
    _decision_next_module._STORE_LOCKS.clear()
    yield infer
    _decision_next_module._INFLIGHT.clear()
    _decision_next_module._LATEST.clear()
    _decision_next_module._STORE_LOCKS.clear()


@pytest.fixture(autouse=True)
def isolated_precedent_store(monkeypatch, tmp_path):
    """判例 (判例による一次対応 単位 1) を ``data/magickit.db`` と Prismind から切り離す。

    - store はテストごとの一時ファイル。戻り値はその store を返す callable。
    - Prismind の索引 (``schedule_index``) は既定で何もしない。索引を試す
      テストは ``REAL_SCHEDULE_INDEX`` / ``index_precedent`` を直接使う。
    """
    from magickit.core.precedents import PrecedentStore
    from magickit.web import precedents as precedents_module

    store = PrecedentStore(db_path=str(tmp_path / "precedents.db"))
    monkeypatch.setattr(precedents_module, "_get_precedent_store", lambda: store)
    monkeypatch.setattr(precedents_module, "schedule_index", lambda row: None)
    yield lambda: store


from magickit.web import precedents as _precedents_module  # noqa: E402

#: The production ``precedents.schedule_index`` captured at import time.
REAL_SCHEDULE_INDEX = _precedents_module.schedule_index

from magickit.web import decision_precedents as _decision_precedents_module  # noqa: E402
from magickit.web import precedent_search as _precedent_search_module  # noqa: E402

#: The production functions the fixture below replaces, captured at import time.
REAL_GET_PRECEDENT_HINT = _decision_precedents_module.get_hint
REAL_PRECEDENT_SCHEDULE_FOR_MATERIAL = _decision_precedents_module.schedule_for_material
REAL_SEARCH_PRECEDENTS = _precedent_search_module.search_precedents
REAL_PR_MERGED = _decision_precedents_module.pr_merged


@pytest.fixture(autouse=True)
def isolate_decision_precedents(monkeypatch, tmp_path):
    """前例のヒント (判例による一次対応 単位 2) を Prismind / Lexora / GitHub と
    ``data/magickit.db`` から切り離す。

    - 描画時のヒント (``get_hint``) は既定で「ヒントなし」(``None``)。これが無いと、
      判断ページを描くだけの既存テストの既定値 (選択肢・宛先) が定型文で変わり、
      ``next_human`` の材料では本物の Prismind / Lexora を叩く。
    - 照合 (``precedent_search.search_precedents``) は既定で「当たりなし」、
      GitHub の PR の状態 (``pr_merged``) は既定で「分からない」。
    - 材料 PUT 後の裏の作成は既定で何もしない。保存先はテストごとの一時ファイル。

    本物の経路を試すテストは ``REAL_*`` を monkeypatch で戻す。戻り値は mock の
    束 (``.get_hint`` / ``.search`` / ``.pr_merged`` / ``.store``)。
    """
    from types import SimpleNamespace

    from magickit.core.decision_precedent_hints import DecisionPrecedentHintStore

    store = DecisionPrecedentHintStore(db_path=str(tmp_path / "decision_precedent_hints.db"))
    monkeypatch.setattr(_decision_precedents_module, "_store", lambda settings: store)
    get_hint = AsyncMock(return_value=None)
    monkeypatch.setattr(_decision_precedents_module, "get_hint", get_hint)
    monkeypatch.setattr(
        _decision_precedents_module, "schedule_for_material", lambda *a, **k: None
    )
    search = AsyncMock(
        return_value=_precedent_search_module.PrecedentSearchResult(
            outcome=_precedent_search_module.OUTCOME_NO_HITS
        )
    )
    monkeypatch.setattr(_precedent_search_module, "search_precedents", search)
    merged = AsyncMock(return_value=None)
    monkeypatch.setattr(_decision_precedents_module, "pr_merged", merged)
    for registry in (
        _decision_precedents_module._INFLIGHT,
        _decision_precedents_module._LATEST,
        _decision_precedents_module._STORE_LOCKS,
    ):
        registry.clear()
    yield SimpleNamespace(get_hint=get_hint, search=search, pr_merged=merged, store=store)
    for registry in (
        _decision_precedents_module._INFLIGHT,
        _decision_precedents_module._LATEST,
        _decision_precedents_module._STORE_LOCKS,
    ):
        registry.clear()
