#!/usr/bin/env bash
# Keep HISTORY.md and TASKS.md alive across a checkout into pre-00ead68 history.
#
# THE HOLE. Both files are gitignored (.gitignore:62-63) *and* were tracked
# until 00ead68 (2026-07-07) removed them from the index. Git protects
# untracked files from being clobbered by a checkout; it does not protect
# ignored ones. So `git checkout <a-pre-July-commit>` silently overwrites the
# live files with their months-old committed contents, and returning to main
# deletes them outright -- main has no such paths, so git "cleans up" what it
# believes it created. That is exactly how both files were destroyed on
# 2026-08-14.
#
# WHAT THIS COVERS, AND WHAT IT DOES NOT. Measured 2026-08-22 against throwaway
# repos shaped like this one -- audit doc tracked at an old commit, gitignored
# at HEAD, live content in the worktree -- rather than reasoned about:
#
#   verb                          live file          post-checkout
#   checkout <sha> -- <path>      CLOBBERED          fires (flag 0)
#   restore --source <sha> <path> CLOBBERED          fires (flag 0)
#   checkout --force <sha>        CLOBBERED          fires (flag 1)
#   stash --all                   moved to stash     DOES NOT FIRE
#   stash, stash -u               intact             does not fire
#   clean -f, clean -fd           intact             does not fire
#   restore ., restore -SW .      intact             does not fire
#   checkout -- .                 intact             does not fire
#
# So every verb that overwrites the live file with an old blob does fire this
# hook, INCLUDING `restore --source`, which an earlier version of this comment
# assumed was out of reach. FIRING IS NOT COVERAGE, and reading the table as
# "we are covered" is how the next hole gets missed: the two pathspec forms
# fired all along, and until 2026-08-22 the handler answered them by copying
# the freshly-clobbered file over the good snapshot -- losing the record in
# both places at once, which is strictly worse than the hook not existing.
# What the flag column is for is that the pathspec forms arrive with flag 0
# and every prev-based test in this file is blind at flag 0; see
# cmd_post_checkout.
#
# The one uncovered verb is `git stash --all`: it moves the file into the stash
# without firing post-checkout. That is displacement, not destruction -- `git
# stash pop` brings it back -- so the residual risk is a dropped or cleared
# stash, not a checkout. `clean` with an x in its flags and the hard-reset verb
# are blocked for agents by ~/.claude/hooks/block-destructive.sh (the clean
# pattern matches case-insensitively, so the delete-only-ignored variant is
# covered by the same rule); those two are still owed a human at a terminal.
#
# WHY RESTORE IS NOT ENOUGH ON ITS OWN. These files are gitignored, so they
# are edited between commits by definition; a snapshot taken at pre-commit can
# be hours stale. Restoring it blind would trade today's LOUD failure (the
# files vanish and you notice) for a quiet one (the files are present, subtly
# old, and nothing says so). So restore never destroys what it found: whatever
# was on disk is moved to a timestamped sidecar first, and both paths are
# printed. A stale snapshot then costs a three-way merge, not a loss.
#
# THE FIX THIS IS NOT. The hole exists only because these paths are tracked in
# pre-00ead68 commits. Files at paths never tracked in ANY commit cannot be
# clobbered by checkout, stash, or restore -- no hook, no snapshot, no
# staleness window. Renaming them (say to .audit/) would close this rather
# than mitigate it. That is David's call, not this script's: ~/.claude/CLAUDE.md
# names both paths by name, and scripts/check_repo_policy.py keys on them.
#
# Never fails its caller. A guard that blocks a commit or a checkout because
# it could not write a backup is worse than the risk it manages -- and Codex
# runs under a seatbelt that blocks .git writes, so that WILL happen.

set -uo pipefail

AUDIT_DOCS=(HISTORY.md TASKS.md)

_root() { git rev-parse --show-toplevel 2> /dev/null; }
# Absolute on purpose. `--git-dir` answers `.git` when cwd is the repo root,
# which is where git runs hooks -- so a relative path resolves at the moment it
# is printed and is wrong by the time anyone reads it out of scrollback from
# another directory. These strings are recovery instructions; the whole value
# of "your file is kept at X" is being able to paste X.
_snapdir() {
    local dir
    dir=$(git rev-parse --absolute-git-dir 2> /dev/null) \
        || dir=$(cd "$(git rev-parse --git-dir 2> /dev/null)" && pwd)
    echo "$dir/audit-docs-snapshot"
}

