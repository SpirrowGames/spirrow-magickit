"""判断材料と六ヶ条の版の照合 (T-tierc-rules-served-by-magickit rev.2 §3).

msg-2476 §3 / Obj-1-3 / Obj-1-5 (T7, T8, T11). Verification is run against a
real git checkout (the same fixtures as test_tierc_rules_source.py).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from magickit.core import tierc_rules_source as src
from magickit.core.tierc_rules_source import TierCRulesSource, verify_rules_commit
from magickit.web import decisions as decisions_module
from magickit.web import escalation_labels as el
from tests.unit.test_escalation_labels import (
    AUTHORS,
    PROJECT,
    THREAD,
    esc,
    fake_adapter,
    history,
    label_post,
    page_get,
    put_material,
)
from tests.unit.test_tierc_rule_catalog import SIX, _body, _put, _rule_checkboxes, _url
from tests.unit.test_tierc_rules_source import V1, V2, Docs, _git

H1 = hashlib.sha256(V1.encode()).hexdigest()
H2 = hashlib.sha256(V2.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _authors(monkeypatch):
    monkeypatch.setattr(el, "_label_authors", lambda: AUTHORS)


@pytest.fixture
def docs(tmp_path: Path) -> Docs:
    d = Docs(tmp_path / "repos")
    d.commit(V1)
    d.clone_checkout()
    return d


@pytest.fixture
def use_source(monkeypatch):
    """Point the PUT's verification at a given source (or none)."""

    def _use(source: TierCRulesSource | None) -> None:
        monkeypatch.setattr(
            decisions_module.TierCRulesSource,
            "from_settings",
            classmethod(lambda cls, settings: source),
        )

    return _use


async def _stored(store_factory) -> dict[str, Any]:
    row = await store_factory().get_material(project=PROJECT, thread_id=THREAD)
    assert row is not None
    return row


# T7 --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["abc1234", "A" * 40, "0" * 39, 7, "", "g" * 40, ["x"]])
async def test_rules_commit_shape_is_enforced(bad, isolated_material_store):
    r = await _put(_url(), _body(rules_hash=H1, rules_commit=bad))
    assert r.status_code == 400
    assert await isolated_material_store().get_material(project=PROJECT, thread_id=THREAD) is None


@pytest.mark.asyncio
async def test_rules_commit_requires_rules_hash(isolated_material_store):
    r = await _put(_url(), _body(rules_commit="0" * 40))
    assert r.status_code == 400
    assert "rules_hash" in r.json()["error"]


@pytest.mark.asyncio
async def test_verification_states(docs, use_source, isolated_material_store):
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    use_source(docs.source())
    # match, in both accepted rules_hash forms
    for form in (H1, f"sha256:{H1}"):
        r = await _put(_url(), _body(rules_hash=form, rules_commit=c1))
        assert r.status_code == 200
        row = await _stored(isolated_material_store)
        assert (row["rules_commit"], row["rules_verified"]) == (c1, "match")
    # mismatch: the hash of another version, or not a sha256 at all
    for form in (H2, "H2"):
        r = await _put(_url(), _body(rules_hash=form, rules_commit=c1))
        assert r.status_code == 200  # fail-open: stored anyway
        assert (await _stored(isolated_material_store))["rules_verified"] == "mismatch"
    # unverifiable: commit not (yet) in the checkout's ref history
    r = await _put(_url(), _body(rules_hash=H1, rules_commit="0" * 40))
    assert r.status_code == 200
    assert (await _stored(isolated_material_store))["rules_verified"] == "unverifiable"
    # unverifiable: checkout not configured
    use_source(None)
    r = await _put(_url(), _body(rules_hash=H1, rules_commit=c1))
    assert r.status_code == 200
    assert (await _stored(isolated_material_store))["rules_verified"] == "unverifiable"


@pytest.mark.asyncio
async def test_verification_reads_the_commit_not_the_current_ref(docs):
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    c2 = docs.commit(V2)
    docs.sync()
    assert await verify_rules_commit(docs.source(), c1, H1) == "match"
    assert await verify_rules_commit(docs.source(), c2, H2) == "match"
    assert await verify_rules_commit(docs.source(), c1, H2) == "mismatch"


@pytest.mark.asyncio
async def test_mismatch_logs_error(docs, use_source, isolated_material_store, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        decisions_module.logger, "error", lambda msg, **kw: calls.append(msg)
    )
    use_source(docs.source())
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    await _put(_url(), _body(rules_hash=H2, rules_commit=c1))
    assert any("does not match" in c for c in calls)


