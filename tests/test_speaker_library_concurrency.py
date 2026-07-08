"""Concurrency-safety and idempotency tests for scarecrow.speaker_library.

Covers Fable Phase 3 remediation:
  - Task 3.1: ``SpeakerLibrary.commit()`` -- flock-guarded reload -> mutate ->
    save, replacing the racy load-early/save-late pattern.
  - Task 3.2: ``SpeakerLibrary.admit()`` idempotency -- re-labeling the same
    (name, session, embedding) is a no-op, not a duplicate sample.

All synthetic embeddings use np.random.default_rng(seed=N) for determinism.
No pyannote or torch imports.
"""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np

from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    AdmitResult,
    SampleMeta,
    SpeakerLibrary,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _vec(seed: int) -> np.ndarray:
    """Return a random unit-norm 256-dim float64 vector."""
    v = np.random.default_rng(seed=seed).standard_normal(EMBEDDING_DIM)
    v = v.astype(np.float64)
    return v / np.linalg.norm(v)


def _meta(session: str) -> SampleMeta:
    return SampleMeta(
        session=session,
        date="2026-07-08",
        duration_s=12.0,
        similarity_at_admission=None,
        embedding_model=EMBEDDING_MODEL_ID,
    )


# ---------------------------------------------------------------------------
# Task 3.1 -- concurrency safety (commit())
# ---------------------------------------------------------------------------


def test_naive_load_mutate_save_loses_a_sample(tmp_path: Path) -> None:
    """Characterizes the exact bug ``commit()`` fixes.

    Two callers each do the OLD pattern -- ``load()`` early, mutate the
    in-memory copy, ``save()`` late -- against the SAME starting snapshot.
    The second ``save()`` clobbers the first admission because it was never
    told about it.

    Production callers no longer use this pattern (see Task 3.1 caller
    refactors); this test exists purely to pin the failure mode so the
    regression is documented and so ``test_concurrent_commit_*`` below has a
    contrasting baseline to prove it actually fixes something.
    """
    lib_path = tmp_path / "known_speakers.json"
    SpeakerLibrary.load(lib_path).save()  # materialize an empty library file

    # Both "callers" load the same stale snapshot before either mutates --
    # e.g. both started a long interactive review before either admitted.
    committer_a = SpeakerLibrary.load(lib_path)
    committer_b = SpeakerLibrary.load(lib_path)

    result_a = committer_a.admit("Alice", _vec(1), _meta("session-a"))
    assert result_a.ok
    committer_a.save()

    result_b = committer_b.admit("Alice", _vec(2), _meta("session-b"))
    assert result_b.ok
    committer_b.save()  # last writer wins -- clobbers committer_a's sample

    final = SpeakerLibrary.load(lib_path)
    sample_ids = {s["sample_id"] for s in final._speakers.get("Alice", [])}

    assert sample_ids == {result_b.sample_id}, (
        "expected the naive load-mutate-save pattern to lose committer_a's "
        f"sample (got {sample_ids!r}) -- if this assertion fails, the "
        "fixture no longer reproduces the bug commit() was written to fix"
    )
    assert result_a.sample_id not in sample_ids


