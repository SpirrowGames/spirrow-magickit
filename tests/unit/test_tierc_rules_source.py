"""The Tier-C rules reader against real git repos (msg-2476 §5 T1-T5, T9, T10).

A bare repo plays spirrow-docs, a clone plays Prismind's checkout, and a
second clone is where "upstream" commits are made and pushed. The checkout
only learns about them through ``git fetch`` -- which this module never runs.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from magickit.core import tierc_rules_source as src
from magickit.core.tierc_rules_source import (
    TierCRulesCommitRejected,
    TierCRulesSource,
    TierCRulesUnavailable,
    error_payload,
    read_rules,
)

RULES_PATH = "docs/platform/tierc_rules.toml"
V1 = "# 六ヶ条 v1\n[[rule]]\nid = \"cost\"\ntext = \"費用\"\n"
V2 = "# 六ヶ条 v2\n[[rule]]\nid = \"cost\"\ntext = \"費用が変わる\"\n"

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
    # the helper's own `git status` must not refresh the index under test
    "GIT_OPTIONAL_LOCKS": "0",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false", *args],
        cwd=cwd, env=_GIT_ENV, check=True, capture_output=True,
    ).stdout.decode().strip()


class Docs:
    """bare upstream + Prismind-like checkout + an author clone."""

    def __init__(self, root: Path) -> None:
        self.bare = root / "docs.git"
        self.checkout = root / "checkout"
        self.author = root / "author"
        root.mkdir(parents=True, exist_ok=True)
        _git(root, "init", "--bare", str(self.bare))
        _git(root, "clone", str(self.bare), str(self.author))
        _git(self.author, "checkout", "-b", "main")

    def commit(self, content: str | bytes, path: str = RULES_PATH, *, branch: str = "main") -> str:
        f = self.author / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        _git(self.author, "add", "-A")
        _git(self.author, "commit", "-m", "c", "--allow-empty")
        _git(self.author, "push", "origin", f"HEAD:{branch}")
        return _git(self.author, "rev-parse", "HEAD")

    def clone_checkout(self) -> None:
        _git(self.author.parent, "clone", str(self.bare), str(self.checkout))

    def sync(self) -> None:
        _git(self.checkout, "fetch", "origin")

    def source(self, **kw: str) -> TierCRulesSource:
        return TierCRulesSource(docs_dir=str(self.checkout), **kw)


@pytest.fixture
def docs(tmp_path: Path) -> Docs:
    d = Docs(tmp_path / "repos")
    d.commit(V1)
    d.clone_checkout()
    return d


# T1 ---------------------------------------------------------------------


def test_returns_rules_at_ref_with_version(docs: Docs) -> None:
    head = _git(docs.checkout, "rev-parse", "origin/main")
    out = read_rules(docs.source())
    assert out["commit_sha"] == head
    assert out["ref_sha"] == head
    assert out["path"] == RULES_PATH
    assert out["content"] == V1
    assert out["sha256"] == hashlib.sha256(V1.encode("utf-8")).hexdigest()
    assert out["content"].encode("utf-8") == V1.encode("utf-8")
    assert out["ref"] == "origin/main"


def test_reads_the_ref_not_the_worktree(docs: Docs) -> None:
    (docs.checkout / RULES_PATH).write_text("local edit\n", encoding="utf-8")
    assert read_rules(docs.source())["content"] == V1


def test_ref_advances_only_after_sync(docs: Docs) -> None:
    c2 = docs.commit(V2)
    assert read_rules(docs.source())["content"] == V1  # not fetched yet
    docs.sync()
    out = read_rules(docs.source())
    assert (out["commit_sha"], out["content"]) == (c2, V2)


def test_fetch_head_mtime_is_a_hint(docs: Docs) -> None:
    assert read_rules(docs.source())["fetch_head_mtime"] is None  # never fetched
    docs.sync()
    assert isinstance(read_rules(docs.source())["fetch_head_mtime"], str)


# T2 ---------------------------------------------------------------------


def test_ref_moving_mid_call_does_not_mix_versions(docs: Docs, monkeypatch) -> None:
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    docs.commit(V2)
    real = src._git
    moved = {"done": False}

    def git_then_sync(source, *args):
        result = real(source, *args)
        if args[0] == "rev-parse" and "--verify" in args and not moved["done"]:
            moved["done"] = True
            docs.sync()  # Prismind syncs right after base was resolved
        return result

    monkeypatch.setattr(src, "_git", git_then_sync)
    out = read_rules(docs.source())
    assert moved["done"]
    assert (out["commit_sha"], out["content"]) == (c1, V1)
    assert out["sha256"] == hashlib.sha256(V1.encode()).hexdigest()


# T3 ---------------------------------------------------------------------


def _state(checkout: Path) -> tuple:
    git_dir = checkout / ".git"
    index = git_dir / "index"
    index_bytes, index_mtime = index.read_bytes(), index.stat().st_mtime_ns
    return (
        index_bytes,
        index_mtime,
        sorted(p.name for p in git_dir.iterdir()),
        _git(checkout, "rev-parse", "HEAD"),
        _git(checkout, "rev-parse", "origin/main"),
        _git(checkout, "status", "--porcelain"),
    )


def test_checkout_is_left_untouched(docs: Docs) -> None:
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    docs.commit(V2)  # upstream moved; the reader must not fetch it
    before = _state(docs.checkout)
    read_rules(docs.source())
    read_rules(docs.source(), commit=c1)
    after = _state(docs.checkout)
    assert before == after
    assert not (docs.checkout / ".git" / "index.lock").exists()


def test_git_runs_without_optional_locks_or_prompt(monkeypatch) -> None:
    env = src._child_env()
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    monkeypatch.setenv("GITHUB_TOKEN", "secret-value")
    assert "GITHUB_TOKEN" not in src._child_env()


# T4 ---------------------------------------------------------------------


def test_not_configured_is_unavailable() -> None:
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(None)
    assert e.value.reason == src.REASON_NOT_CONFIGURED


def test_missing_path_is_unavailable(docs: Docs) -> None:
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(docs.source(path="no/such/file.toml"))
    assert e.value.reason == src.REASON_PATH_MISSING


def test_non_utf8_is_unavailable(docs: Docs) -> None:
    docs.commit(b"\xff\xfe not utf-8\n")
    docs.sync()
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(docs.source())
    assert e.value.reason == src.REASON_NOT_UTF8


def test_no_stale_copy_after_a_good_read(docs: Docs, tmp_path: Path) -> None:
    good = docs.source()
    assert read_rules(good)["content"] == V1
    gone = TierCRulesSource(docs_dir=str(tmp_path / "vanished"))
    with pytest.raises(TierCRulesUnavailable):
        read_rules(gone)
    docs.commit(b"\xff")
    docs.sync()
    with pytest.raises(TierCRulesUnavailable):
        read_rules(good)


@pytest.mark.parametrize("bad_path", ["/etc/passwd", "../x.toml", "a/../../x", "", "C:x"])
def test_unsafe_path_setting_is_refused(docs: Docs, bad_path: str) -> None:
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(TierCRulesSource(docs_dir=str(docs.checkout), path=bad_path))
    assert e.value.reason == src.REASON_NOT_CONFIGURED


# T5 ---------------------------------------------------------------------


def test_past_commit_on_ref_is_served(docs: Docs) -> None:
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    c2 = docs.commit(V2)
    docs.sync()
    out = read_rules(docs.source(), commit=c1)
    assert (out["commit_sha"], out["content"], out["ref_sha"]) == (c1, V1, c2)
    assert out["sha256"] == hashlib.sha256(V1.encode()).hexdigest()


def test_commit_not_on_ref_is_refused(docs: Docs) -> None:
    _git(docs.author, "checkout", "-b", "feature")
    side = docs.commit("unmerged\n", branch="feature")
    docs.sync()  # the checkout knows the object, but it is not on main
    with pytest.raises(TierCRulesCommitRejected) as e:
        read_rules(docs.source(), commit=side)
    assert e.value.reason == src.REASON_COMMIT_NOT_ON_REF


def test_unknown_commit_is_refused(docs: Docs) -> None:
    with pytest.raises(TierCRulesCommitRejected) as e:
        read_rules(docs.source(), commit="0" * 40)
    assert e.value.reason == src.REASON_COMMIT_NOT_ON_REF


@pytest.mark.parametrize(
    "bad", ["abc1234", "A" * 40, "g" * 40, "0" * 39, "0" * 41, "HEAD", "--all", "origin/main"]
)
def test_malformed_commit_is_refused(docs: Docs, bad: str) -> None:
    with pytest.raises(TierCRulesCommitRejected) as e:
        read_rules(docs.source(), commit=bad)
    assert e.value.reason == src.REASON_MALFORMED_COMMIT


def test_ancestry_is_judged_against_the_fixed_base(docs: Docs, monkeypatch) -> None:
    """A commit landing on main mid-call is judged against base, not the new ref."""
    c2 = docs.commit(V2)
    real = src._git
    seen: list[tuple[str, ...]] = []
    synced: list[str] = []

    def spy(source, *args):
        seen.append(args)
        # Trigger on the base resolution itself, not on a call count: other
        # git calls (the partial-clone config probe) run before it.
        if args[0] == "rev-parse" and "--verify" in args and not synced:
            result = real(source, *args)
            docs.sync()  # c2 is now on origin/main, but base is the old head
            synced.append(result.stdout.decode("ascii").strip())
            return result
        return real(source, *args)

    monkeypatch.setattr(src, "_git", spy)
    with pytest.raises(TierCRulesCommitRejected) as e:
        read_rules(docs.source(), commit=c2)
    # the sync really ran mid-call, after base was resolved
    assert synced and synced[0] != c2
    assert _git(docs.checkout, "rev-parse", "origin/main") == c2
    assert e.value.reason == src.REASON_COMMIT_NOT_ON_REF
    anc = next(a for a in seen if a[0] == "merge-base")
    assert "origin/main" not in anc
    assert anc[-1] == synced[0]
    # rejected by ancestry (merge-base exit 1 on a known commit), not as an
    # unknown object: the existence probe never ran
    assert not any(a[0] == "cat-file" and a[1] == "-e" for a in seen)


# T9 ---------------------------------------------------------------------


def test_git_timeout_is_unavailable(docs: Docs, monkeypatch) -> None:
    def timeout(*a, **kw):
        assert kw["timeout"] == src.GIT_TIMEOUT_S
        raise subprocess.TimeoutExpired(cmd="git", timeout=kw["timeout"])

    monkeypatch.setattr(src.subprocess, "run", timeout)
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(docs.source())
    assert e.value.reason == src.REASON_GIT_TIMEOUT


def test_git_missing_is_unavailable(docs: Docs, monkeypatch) -> None:
    def missing(*a, **kw):
        raise FileNotFoundError("git")

    monkeypatch.setattr(src.subprocess, "run", missing)
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(docs.source())
    assert e.value.reason == src.REASON_GIT_MISSING


def test_git_nonzero_is_unavailable(docs: Docs) -> None:
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(docs.source(ref="origin/no-such-branch"))
    assert e.value.reason == src.REASON_GIT_FAILED


def test_not_a_repo_is_unavailable(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(TierCRulesSource(docs_dir=str(tmp_path / "plain")))
    assert e.value.reason == src.REASON_GIT_FAILED


# T10 --------------------------------------------------------------------


def test_errors_never_carry_the_path_or_ref(docs: Docs, tmp_path: Path) -> None:
    secret_dir = str(tmp_path / "HOSTPATH-marker")
    cases = [
        TierCRulesSource(docs_dir=secret_dir, ref="REFMARKER/main"),
        TierCRulesSource(docs_dir=str(docs.checkout), ref="REFMARKER/main"),
        TierCRulesSource(docs_dir=str(docs.checkout), path="PATHMARKER/x.toml"),
    ]
    for source in cases:
        with pytest.raises(TierCRulesUnavailable) as e:
            read_rules(source)
        text = repr(error_payload(e.value)) + str(e.value)
        for marker in ("HOSTPATH-marker", "REFMARKER", "PATHMARKER", str(tmp_path)):
            assert marker not in text


# PR #174 gate objection 1: replacement objects ------------------------------


def test_replacement_objects_are_ignored(docs: Docs) -> None:
    """A local refs/replace/* entry must not change content or ancestry."""
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    blob = _git(docs.checkout, "rev-parse", f"{c1}:{RULES_PATH}")
    # a blob with unmerged content, substituted for the approved blob
    fake = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=docs.checkout, env=_GIT_ENV,
        input=b"UNMERGED CONTENT\n", capture_output=True, check=True,
    ).stdout.decode().strip()
    _git(docs.checkout, "replace", blob, fake)
    # sanity: plain git now shows the substituted content
    assert _git(docs.checkout, "cat-file", "blob", f"{c1}:{RULES_PATH}") == "UNMERGED CONTENT"
    out = read_rules(docs.source())
    assert (out["commit_sha"], out["content"]) == (c1, V1)
    assert out["sha256"] == hashlib.sha256(V1.encode()).hexdigest()


def test_replacement_commit_cannot_forge_ancestry(docs: Docs) -> None:
    """Replacing main's head with a commit whose parent is an unmerged one does not make it 'on main'."""
    c1 = _git(docs.checkout, "rev-parse", "origin/main")
    _git(docs.author, "checkout", "-b", "feature")
    side = docs.commit("unmerged\n", branch="feature")
    docs.sync()
    tree = _git(docs.checkout, "rev-parse", f"{c1}^{{tree}}")
    forged = subprocess.run(
        ["git", "commit-tree", tree, "-p", side, "-m", "forged"],
        cwd=docs.checkout, env=_GIT_ENV, capture_output=True, check=True,
    ).stdout.decode().strip()
    _git(docs.checkout, "replace", c1, forged)
    # sanity: plain git is fooled
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", side, "origin/main"],
        cwd=docs.checkout, env=_GIT_ENV,
    ).returncode == 0
    with pytest.raises(TierCRulesCommitRejected) as e:
        read_rules(docs.source(), commit=side)
    assert e.value.reason == src.REASON_COMMIT_NOT_ON_REF


def test_child_env_disables_replace_and_lazy_fetch() -> None:
    env = src._child_env()
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["GIT_NO_LAZY_FETCH"] == "1"


# PR #174 gate objection 2: partial clones -----------------------------------


def _object_files(repo: Path) -> set[str]:
    objects = repo / ".git" / "objects"
    return {str(p.relative_to(objects)) for p in objects.rglob("*") if p.is_file()}


def _present_object_ids(repo: Path) -> set[str]:
    """Object ids stored in ``repo`` (packs + loose), read from files only.

    ``git show-index`` parses an ``.idx`` from stdin and never touches the
    object store, so it cannot trigger a promisor fetch.
    """
    objects = repo / ".git" / "objects"
    ids: set[str] = set()
    for idx in (objects / "pack").glob("*.idx"):
        out = subprocess.run(
            ["git", "show-index"], input=idx.read_bytes(), env=_GIT_ENV,
            capture_output=True, check=True,
        ).stdout.decode("ascii")
        ids.update(line.split()[1] for line in out.splitlines() if line.strip())
    for d in objects.glob("[0-9a-f][0-9a-f]"):
        ids.update(d.name + f.name for f in d.iterdir() if f.is_file())
    return ids


def test_partial_clone_is_refused_without_fetching(docs: Docs, tmp_path: Path) -> None:
    _git(docs.bare, "config", "uploadpack.allowFilter", "true")
    partial = tmp_path / "partial"
    _git(tmp_path, "clone", "--no-checkout", "--filter=blob:none", docs.bare.as_uri(), str(partial))
    # The rules blob is promised, not present. Established from the bare
    # upstream's blob id and the partial clone's pack indexes + loose objects,
    # without any object-reading command in the partial clone (on git < 2.44,
    # which ignores GIT_NO_LAZY_FETCH, such a command would fetch the blob).
    blob_id = _git(docs.bare, "rev-parse", f"main:{RULES_PATH}")
    present = _present_object_ids(partial)
    assert _git(docs.bare, "rev-parse", "main") in present  # the probe sees objects
    assert blob_id not in present
    before = _object_files(partial)
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(TierCRulesSource(docs_dir=str(partial)))
    assert e.value.reason == src.REASON_PARTIAL_CLONE
    assert _object_files(partial) == before


def test_promisor_remote_alone_is_refused(docs: Docs) -> None:
    _git(docs.checkout, "config", "remote.origin.promisor", "true")
    with pytest.raises(TierCRulesUnavailable) as e:
        read_rules(docs.source())
    assert e.value.reason == src.REASON_PARTIAL_CLONE


def test_non_promisor_remote_setting_is_served(docs: Docs) -> None:
    _git(docs.checkout, "config", "remote.origin.promisor", "false")
    assert read_rules(docs.source())["content"] == V1


# --- default path (msg-2790 §1-2, Obj-4-3) ------------------------------------

def test_default_path_is_the_canonical_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """config's default and the source's default are both the literal path.

    ``RULES_PATH`` is this module's own literal, independent of production
    constants.

    Compared to the literal, not only to each other: if both took the same
    wrong value from one constant, a mutual-agreement check would still pass.
    """
    from magickit.config import Settings

    for name in ("MAGICKIT_TIERC_DOCS_DIR", "MAGICKIT_TIERC_DOCS_REF", "MAGICKIT_TIERC_DOCS_PATH"):
        monkeypatch.delenv(name, raising=False)

    assert src.DEFAULT_PATH == RULES_PATH
    assert Settings.model_fields["tierc_docs_path"].default == RULES_PATH
    settings = Settings()
    assert settings.tierc_docs_path == RULES_PATH
    assert settings.tierc_docs_path == src.DEFAULT_PATH
    assert TierCRulesSource.from_settings(
        settings.model_copy(update={"tierc_docs_dir": "/x"})
    ).path == RULES_PATH
