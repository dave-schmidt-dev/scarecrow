"""Tests for `scripts/audit_docs_guard.sh` -- the audit-doc checkout guard.

WHY THERE IS NO END-TO-END CHECKOUT TEST HERE, AND WHY ADDING ONE WOULD BE A
REGRESSION. The guard exists because a `git checkout` into pre-`00ead68`
history destroys the gitignored `HISTORY.md`/`TASKS.md` (git shields untracked
files from a checkout, not ignored ones). The obvious test is to drive that
cycle in a throwaway repo -- but `~/.claude/settings.json` denies `git
checkout`, `switch`, `stash`, `restore`, `clean` and `reset --hard` to agents,
precisely because of that loss. Putting the denied verb inside a subprocess so
it runs on every push, unattended, in a checkout three agents share, is
routing around the guard rather than testing it. Do not "fix" this file by
adding it back.

What replaces it is blob identity. The state a checkout leaves behind is "the
worktree path now holds the blob from that commit's tree", so these tests
write `git cat-file -p <old>:HISTORY.md` -- the same bytes checkout extracts
-- to the same path. The state under test is not a model of the post-checkout
state; it is those bytes. The single unobserved link is "checkout writes the
blob to the worktree path", which is git's defining behaviour rather than a
contingent fact this repo could break.

Every fixture is built with read-only-to-the-worktree plumbing (`init`, `add`,
`commit`, `rm --cached`, `ls-tree`, `cat-file`) inside `tmp_path`, and
`_run` asserts its cwd is under `tmp_path` before invoking anything.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
GUARD = REPO / "scripts" / "audit_docs_guard.sh"
STAMP = "20260101T000000Z"

LIVE_HISTORY = "# HISTORY\n\nlive content written after the last commit\n"
LIVE_TASKS = "# TASKS\n\nlive queue\n"
OLD_HISTORY = "# HISTORY\n\nthe july version, months stale\n"
OLD_TASKS = "# TASKS\n\nthe july queue\n"


def _assert_disposable(cwd: Path) -> None:
    """Refuse to run anything outside a throwaway fixture.

    Stated as "not the real repo" rather than as a tmp-path prefix: the prefix
    is platform-dependent (macOS hands pytest `/private/var/folders/...`, not
    `/tmp`) and a test guard that has to be widened per platform gets widened
    until it stops guarding. A guard test that ever ran against the real
    checkout would be reproducing the incident it exists to prevent.
    """
    resolved = cwd.resolve()
    assert resolved != REPO and REPO not in resolved.parents, resolved


def _git(cwd: Path, *args: str) -> str:
    _assert_disposable(cwd)
    out = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    _assert_disposable(cwd)
    return subprocess.run(
        [str(GUARD), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "SCARECROW_GUARD_STAMP": STAMP},
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo shaped like scarecrow's: audit docs tracked, then ignored.

    Commit `old` tracks both files (pre-`00ead68`); `HEAD` removes them from
    the index and gitignores them (post-`00ead68`). That is the whole
    precondition for the bug -- an ignored path that a reachable commit still
    tracks.
    """
    root = tmp_path / "fixture"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (root / "HISTORY.md").write_text(OLD_HISTORY)
    (root / "TASKS.md").write_text(OLD_TASKS)
    (root / "keep.txt").write_text("unrelated\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "old: audit docs tracked")
    _git(root, "rm", "-q", "--cached", "HISTORY.md", "TASKS.md")
    (root / ".gitignore").write_text("HISTORY.md\nTASKS.md\n")
    _git(root, "add", ".gitignore")
    _git(root, "commit", "-qm", "00ead68-equivalent: untrack and ignore")
    (root / "HISTORY.md").write_text(LIVE_HISTORY)
    (root / "TASKS.md").write_text(LIVE_TASKS)
    return root


def _old(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD~1")


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _snap(repo: Path) -> Path:
    return repo / ".git" / "audit-docs-snapshot"


def _write_blob_to_worktree(repo: Path, commit: str, name: str) -> None:
    """Put the committed blob at the worktree path -- what checkout does.

    Read out of the object store rather than retyped, so the bytes under test
    are the bytes git would have written, not a plausible-looking stand-in.
    """
    blob = subprocess.run(
        ["git", "cat-file", "-p", f"{commit}:{name}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    (repo / name).write_text(blob)


def test_snapshot_saves_the_live_audit_docs(repo: Path) -> None:
    result = _run(repo, "snapshot")

    assert result.returncode == 0
    assert (_snap(repo) / "HISTORY.md").read_text() == LIVE_HISTORY
    assert (_snap(repo) / "TASKS.md").read_text() == LIVE_TASKS


def test_snapshot_refuses_to_save_the_clobbered_copy(repo: Path) -> None:
    # A commit while sitting on pre-00ead68 history. The on-disk file IS the
    # months-old committed one; saving it would overwrite the good snapshot
    # with the damage, and the next return to main would "restore" the loss.
    _run(repo, "snapshot")
    old = _old(repo)
    _write_blob_to_worktree(repo, old, "HISTORY.md")
    _git(repo, "reset", "-q", "--soft", old)

    result = _run(repo, "snapshot")

    assert (_snap(repo) / "HISTORY.md").read_text() == LIVE_HISTORY
    assert "snapshot held" in result.stderr


def test_moving_into_old_history_holds_the_snapshot_and_says_so(repo: Path) -> None:
    _run(repo, "snapshot")
    old = _old(repo)
    head = _head(repo)
    # Exactly what `git checkout <old>` leaves behind.
    _write_blob_to_worktree(repo, old, "HISTORY.md")
    _write_blob_to_worktree(repo, old, "TASKS.md")

    result = _run(repo, "post-checkout", head, old, "1")

    # The tree is left alone on purpose: restoring in place would make the
    # return trip abort with "local changes would be overwritten".
    assert (repo / "HISTORY.md").read_text() == OLD_HISTORY
    assert (_snap(repo) / "HISTORY.md").read_text() == LIVE_HISTORY
    assert "shadowed by the committed copy" in result.stderr
    assert "is safe at" in result.stderr


def test_returning_to_main_restores_a_deleted_audit_doc(repo: Path) -> None:
    _run(repo, "snapshot")
    old = _old(repo)
    head = _head(repo)
    # Returning to a commit with no such path: git removes what it wrote.
    (repo / "HISTORY.md").unlink()
    (repo / "TASKS.md").unlink()

    result = _run(repo, "post-checkout", old, head, "1")

    assert (repo / "HISTORY.md").read_text() == LIVE_HISTORY
    assert (repo / "TASKS.md").read_text() == LIVE_TASKS
    assert "restored HISTORY.md" in result.stderr


def test_returning_to_main_replaces_a_clobbered_copy_carried_across(
    repo: Path,
) -> None:
    # The other return shape: the stale committed content survives the
    # checkout instead of being deleted. Byte-identical to the blob at the
    # commit we came from is what identifies it as not-the-user's-work.
    _run(repo, "snapshot")
    old = _old(repo)
    head = _head(repo)
    _write_blob_to_worktree(repo, old, "HISTORY.md")

    result = _run(repo, "post-checkout", old, head, "1")

    assert (repo / "HISTORY.md").read_text() == LIVE_HISTORY
    assert "restored HISTORY.md" in result.stderr


def test_restore_keeps_what_it_found_instead_of_discarding_it(repo: Path) -> None:
    # The snapshot is only as fresh as the last commit, and these files are
    # gitignored so they are edited between commits by definition. A restore
    # that overwrote newer work would swap today's loud failure (the file is
    # gone, you notice) for a quiet one (the file is there and subtly old).
    _run(repo, "snapshot")
    old = _old(repo)
    head = _head(repo)
    newer = LIVE_HISTORY + "\nan edit made after the snapshot\n"
    (repo / "HISTORY.md").write_text(newer)
    _write_blob_to_worktree(repo, old, "TASKS.md")

    result = _run(repo, "post-checkout", old, head, "1")

    kept = _snap(repo) / f"TASKS.md.found-at-checkout.{STAMP}"
    assert kept.read_text() == OLD_TASKS
    assert str(kept) in result.stderr
    # Both paths are named, so recovering is a diff rather than a hunt.
    assert str(_snap(repo) / "TASKS.md") in result.stderr
    assert "only as fresh as the last commit" in result.stderr
    # The genuinely-newer HISTORY.md was not a clobber and must be untouched.
    assert (repo / "HISTORY.md").read_text() == newer


def test_an_ordinary_branch_change_refreshes_rather_than_restores(repo: Path) -> None:
    _run(repo, "snapshot")
    head = _head(repo)
    newer = LIVE_HISTORY + "\nwritten since the snapshot\n"
    (repo / "HISTORY.md").write_text(newer)

    result = _run(repo, "post-checkout", head, head, "1")

    assert (repo / "HISTORY.md").read_text() == newer
    # The refresh is what keeps the snapshot from going stale between commits.
    assert (_snap(repo) / "HISTORY.md").read_text() == newer
    assert "restored" not in result.stderr


def test_a_loss_with_no_snapshot_is_reported_not_swallowed(repo: Path) -> None:
    old = _old(repo)
    head = _head(repo)
    (repo / "HISTORY.md").unlink()

    result = _run(repo, "post-checkout", old, head, "1")

    assert result.returncode == 0
    assert "no" in result.stderr and "snapshot to restore" in result.stderr
    assert "pre-00ead68" in result.stderr


def test_the_guard_never_fails_its_caller(repo: Path) -> None:
    # A guard that aborts a commit or a checkout because it could not write a
    # backup is worse than the risk it manages. Codex runs under a seatbelt
    # that blocks .git writes, so this path is reached in practice.
    #
    # The unwritable directory has to be .git itself, not the snapshot dir:
    # `mkdir -p` on an existing directory succeeds whatever its mode, so
    # chmodding the snapshot dir leaves the failure branch unreached and the
    # test passes without ever testing anything. Read the resolutions in this
    # file's git history before changing what gets chmodded.
    old, head = _old(repo), _head(repo)
    gitdir = repo / ".git"
    gitdir.chmod(0o500)
    try:
        snapshot = _run(repo, "snapshot")
        checkout = _run(repo, "post-checkout", old, head, "1")
    finally:
        gitdir.chmod(0o700)

    assert snapshot.returncode == 0
    assert checkout.returncode == 0
    # Returning 0 is not the same as staying silent about it -- a backup that
    # is not happening has to be visible or the guard is decorative.
    assert "snapshot skipped" in snapshot.stderr


def test_install_writes_a_hook_that_delegates_to_this_script(repo: Path) -> None:
    result = _run(repo, "install")

    hook = repo / ".git" / "hooks" / "post-checkout"
    assert result.returncode == 0
    assert hook.stat().st_mode & 0o111, "hook must be executable to run at all"
    body = hook.read_text()
    assert "audit_docs_guard.sh post-checkout" in body
    # Resolved at run time, so editing the script does not need a reinstall.
    assert "git rev-parse --show-toplevel" in body
    # `"$@"` and not `"$1" "$2"`. The third argument is what separates a
    # pathspec checkout from a whole-tree one, and a shim that drops it leaves
    # every flag-0 branch in this script unreachable in production while the
    # tests -- which pass the flag explicitly -- stay green. The substring
    # above matches both shims, so it cannot tell them apart.
    assert '"$@"' in body


def test_install_refuses_to_overwrite_a_hook_it_did_not_write(repo: Path) -> None:
    # pre-commit and pre-push in this repo are hand-written and carry warnings
    # against exactly this. Silently replacing someone's hook to install a
    # guard would be the same class of damage.
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    existing = hooks / "post-checkout"
    existing.write_text("#!/bin/sh\necho someone elses hook\n")

    result = _run(repo, "install")

    assert result.returncode != 0
    assert existing.read_text() == "#!/bin/sh\necho someone elses hook\n"
    assert "not ours" in result.stderr


def test_a_stale_snapshot_says_so_when_it_is_restored(repo: Path) -> None:
    # `pre-commit install` replaces .git/hooks/pre-commit and does NOT manage
    # the post-checkout stage, so the snapshot can freeze while restore keeps
    # working perfectly -- handing back a month-old file with a confident
    # message. The tracked-at-HEAD refusal covers clobbered content; this is
    # the only thing that covers stale content.
    _run(repo, "snapshot")
    saved = _snap(repo) / "HISTORY.md"
    # The extra hour is load-bearing, so do not "simplify" it back to a round
    # 30 days. The guard floors `(commit_t - snap_t) / 86400`, and this fixture
    # commits BEFORE it snapshots, so seeding exactly 30*86400 back from the
    # snapshot's mtime leaves a real gap of `30 days - (however long setup
    # took)`. One second of scheduling delay floors that to 29 and the assertion
    # below fails. Seeded on the boundary this passes only when two subprocess
    # calls land inside the same whole second -- reliably true on an idle
    # machine and reliably false when the box is busy, which made it fail pushes
    # at random. The hour puts it clear of the boundary without changing which
    # branch of the guard is exercised or what the assertion checks.
    month_ago = saved.stat().st_mtime - (30 * 86400 + 3600)
    os.utime(saved, (month_ago, month_ago))
    (repo / "HISTORY.md").unlink()

    result = _run(repo, "post-checkout", _old(repo), _head(repo), "1")

    assert (repo / "HISTORY.md").read_text() == LIVE_HISTORY
    assert "predates the commit you are on by 30d" in result.stderr
    assert "pre-commit" in result.stderr


def test_a_fresh_snapshot_does_not_cry_stale(repo: Path) -> None:
    # The snapshot is written by pre-commit, so in a healthy repo it is always
    # a few seconds OLDER than the commit it accompanies. A strict inequality
    # here would fire on every checkout in every repo, and a warning that is
    # always on is worse than no warning -- it trains the reader past the one
    # occasion it matters.
    _run(repo, "snapshot")
    (repo / "HISTORY.md").unlink()

    result = _run(repo, "post-checkout", _old(repo), _head(repo), "1")

    assert "restored HISTORY.md" in result.stderr
    assert "predates" not in result.stderr


def test_a_pathspec_checkout_restores_instead_of_saving_the_clobbered_file(
    repo: Path,
) -> None:
    """The shape that destroyed the record in both places at once.

    `git checkout <old> -- HISTORY.md` fires post-checkout with flag 0 and
    prev == new == the commit we never left, so every prev-based test in the
    guard reads "nothing happened" while the file on disk is the July blob.
    Before 2026-08-22 the guard answered that by refreshing the snapshot from
    it -- clobbering the one copy that still held the live record. Measured, not
    modelled: `git_hook_fires.sh` recorded flag 0 for both pathspec forms.
    """
    _run(repo, "snapshot")
    head = _head(repo)
    _write_blob_to_worktree(repo, _old(repo), "HISTORY.md")

    result = _run(repo, "post-checkout", head, head, "0")

    assert (repo / "HISTORY.md").read_text() == LIVE_HISTORY
    assert (_snap(repo) / "HISTORY.md").read_text() == LIVE_HISTORY
    # Non-destructive even here: the stale blob is kept, not dropped.
    kept = _snap(repo) / f"HISTORY.md.found-at-checkout.{STAMP}"
    assert kept.read_text() == OLD_HISTORY
    assert "restored HISTORY.md" in result.stderr


def test_a_pathspec_checkout_of_another_path_leaves_the_audit_docs_alone(
    repo: Path,
) -> None:
    """`git checkout <old> -- keep.txt` must be a no-op for the audit docs.

    The guard is told which commit and which paths were named by neither
    argument, so it has to decide from content alone -- and the failure mode of
    getting that wrong is the quiet one: a live file newer than the snapshot,
    silently replaced by the snapshot, or a snapshot silently refreshed from a
    tree that a checkout has just been let loose on.
    """
    _run(repo, "snapshot")
    head = _head(repo)
    newer = LIVE_HISTORY + "\nwritten since the snapshot\n"
    (repo / "HISTORY.md").write_text(newer)
    _write_blob_to_worktree(repo, _old(repo), "keep.txt")

    result = _run(repo, "post-checkout", head, head, "0")

    assert (repo / "HISTORY.md").read_text() == newer
    # And NOT refreshed: pre-commit keeps the snapshot fresh, so declining here
    # costs nothing, while trusting a tree mid-checkout is what cost the record.
    assert (_snap(repo) / "HISTORY.md").read_text() == LIVE_HISTORY
    assert "restored" not in result.stderr


def test_snapshot_refuses_a_file_that_is_a_commits_own_copy_of_it(
    repo: Path,
) -> None:
    """Decline-to-refresh in post-checkout is not enough on its own.

    Three agents share this checkout, so between a pathspec clobber the guard
    could not restore (an unwritable .git, say) and the next `git commit`, there
    is a seconds-wide window in which pre-commit would save the clobbered file
    over the good snapshot. The tracked-at-HEAD refusal cannot see it: HEAD did
    not move, so HEAD still does not track the path. Only content can.
    """
    _run(repo, "snapshot")
    _write_blob_to_worktree(repo, _old(repo), "HISTORY.md")

    result = _run(repo, "snapshot")

    assert (_snap(repo) / "HISTORY.md").read_text() == LIVE_HISTORY
    assert "history rather than live content" in result.stderr


def test_a_missing_branch_flag_is_treated_as_the_untrustworthy_case(
    repo: Path,
) -> None:
    """The default has to fail towards "do not refresh", not towards refresh.

    Git always passes three arguments, so nothing reaches this through the
    installed hook -- which is exactly why it is worth pinning. The two
    defaults fail in opposite directions: flag 0 restores and never refreshes,
    flag 1 can save a tree it cannot vouch for over the snapshot. Guessing
    "whole-tree" would put this file's own bug back through the one path that
    otherwise has no test.
    """
    _run(repo, "snapshot")
    head = _head(repo)
    newer = LIVE_HISTORY + "\nwritten since the snapshot\n"
    (repo / "HISTORY.md").write_text(newer)

    result = _run(repo, "post-checkout", head, head)

    assert (repo / "HISTORY.md").read_text() == newer
    assert (_snap(repo) / "HISTORY.md").read_text() == LIVE_HISTORY
    assert "restored" not in result.stderr