def test_concurrent_commit_both_admissions_survive(tmp_path: Path) -> None:
    """Two threads race a ``commit()`` call each, admitting DIFFERENT
    samples, starting from the same stale in-memory snapshot. Both must
    survive on disk -- ``commit()`` reloads current on-disk state under the
    flock instead of trusting either caller's stale copy.

    Threads (not subprocesses) are sufficient: ``fcntl.flock`` serializes
    across file descriptors even within a single process, and each thread
    opens its own fd inside ``commit()``.
    """
    lib_path = tmp_path / "known_speakers.json"
    SpeakerLibrary.load(lib_path).save()

    # Both instances are loaded from the same (empty) snapshot up front,
    # simulating "loaded before a long interactive review" staleness.
    committer_a = SpeakerLibrary.load(lib_path)
    committer_b = SpeakerLibrary.load(lib_path)

    barrier = threading.Barrier(2)
    results: dict[str, AdmitResult] = {}
    errors: list[BaseException] = []

    def _run(committer: SpeakerLibrary, key: str, seed: int, session: str) -> None:
        try:
            barrier.wait(timeout=5)  # release both threads together

            def _op(fresh: SpeakerLibrary) -> AdmitResult:
                return fresh.admit("Alice", _vec(seed), _meta(session))

            results[key] = committer.commit(_op)
        except BaseException as exc:  # surfaced to the test thread via `errors`
            errors.append(exc)

    t_a = threading.Thread(target=_run, args=(committer_a, "a", 1, "session-a"))
    t_b = threading.Thread(target=_run, args=(committer_b, "b", 2, "session-b"))
    t_a.start()
    t_b.start()
    t_a.join(timeout=10)
    t_b.join(timeout=10)

    assert not errors, f"commit() raised in a worker thread: {errors}"
    assert results["a"].ok, results["a"].reason
    assert results["b"].ok, results["b"].reason

    final = SpeakerLibrary.load(lib_path)
    sample_ids = {s["sample_id"] for s in final._speakers.get("Alice", [])}

    assert results["a"].sample_id in sample_ids
    assert results["b"].sample_id in sample_ids
    assert len(sample_ids) == 2, (
        "both concurrent admissions must survive -- got "
        f"{len(sample_ids)} sample(s) on disk"
    )


def test_commit_lock_not_held_across_operation_exception(tmp_path: Path) -> None:
    """If `operation` raises, the lock must still be released (no deadlock
    on a subsequent commit) and the on-disk file must be untouched."""
    lib_path = tmp_path / "known_speakers.json"
    SpeakerLibrary.load(lib_path).save()
    lib = SpeakerLibrary.load(lib_path)

    class _BoomError(Exception):
        pass

    def _failing_op(fresh: SpeakerLibrary) -> None:
        fresh.admit("Alice", _vec(3), _meta("session-c"))
        raise _BoomError("simulated failure mid-operation")

    try:
        lib.commit(_failing_op)
    except _BoomError:
        pass
    else:
        raise AssertionError("expected _BoomError to propagate")

    # Lock must be free -- a follow-up commit should succeed immediately.
    def _op(fresh: SpeakerLibrary) -> AdmitResult:
        return fresh.admit("Bob", _vec(4), _meta("session-d"))

    result = lib.commit(_op)
    assert result.ok

    final = SpeakerLibrary.load(lib_path)
    assert "Alice" not in final._speakers, (
        "the failed operation's admission must not have been saved"
    )
    assert "Bob" in final._speakers


# ---------------------------------------------------------------------------
# Task 3.2 -- idempotent admit()
# ---------------------------------------------------------------------------


def test_admit_relabel_is_idempotent(tmp_path: Path) -> None:
    """Admitting the same (name, session, embedding) twice is a no-op the
    second time: no growth, no eviction, and it's reported as a duplicate,
    not an error."""
    lib_path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(lib_path)

    v = _vec(42)
    meta = _meta("session-relabel")

    first = lib.admit("Bob", v, meta)
    assert first.ok
    assert first.reason == "ok"
    assert len(lib._speakers["Bob"]) == 1

    second = lib.admit("Bob", v, meta)
    assert second.ok is False, (
        "duplicate admit must not be reported as a fresh acceptance"
    )
    assert second.reason == "duplicate"
    assert second.evicted_sample_id is None
    assert second.sample_id == first.sample_id
    assert len(lib._speakers["Bob"]) == 1, "re-label must not grow the sample list"


def test_admit_relabel_idempotent_across_commit(tmp_path: Path) -> None:
    """The idempotency guarantee holds through commit() too -- e.g. a user
    re-confirming the same cluster across two separate review passes must
    not grow the on-disk sample list or trigger eviction."""
    lib_path = tmp_path / "known_speakers.json"
    SpeakerLibrary.load(lib_path).save()
    lib = SpeakerLibrary.load(lib_path)

    v = _vec(7)
    meta = _meta("session-x")

    def _op(fresh: SpeakerLibrary) -> AdmitResult:
        return fresh.admit("Carol", v, meta)

    first = lib.commit(_op)
    assert first.ok
    assert first.reason == "ok"

    second = lib.commit(_op)
    assert second.ok is False
    assert second.reason == "duplicate"
    assert second.evicted_sample_id is None

    final = SpeakerLibrary.load(lib_path)
    assert len(final._speakers["Carol"]) == 1