# Is $1 a path in the tree of commit $2? Distinguishes "the live file" from
# "the committed copy checkout just wrote over it".
_tracked_at() {
    [ -n "$2" ] && git ls-tree --name-only "$2" -- "$1" 2> /dev/null | grep -q .
}

# Is the content of $2 byte-identical to some blob ever committed at path $1?
#
# `_tracked_at` answers "does that commit have this path". This answers the
# harder question a PATHSPEC checkout forces. `git checkout <sha> -- <path>`
# does not move HEAD, so prev and new are both today's commit and every test
# that reads the commit graph comes back "nothing happened" -- while the file
# on disk is a blob out of 2026-07. Content is the only witness left.
#
# Measured 2026-08-22 in this repo rather than assumed: the path-limited
# `rev-list --objects` walk returns the same 111 blobs for HISTORY.md as
# resolving `<commit>:<path>` at every commit reachable from `--all`, and takes
# 18ms against 2.9s. History simplification drops no version of these paths.
# The speed is the reason for the form -- this also runs on every pre-commit.
#
# `--reflog` widens the roots past refs, so a checkout sourced from a commit
# that is reachable by SHA alone -- an abandoned branch tip, something only the
# reflog still names -- is seen too. It adds nothing here (111 either way) and
# costs 13ms; it is in because the whole point of this test is being the only
# witness left, and a witness with a reachability blind spot is the shape of
# bug this file keeps producing. The residual gap is a commit reachable by
# neither a ref nor a reflog entry: there the clobber goes undetected, but the
# refresh below is still suppressed, so the outcome is a stale live file and an
# intact snapshot -- recoverable, which is the designed fallback.
#
# `hash-object` without `--path`: measured with `git check-attr -a --`, which
# reports nothing for either path and there is no .gitattributes in the tree.
# Applying a clean filter that does not exist could only add a way for the
# answer to disagree with the bytes actually on disk.
_historical_blob_match() {
    local name="$1" file="$2" want
    want=$(git hash-object -- "$file" 2> /dev/null) || return 1
    [ -n "$want" ] || return 1
    git rev-list --objects --all --reflog -- "$name" 2> /dev/null \
        | awk -v n="$name" -v w="$want" '$1 == w && $2 == n { hit = 1 } END { exit !hit }'
}

# Copy $1 to $2 via a temp in the same directory, then rename. Three agents
# share this checkout: a half-written snapshot read by a concurrent restore is
# a corrupted audit doc, and rename(2) is atomic where cp is not.
_atomic_copy() {
    local tmp
    tmp=$(mktemp "$2.tmp.XXXXXX" 2> /dev/null) || return 1
    if cat "$1" > "$tmp" 2> /dev/null && mv -f "$tmp" "$2" 2> /dev/null; then
        return 0
    fi
    rm -f "$tmp" 2> /dev/null
    return 1
}

# Save the live audit docs. Called from pre-commit because a commit is the
# natural checkpoint, NOT because committing validates them: check_repo_policy
# reads HISTORY.md to scan for bug entries and would pass just as happily on
# the stale July copy. Nothing upstream of here can tell good content from
# clobbered, which is why the tracked-at-HEAD refusal below is the actual
# protection rather than a belt-and-braces extra.
cmd_snapshot() {
    local root snap
    root=$(_root) || return 0
    snap=$(_snapdir)
    mkdir -p "$snap" 2> /dev/null || {
        echo "audit-docs-guard: cannot write $snap; snapshot skipped" >&2
        return 0
    }
    local head name
    head=$(git rev-parse --verify HEAD 2> /dev/null)
    for name in "${AUDIT_DOCS[@]}"; do
        [ -f "$root/$name" ] || continue
        # Refuse to snapshot a file that is tracked at HEAD: on a pre-00ead68
        # commit the on-disk copy IS the clobbered committed one, and saving
        # it would overwrite the good snapshot with the damage.
        if _tracked_at "$name" "$head"; then
            echo "audit-docs-guard: $name is tracked at this commit; snapshot held" >&2
            continue
        fi
        # The same refusal, one step wider. After a pathspec checkout HEAD has
        # not moved, so the test above is false while the file on disk is still
        # a months-old blob -- and this hook would then copy it over the good
        # snapshot, which is precisely the loss the post-checkout arm exists to
        # prevent. Refusing by content closes the window between a clobber and
        # a restore that could not write.
        if _historical_blob_match "$name" "$root/$name"; then
            echo "audit-docs-guard: $name on disk is byte-identical to a commit's" >&2
            echo "  own copy of it, so it is history rather than live content;" >&2
            echo "  snapshot held" >&2
            continue
        fi
        _atomic_copy "$root/$name" "$snap/$name" \
            || echo "audit-docs-guard: could not snapshot $name" >&2
    done
    return 0
}