@pytest.mark.asyncio
async def test_put_without_rules_commit_runs_no_git(use_source, isolated_material_store, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("git must not run")

    monkeypatch.setattr(src, "_git", boom)
    r = await _put(_url(), _body(rules_hash=H1))
    assert r.status_code == 200
    row = await _stored(isolated_material_store)
    assert (row["rules_commit"], row["rules_verified"]) == (None, None)


# T11 -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reput_recomputes_or_clears_verification(docs, use_source, isolated_material_store, monkeypatch):
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    c2 = docs.commit(V2)
    docs.sync()
    use_source(docs.source())

    await _put(_url(), _body(rules_hash=H1, rules_commit=c1))
    assert (await _stored(isolated_material_store))["rules_verified"] == "match"
    # rules_commit omitted -> both NULL, the old match is not carried over
    await _put(_url(), _body(rules_hash=H1))
    row = await _stored(isolated_material_store)
    assert (row["rules_commit"], row["rules_verified"]) == (None, None)
    # commit changed -> re-verified against the new commit
    await _put(_url(), _body(rules_hash=H1, rules_commit=c1))
    await _put(_url(), _body(rules_hash=H1, rules_commit=c2))
    row = await _stored(isolated_material_store)
    assert (row["rules_commit"], row["rules_verified"]) == (c2, "mismatch")
    # only the hash changed -> re-verified
    await _put(_url(), _body(rules_hash=H2, rules_commit=c2))
    assert (await _stored(isolated_material_store))["rules_verified"] == "match"
    # git fails during verification -> unverifiable, the previous match is gone
    def timeout(*a, **kw):
        raise src.TierCRulesUnavailable(src.REASON_GIT_TIMEOUT)

    monkeypatch.setattr(src, "_git", timeout)
    r = await _put(_url(), _body(rules_hash=H2, rules_commit=c2))
    assert r.status_code == 200
    assert (await _stored(isolated_material_store))["rules_verified"] == "unverifiable"


# 見出しの表示 (Obj-1-3 の表) --------------------------------------------------

C = "a" * 7 + "b" * 33


def test_heading_per_verification_state():
    base = {"rules_hash": f"sha256:{H1}", "rules_commit": C}
    assert el._rules_version_for({**base, "rules_verified": "match"}) == {
        "text": f"commit aaaaaaa · sha256 {H1[:8]}", "warning": None,
    }
    assert el._rules_version_for({**base, "rules_verified": "unverifiable"}) == {
        "text": f"commit aaaaaaa（未照合）· sha256 {H1[:8]}", "warning": None,
    }
    mism = el._rules_version_for({**base, "rules_verified": "mismatch"})
    assert mism == {"text": f"sha256 {H1[:8]}", "warning": el.RULES_MISMATCH_WARNING}
    assert "aaaaaaa" not in mism["text"]
    # an unknown state is never shown as verified
    assert "未照合" in el._rules_version_for({**base, "rules_verified": "weird"})["text"]
    # no rules_commit (NULL verification) -> nothing added, as before
    assert el._rules_version_for({"rules_hash": H1}) is None
    assert el._rules_version_for({"rules_hash": H1, "rules_commit": None, "rules_verified": None}) is None
    assert el._rules_version_for(None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "shown", "hidden"),
    [
        ("match", f"commit aaaaaaa · sha256 {H1[:8]}", el.RULES_MISMATCH_WARNING),
        ("unverifiable", "commit aaaaaaa（未照合）", el.RULES_MISMATCH_WARNING),
        ("mismatch", el.RULES_MISMATCH_WARNING, "commit aaaaaaa"),
    ],
)
async def test_judgement_page_renders_heading(state, shown, hidden, isolated_material_store):
    await put_material(
        isolated_material_store, "msg-2", rules_hash=H1, rules=SIX,
        rules_commit=C, rules_verified=state,
    )
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert r.status_code == 200
    assert shown in r.text
    assert hidden not in r.text


# T8 --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_is_still_looked_up_by_rules_hash_only(docs, use_source, isolated_material_store):
    """The ref moving on (or a commit being attached) does not change the list."""
    await put_material(
        isolated_material_store, "msg-2", rules_hash=H1, rules=SIX,
        rules_commit=_git(docs.checkout, "rev-parse", "origin/main"), rules_verified="match",
    )
    before = await page_get(fake_adapter([esc("msg-2")]))
    docs.commit(V2)
    docs.sync()
    use_source(docs.source())
    after = await page_get(fake_adapter([esc("msg-2")]))
    assert _rule_checkboxes(before.text) == _rule_checkboxes(after.text) == [
        f"rule_{n}" for n in range(1, 7)
    ]
    assert "現行 main" not in after.text  # no current-version note (Obj-1-4 cut)


@pytest.mark.asyncio
async def test_material_without_commit_renders_as_before(isolated_material_store):
    await put_material(isolated_material_store, "msg-2", rules_hash=H1, rules=SIX)
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert "esc-label-rules-version" not in r.text
    assert "esc-label-rules-warning" not in r.text


@pytest.mark.asyncio
async def test_legacy_list_gets_no_version_heading(isolated_material_store):
    """A commit on a material whose list is not stored: no version next to the legacy list."""
    await put_material(
        isolated_material_store, "msg-2", rules_hash=H1,
        rules_commit=C, rules_verified="match",
    )
    r = await page_get(fake_adapter([esc("msg-2")]))
    assert el.LEGACY_RULES_NOTICE in r.text
    assert "esc-label-rules-version" not in r.text


# label snapshot --------------------------------------------------------------


@pytest.mark.asyncio
async def test_label_snapshot_records_rules_commit(isolated_label_store, isolated_material_store):
    await put_material(
        isolated_material_store, "msg-2", rules_hash=H1, rules=SIX,
        rules_commit=C, rules_verified="match",
    )
    form = {"_esc_label": "should_ask", "_esc_tags": ["rule_1"], "_esc_target": "msg-2"}
    r = await label_post(fake_adapter([esc("msg-2")]), form)
    assert r.status_code in (200, 303)
    rows = await history(isolated_label_store, "msg-2")
    assert rows and rows[-1]["rules_commit"] == C
    assert rows[-1]["rules_hash"] == H1
