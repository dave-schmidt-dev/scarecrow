"""Concurrency-safety and idempotency tests for scarecrow.speaker_library.

Covers Fable Phase 3 remediation:
  - Task 3.1: ``SpeakerLibrary.commit()`` -- flock-guarded reload -> mutate ->
    save, replacing the racy load-early/save-late pattern.
  - Task 3.2: ``SpeakerLibrary.admit()`` idempotency -- re-labeling the same
    (name, session, embedding) is a no-op, not a duplicate sample.

And Task 24 (Fable Phase 3 follow-up): closing the same last-writer-wins
exposure at three more ``speaker_bootstrap.py`` library-write sites --
``run_calibration``, ``_cmd_prune``, and ``_cmd_rebuild``.

All synthetic embeddings use np.random.default_rng(seed=N) for determinism.
No pyannote or torch imports.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import numpy as np

from scarecrow.speaker_library import (
    DEFAULT_T_HIGH,
    DEFAULT_T_LOW,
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


# ---------------------------------------------------------------------------
# Task 24 -- speaker_bootstrap.py callers: run_calibration / _cmd_prune /
# _cmd_rebuild
# ---------------------------------------------------------------------------


def _write_labeled_session(
    session_dir: Path,
    speaker_name: str,
    *,
    seed: int,
    channel: str = "sys",
    duration_s: float = 10.0,
) -> None:
    """Write minimal diarization + embeddings + provenance sidecars.

    Just enough for :func:`scarecrow.speaker_bootstrap.collect_labeled_samples`
    (and therefore ``_cmd_rebuild``) to pick up one labeled cluster for
    *speaker_name*.

    Args:
        session_dir: Target session directory (must already exist).
        speaker_name: Name assigned to the single cluster.
        seed: Seed for the cluster's synthetic embedding (via :func:`_vec`).
        channel: Audio channel.
        duration_s: Cluster speaking duration in seconds (must clear the
            5s admission gate).
    """
    label = "SPEAKER_00"

    diar_sidecar = {
        "version": 1,
        "channel": channel,
        "segment": 1,
        "model": "pyannote/speaker-diarization-3.1",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": None,
        "segment_elapsed_offset": 0,
        "wall_time_seconds": 1.0,
        "segments": [{"start": 0.0, "end": duration_s, "speaker": label}],
    }
    (session_dir / f"diarization_{channel}.json").write_text(
        json.dumps(diar_sidecar), encoding="utf-8"
    )

    emb_sidecar = {
        "version": 1,
        "channel": channel,
        "segment": 1,
        "embedding_model": EMBEDDING_MODEL_ID,
        "labels": [label],
        "embeddings": [_vec(seed).tolist()],
    }
    (session_dir / f"embeddings_{channel}.json").write_text(
        json.dumps(emb_sidecar), encoding="utf-8"
    )

    prov = {"version": 1, "segments": {"1": {label: speaker_name}}}
    (session_dir / "speakers_segments.json").write_text(
        json.dumps(prov), encoding="utf-8"
    )


def test_prune_concurrent_admit_survives(tmp_path: Path) -> None:
    """A concurrent admit surviving a concurrent prune of a DIFFERENT
    speaker -- ``_cmd_prune`` now mutates via ``commit()`` instead of
    load-early/save-late, so it can no longer clobber it."""
    import scarecrow.speaker_bootstrap as sb

    lib_path = tmp_path / "known_speakers.json"
    seed_lib = SpeakerLibrary.load(lib_path)
    seed_lib.admit("Xavier", _vec(10), _meta("session-x"))
    seed_lib.save()

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    prune_codes: list[int] = []
    admit_results: dict[str, AdmitResult] = {}

    def _run_prune() -> None:
        try:
            barrier.wait(timeout=5)
            original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
            sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
            try:
                prune_codes.append(sb._cmd_prune(["Xavier", "--yes"]))
            finally:
                sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir
        except BaseException as exc:  # surfaced via `errors`
            errors.append(exc)

    def _run_admit() -> None:
        try:
            barrier.wait(timeout=5)
            lib = SpeakerLibrary.load(lib_path)
            admit_results["result"] = lib.commit(
                lambda fresh: fresh.admit("Yolanda", _vec(11), _meta("session-y"))
            )
        except BaseException as exc:
            errors.append(exc)

    t_prune = threading.Thread(target=_run_prune)
    t_admit = threading.Thread(target=_run_admit)
    t_prune.start()
    t_admit.start()
    t_prune.join(timeout=10)
    t_admit.join(timeout=10)

    assert not errors, f"a worker thread raised: {errors}"
    assert prune_codes == [0]
    assert admit_results["result"].ok, admit_results["result"].reason

    final = SpeakerLibrary.load(lib_path)
    assert "Xavier" not in final._speakers, "Xavier should have been pruned"
    yolanda_ids = {s["sample_id"] for s in final._speakers.get("Yolanda", [])}
    assert admit_results["result"].sample_id in yolanda_ids, (
        "the concurrent admission for Yolanda must survive the prune"
    )


def test_calibrate_preserves_concurrent_admit(tmp_path: Path) -> None:
    """A concurrent admit surviving a concurrent ``run_calibration()``
    threshold update -- the thresholds write now goes through ``commit()``
    too, instead of ``set_thresholds()`` + ``save()`` against a stale
    in-memory copy."""
    import scarecrow.speaker_bootstrap as sb

    lib_path = tmp_path / "known_speakers.json"
    SpeakerLibrary.load(lib_path).save()

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    reports: dict[str, object] = {}
    admit_results: dict[str, AdmitResult] = {}

    def _run_calibrate() -> None:
        try:
            barrier.wait(timeout=5)
            lib = SpeakerLibrary.load(lib_path)
            # Empty recordings dir -> compute_calibration falls back to
            # defaults, but run_calibration still commits them -- that's
            # the code path under test, not the calibration math.
            reports["report"] = sb.run_calibration(tmp_path, lib, dry_run=False)
        except BaseException as exc:
            errors.append(exc)

    def _run_admit() -> None:
        try:
            barrier.wait(timeout=5)
            lib = SpeakerLibrary.load(lib_path)
            admit_results["result"] = lib.commit(
                lambda fresh: fresh.admit("Zack", _vec(20), _meta("session-z"))
            )
        except BaseException as exc:
            errors.append(exc)

    t_cal = threading.Thread(target=_run_calibrate)
    t_admit = threading.Thread(target=_run_admit)
    t_cal.start()
    t_admit.start()
    t_cal.join(timeout=10)
    t_admit.join(timeout=10)

    assert not errors, f"a worker thread raised: {errors}"
    assert admit_results["result"].ok, admit_results["result"].reason

    final = SpeakerLibrary.load(lib_path)
    report = reports["report"]
    assert final.thresholds == (report.t_high, report.t_low), (
        "calibrated thresholds must be on disk"
    )
    zack_ids = {s["sample_id"] for s in final._speakers.get("Zack", [])}
    assert admit_results["result"].sample_id in zack_ids, (
        "the concurrent admission for Zack must survive the threshold commit"
    )


def test_rebuild_does_not_lose_concurrent_admit(tmp_path: Path, monkeypatch) -> None:
    """A concurrent admit must survive a concurrent ``_cmd_rebuild`` overwrite.

    Rebuild doesn't reload-and-mutate (unlike ``commit()``) -- it scans
    provenance from scratch and fully overwrites the library file. The fix
    holds the shared ``_library_lock`` across scan -> build -> save so a
    concurrent ``commit()`` can't land in the gap and get discarded.

    ``collect_labeled_embeddings`` is monkeypatched to rendezvous on a
    barrier with the concurrent admitter thread -- by the time both threads
    pass the barrier, rebuild is guaranteed to already hold the flock (it
    acquires the lock before ever calling ``collect_labeled_embeddings``),
    so the admitter's subsequent ``commit()`` genuinely contends for the same
    lock rebuild is still holding, rather than merely running before/after it
    by luck. No sleeps are used.
    """
    import scarecrow.speaker_bootstrap as sb

    session_dir = tmp_path / "2026-02-01_10-00-00"
    session_dir.mkdir()
    _write_labeled_session(session_dir, "Alice", seed=50)

    lib_path = tmp_path / "known_speakers.json"

    barrier = threading.Barrier(2)
    real_collect = sb.calibration_collect.collect_labeled_samples

    def _rendezvousing_collect(recordings_dir: Path, *, exclusion_cache=None):
        result = real_collect(recordings_dir, exclusion_cache=exclusion_cache)
        # rebuild is inside `with _library_lock(...)` by this point --
        # release the admitter thread so its commit() contends for the same
        # lock while rebuild is still holding it.
        barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(
        sb.calibration_collect, "collect_labeled_samples", _rendezvousing_collect
    )

    errors: list[BaseException] = []
    rebuild_codes: list[int] = []
    admit_results: dict[str, AdmitResult] = {}

    def _run_rebuild() -> None:
        try:
            original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
            sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
            try:
                rebuild_codes.append(sb._cmd_rebuild([]))
            finally:
                sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir
        except BaseException as exc:
            errors.append(exc)

    def _run_admit() -> None:
        try:
            barrier.wait(timeout=5)
            lib = SpeakerLibrary.load(lib_path)
            admit_results["result"] = lib.commit(
                lambda fresh: fresh.admit("Bob", _vec(51), _meta("session-bob"))
            )
        except BaseException as exc:
            errors.append(exc)

    t_rebuild = threading.Thread(target=_run_rebuild)
    t_admit = threading.Thread(target=_run_admit)
    t_rebuild.start()
    t_admit.start()
    t_rebuild.join(timeout=10)
    t_admit.join(timeout=10)

    assert not errors, f"a worker thread raised: {errors}"
    assert rebuild_codes == [0]
    assert admit_results["result"].ok, admit_results["result"].reason

    final = SpeakerLibrary.load(lib_path)
    assert "Alice" in final._speakers, "rebuild must still admit Alice from provenance"
    bob_ids = {s["sample_id"] for s in final._speakers.get("Bob", [])}
    assert admit_results["result"].sample_id in bob_ids, (
        "the concurrent admission for Bob must survive the rebuild overwrite"
    )


def test_rebuild_naive_loses_concurrent_admit(tmp_path: Path) -> None:
    """Control: characterizes the exact bug the rebuild lock span fixes.

    A "naive" rebuild -- scan, build a fresh in-memory library, ``save()`` --
    with NO locking around the span. A concurrent ``commit()`` for a
    different speaker lands in the gap between the naive rebuild's (implicit)
    scan and its final unconditional overwrite, and is silently discarded.

    Mirrors ``test_naive_load_mutate_save_loses_a_sample``'s style: a
    deterministic, non-threaded reproduction of the failure mode, so
    ``test_rebuild_does_not_lose_concurrent_admit`` has a contrasting
    baseline proving the lock span actually fixes something.
    """
    lib_path = tmp_path / "known_speakers.json"
    SpeakerLibrary.load(lib_path).save()

    # Naive rebuild builds its replacement library from scratch, unlocked.
    naive_new_library = SpeakerLibrary(
        path=lib_path,
        embedding_model=EMBEDDING_MODEL_ID,
        t_high=DEFAULT_T_HIGH,
        t_low=DEFAULT_T_LOW,
        speakers={},
        model_matches=True,
    )
    naive_new_library.admit("Alice", _vec(50), _meta("session-alice"))

    # A concurrent admit commits properly (reload -> mutate -> save under the
    # flock) in the gap before the naive rebuild's overwrite lands.
    concurrent_lib = SpeakerLibrary.load(lib_path)
    concurrent_result = concurrent_lib.commit(
        lambda fresh: fresh.admit("Bob", _vec(51), _meta("session-bob"))
    )
    assert concurrent_result.ok

    # The naive rebuild's unconditional, unlocked save() clobbers it.
    naive_new_library.save()

    final = SpeakerLibrary.load(lib_path)
    assert "Alice" in final._speakers
    assert "Bob" not in final._speakers, (
        "expected the naive unlocked rebuild to clobber the concurrent "
        "admission -- if this assertion fails, the fixture no longer "
        "reproduces the bug the rebuild lock span was written to fix"
    )