# Seconds since epoch that $1 was last modified. BSD stat on macOS, GNU
# elsewhere; the fallback is not exercised by the suite, so treat it as
# unproven rather than covered.
_mtime() {
    stat -f %m "$1" 2> /dev/null || stat -c %Y "$1" 2> /dev/null
}

# Warn when the snapshot is much older than the commit we are standing on.
#
# The pre-commit hook writes the snapshot, so in a healthy repo it is only ever
# a few seconds OLDER than the commit it accompanies -- which is why this needs
# a grace window and not a strict inequality. A large gap means the hook stopped
# running, and the way that happens is silent and specific: `pre-commit install`
# replaces .git/hooks/pre-commit, and does NOT manage the post-checkout stage.
# So the snapshot freezes while restore keeps working perfectly, and weeks later
# hands back a month-old file with a confident message. The tracked-at-HEAD
# refusal covers clobbered content; nothing else covers stale content.
_snapshot_age_note() {
    local saved="$1" ref="$2" snap_t commit_t gap days
    snap_t=$(_mtime "$saved") || return 0
    commit_t=$(git log -1 --format=%ct "$ref" 2> /dev/null) || return 0
    [ -n "$snap_t" ] && [ -n "$commit_t" ] || return 0
    gap=$((commit_t - snap_t))
    # 300s absorbs the pre-commit-to-commit gap and any clock skew.
    [ "$gap" -gt 300 ] || return 0
    days=$((gap / 86400))
    echo "  WARNING: this snapshot predates the commit you are on by ${days}d" >&2
    echo "  ${gap}s. pre-commit refreshes it, so a gap this size means that hook" >&2
    echo "  stopped running -- most likely 'pre-commit install' replaced it. The" >&2
    echo "  restore above is that stale. Re-check .git/hooks/pre-commit." >&2
}

# post-checkout <prev-head> <new-head> <is-branch-checkout>
#
# The third argument decides which question is even answerable. It is 1 for a
# whole-tree checkout, where HEAD moved and prev != new describe the move, and
# 0 for a pathspec checkout (`checkout <sha> -- <path>`, `restore --source
# <sha> <path>`), where HEAD did not move and prev == new == the commit we are
# still on. Every prev-based test below is blind in the second case, so it gets
# its own arm rather than falling through to the "nothing happened, refresh"
# one -- see the comment on that branch for what falling through cost.
#
# Per file, on a whole-tree checkout, exactly one of three states holds after
# git has updated the tree:
#
#   tracked at the new HEAD -> we just moved INTO old history. The live file
#       is shadowed by the committed copy. Do not touch the tree (restoring
#       in place makes the return trip fail with "local changes would be
#       overwritten") and do not touch the snapshot, which still holds the
#       real contents. Say so loudly.
#   absent, or byte-identical to the blob at the PREVIOUS head -> we just came
#       back out of old history. Absent means git deleted it; identical to the
#       old blob means it is the clobbered copy carried across. Restore.
#   anything else -> an ordinary branch change with the live file intact.
#       Refresh the snapshot.
cmd_post_checkout() {
    # Defaulting to 0 rather than 1 on purpose. Git always passes three
    # arguments, so this is unreachable through the installed hook -- but the
    # two branches fail in opposite directions, and only one of them is safe to
    # be wrong about. Flag 0 restores and never refreshes; flag 1 can refresh
    # the snapshot from a tree it cannot vouch for. A default that guesses
    # "whole-tree" would reintroduce this file's own bug through the one path
    # nothing tests.
    local prev="${1:-}" new="${2:-}" branch_flag="${3:-0}"
    local root snap
    root=$(_root) || return 0
    snap=$(_snapdir)
    local name live saved
    for name in "${AUDIT_DOCS[@]}"; do
        live="$root/$name"
        saved="$snap/$name"
        if _tracked_at "$name" "$new"; then
            echo "audit-docs-guard: this commit tracks $name, so the live file is" >&2
            echo "  shadowed by the committed copy. Your real $name is safe at" >&2
            echo "  $saved and will come back when you return to main." >&2
            continue
        fi
        local clobbered=0
        if [ "$branch_flag" = "0" ]; then
            # A pathspec checkout. HEAD did not move, so `prev` is the commit
            # we are still standing on and the blob-at-prev test below is
            # structurally blind: it asks "did the file survive the move" of a
            # move that never happened. Ask the content instead.
            if _historical_blob_match "$name" "$live"; then
                clobbered=1
            elif [ ! -e "$live" ] && [ -f "$saved" ]; then
                # A pathspec checkout cannot delete a path, so an absent file
                # here was already gone. Restoring it is still right, but only
                # when a snapshot proves it existed at the last commit --
                # otherwise every such checkout in a repo that simply has no
                # HISTORY.md would report a loss that did not happen.
                clobbered=1
            fi
        elif [ ! -e "$live" ]; then
            clobbered=1
        elif [ -n "$prev" ] && _tracked_at "$name" "$prev" \
            && git cat-file -p "$prev:$name" 2> /dev/null | cmp -s - "$live"; then
            clobbered=1
        fi
        if [ "$clobbered" -eq 0 ]; then
            # Refresh only after a whole-tree checkout. A file checkout is not
            # a moment at which the working tree can be trusted -- overwriting
            # named paths with old content is the verb's entire job, and this
            # hook is told neither which paths were named nor which source
            # commit they came from. Refreshing here is exactly how the guard
            # destroyed the record it protects: the pathspec form fired the
            # hook, no test above could see the clobber, and the stale blob was
            # copied over the good snapshot, losing it in both places at once.
            if [ "$branch_flag" != "0" ] && [ -f "$live" ]; then
                _atomic_copy "$live" "$saved" 2> /dev/null
            fi
            continue
        fi
        if [ ! -f "$saved" ]; then
            echo "audit-docs-guard: $name was lost by this checkout and there is no" >&2
            echo "  snapshot to restore. Recover it from a pre-00ead68 commit." >&2
            continue
        fi
        # Preserve first, always. The snapshot can be stale, and a silent
        # restore over real work is the failure mode this whole file exists to
        # avoid re-creating in a quieter form.
        local stamp kept
        stamp="${SCARECROW_GUARD_STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}"
        kept="$snap/$name.found-at-checkout.$stamp"
        if [ -e "$live" ]; then
            _atomic_copy "$live" "$kept" || kept=""
        else
            kept=""
        fi
        if _atomic_copy "$saved" "$live"; then
            echo "audit-docs-guard: restored $name from $saved" >&2
            echo "  The snapshot is only as fresh as the last commit -- diff it" >&2
            echo "  against your notes before trusting it." >&2
            [ -n "$kept" ] && echo "  What was on disk is kept at $kept" >&2
            _snapshot_age_note "$saved" "$new"
        else
            echo "audit-docs-guard: could not restore $name from $saved" >&2
        fi
    done
    return 0
}

# Wire .git/hooks/post-checkout to this script.
#
# .git/hooks/ is not version-controlled, so a script sitting in scripts/ is
# inert until something points at it -- and "the guard exists in the repo" is
# exactly the kind of claim that reads as protection while protecting nothing.
# The hook body is a two-line shim so that edits here take effect without
# reinstalling.
#
# Refuses to overwrite a hook it did not write. pre-commit and pre-push in this
# repo are hand-written and carry warnings against exactly that.
cmd_install() {
    local root hook
    root=$(_root) || { echo "audit-docs-guard: not a git repo" >&2; return 1; }
    local gitdir
    gitdir=$(dirname "$(_snapdir)")
    hook="$gitdir/hooks/post-checkout"
    if [ -e "$hook" ] && ! grep -q 'audit_docs_guard.sh' "$hook" 2> /dev/null; then
        echo "audit-docs-guard: $hook exists and is not ours; not overwriting." >&2
        echo "  Add this line to it by hand:" >&2
        echo '    "$(git rev-parse --show-toplevel)"/scripts/audit_docs_guard.sh post-checkout "$@"' >&2
        return 1
    fi
    mkdir -p "$(dirname "$hook")" || return 1
    cat > "$hook" <<'HOOK'
#!/usr/bin/env bash
# Installed by scripts/audit_docs_guard.sh install -- edit that, not this.
exec "$(git rev-parse --show-toplevel)"/scripts/audit_docs_guard.sh post-checkout "$@"
HOOK
    chmod +x "$hook" || return 1
    echo "audit-docs-guard: installed $hook" >&2
    return 0
}

case "${1:-}" in
    snapshot) cmd_snapshot ;;
    install) cmd_install ;;
    post-checkout) shift; cmd_post_checkout "$@" ;;
    *)
        echo "usage: audit_docs_guard.sh {snapshot|install|post-checkout <prev> <new> <flag>}" >&2
        exit 2
        ;;
esac
