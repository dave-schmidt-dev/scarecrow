"""
Threshold calibration: collect_labeled_embeddings, compute_calibration, and the
calibrate command.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from scarecrow.diarizer import _SEG_OVERRIDES_FILENAME
from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
    CalibrationReport,
    collect_labeled_embeddings,
    compute_calibration,
)
from scarecrow.speaker_library import SpeakerLibrary
from tests._speaker_bootstrap_support import _write_label_fixture

# ---------------------------------------------------------------------------
# Synthetic vector helpers for calibration tests
# ---------------------------------------------------------------------------


def _make_speaker_vecs(
    centroid: np.ndarray,
    n: int,
    noise_scale: float,
    rng: np.random.Generator,
) -> list[np.ndarray]:
    """Return *n* vectors clustered near *centroid* with Gaussian noise."""
    vecs = []
    for _ in range(n):
        v = centroid + rng.standard_normal(centroid.shape) * noise_scale
        # Keep non-zero norm
        if float(np.linalg.norm(v)) <= 0.0:
            v = centroid.copy()
        vecs.append(v)
    return vecs


def _labeled_from_groups(
    groups: dict[str, list[np.ndarray]],
) -> list[tuple[str, str, int, str, np.ndarray]]:
    """Convert name→vecs dict to the labeled tuple format."""
    result = []
    for name, vecs in groups.items():
        for i, v in enumerate(vecs):
            result.append((f"session_{name}_{i}", "sys", 1, name, v))
    return result


# ---------------------------------------------------------------------------
# TestCalibration — 13 required cases
# ---------------------------------------------------------------------------


class TestCalibration:
    """Calibration math + CLI tests (Task 4.2)."""

    # ------------------------------------------------------------------ #
    # 1. Happy path — clearly-separated distributions → sane thresholds   #
    # ------------------------------------------------------------------ #

    def test_happy_path_sane_thresholds(self) -> None:
        """Two speakers with clearly separated embeddings → t_high and t_low
        within expected bands; used_defaults=False."""
        rng = np.random.default_rng(seed=1)
        dim = 256

        # Same-speaker: cosine ~0.85 (close cluster)
        c_alice = rng.standard_normal(dim)
        c_alice /= np.linalg.norm(c_alice)
        alice_vecs = _make_speaker_vecs(c_alice, n=10, noise_scale=0.05, rng=rng)

        # Diff-speaker: orthogonal centroid
        c_bob = rng.standard_normal(dim)
        c_bob -= c_bob.dot(c_alice) * c_alice  # project out alice component
        c_bob /= np.linalg.norm(c_bob)
        bob_vecs = _make_speaker_vecs(c_bob, n=10, noise_scale=0.05, rng=rng)

        labeled = _labeled_from_groups({"Alice": alice_vecs, "Bob": bob_vecs})
        report = compute_calibration(labeled, rng_seed=42)

        assert not report.used_defaults
        assert report.same_speaker_pairs > 0
        assert report.diff_speaker_pairs > 0
        # t_high should be a meaningful high-end value (above 0.55)
        assert report.t_high >= 0.55
        assert report.t_high <= 0.95
        # t_low must be below t_high
        assert report.t_low < report.t_high
        assert report.t_low >= 0.40
        # Same-speaker mean should be considerably higher than diff-speaker mean
        assert report.same_mean > report.diff_mean

    # ------------------------------------------------------------------ #
    # 2. Single-speaker corpus → diff_speaker_pairs=0 → defaults kept     #
    # ------------------------------------------------------------------ #

    def test_single_speaker_corpus_uses_defaults(self) -> None:
        """Only one speaker name → no diff pairs → used_defaults=True, warning."""
        rng = np.random.default_rng(seed=2)
        dim = 256
        c = rng.standard_normal(dim)
        c /= np.linalg.norm(c)
        vecs = _make_speaker_vecs(c, n=6, noise_scale=0.05, rng=rng)
        labeled = _labeled_from_groups({"Alice": vecs})

        report = compute_calibration(labeled)

        assert report.used_defaults is True
        assert report.diff_speaker_pairs == 0
        assert report.t_high == pytest.approx(0.70)
        assert report.t_low == pytest.approx(0.55)
        assert len(report.warnings) >= 1
        assert any(
            "one speaker" in w.lower() or "diff" in w.lower() for w in report.warnings
        )

    # ------------------------------------------------------------------ #
    # 3. Empty labeled input → defaults kept, warning                     #
    # ------------------------------------------------------------------ #

    def test_empty_labeled_input_uses_defaults(self) -> None:
        """Zero labeled clusters → used_defaults=True, warning, zero pair counts."""
        report = compute_calibration([])

        assert report.used_defaults is True
        assert report.n_labeled_clusters == 0
        assert report.same_speaker_pairs == 0
        assert report.diff_speaker_pairs == 0
        assert report.t_high == pytest.approx(0.70)
        assert report.t_low == pytest.approx(0.55)
        assert len(report.warnings) >= 1

    # ------------------------------------------------------------------ #
    # 4. Deterministic via rng_seed                                        #
    # ------------------------------------------------------------------ #

    def test_deterministic_via_rng_seed(self) -> None:
        """Same input + same seed → identical report on two runs."""
        rng = np.random.default_rng(seed=4)
        dim = 256
        c_a = rng.standard_normal(dim)
        c_a /= np.linalg.norm(c_a)
        c_b = rng.standard_normal(dim)
        c_b /= np.linalg.norm(c_b)
        vecs_a = _make_speaker_vecs(c_a, n=8, noise_scale=0.05, rng=rng)
        vecs_b = _make_speaker_vecs(c_b, n=8, noise_scale=0.05, rng=rng)
        labeled = _labeled_from_groups({"A": vecs_a, "B": vecs_b})

        r1 = compute_calibration(labeled, rng_seed=99)
        r2 = compute_calibration(labeled, rng_seed=99)

        assert r1.t_high == pytest.approx(r2.t_high)
        assert r1.t_low == pytest.approx(r2.t_low)
        assert r1.same_speaker_pairs == r2.same_speaker_pairs
        assert r1.diff_speaker_pairs == r2.diff_speaker_pairs
        assert r1.same_mean == pytest.approx(r2.same_mean)
        assert r1.diff_mean == pytest.approx(r2.diff_mean)

    # ------------------------------------------------------------------ #
    # 5. Clamp lower bound — t_low forced to 0.40                         #
    # ------------------------------------------------------------------ #

    def test_clamp_t_low_lower_bound(self) -> None:
        """When diff distribution is near-zero, raw t_low < 0.40 → clamped."""
        rng = np.random.default_rng(seed=5)
        dim = 256
        # Same-speaker: very tight cluster (high mean same ~0.98)
        c_a = np.zeros(dim)
        c_a[0] = 1.0
        vecs_a = _make_speaker_vecs(c_a, n=8, noise_scale=0.005, rng=rng)

        # Diff-speaker: low mean and very high std so diff_mean + 2*std < 0.40
        c_b = np.zeros(dim)
        c_b[1] = 1.0
        # Use tiny noise so diff cosines stay near 0
        vecs_b = _make_speaker_vecs(c_b, n=8, noise_scale=0.005, rng=rng)

        labeled = _labeled_from_groups({"A": vecs_a, "B": vecs_b})
        report = compute_calibration(labeled)

        # Raw t_low = diff_mean + 2*std_diff would be well below 0.40.
        # After max(x, 0.45) floor then clamp to [0.40, t_high - 0.05].
        assert report.t_low >= 0.40, f"t_low {report.t_low:.4f} below minimum 0.40"
        assert report.t_low <= report.t_high - 0.04  # must be below t_high

    # ------------------------------------------------------------------ #
    # 6. Clamp upper bound — t_high capped to 0.95                        #
    # ------------------------------------------------------------------ #

    def test_clamp_t_high_upper_bound(self) -> None:
        """When same distribution is very tight, raw t_high > 0.95 → clamped."""
        rng = np.random.default_rng(seed=6)
        dim = 256
        # Same-speaker: almost identical vectors (mean cosine ~0.9995, std tiny)
        c_a = np.zeros(dim)
        c_a[0] = 1.0
        # Nearly identical: noise_scale = 1e-6 makes cosine ≈ 1.0, std ≈ 0
        vecs_a = _make_speaker_vecs(c_a, n=6, noise_scale=1e-6, rng=rng)

        # Diff-speaker: orthogonal
        c_b = np.zeros(dim)
        c_b[1] = 1.0
        vecs_b = _make_speaker_vecs(c_b, n=6, noise_scale=1e-6, rng=rng)

        labeled = _labeled_from_groups({"A": vecs_a, "B": vecs_b})
        report = compute_calibration(labeled)

        assert report.t_high <= 0.95, f"t_high {report.t_high:.4f} exceeds maximum 0.95"
        assert not report.used_defaults

    # ------------------------------------------------------------------ #
    # 7. collect_labeled_embeddings — minimal fixture                     #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_basic(self, tmp_path: Path) -> None:
        """Fixture with speakers_segments.json + embeddings sidecar → returns tuple."""
        session_dir = tmp_path / "2026-01-01_10-00-00"
        session_dir.mkdir()

        # Write embeddings sidecar
        emb_vec = [0.1] * 256
        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [emb_vec],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        # Write provenance sidecar
        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert len(labeled) == 1
        session_name, channel, seg, name, emb = labeled[0]
        assert session_name == "2026-01-01_10-00-00"
        assert channel == "sys"
        assert seg == 1
        assert name == "Alice"
        assert emb.shape == (256,)
        assert float(np.linalg.norm(emb)) > 0.0

    def test_collect_labeled_embeddings_skips_mid_migration(
        self, tmp_path: Path
    ) -> None:
        """A recording mid-migration is skipped; the others are still read."""
        for name in ("2026-01-01_10-00-00", "2026-01-02_10-00-00"):
            session_dir = tmp_path / name
            session_dir.mkdir()
            (session_dir / "embeddings_sys.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "channel": "sys",
                        "segment": 1,
                        "embedding_model": _CURRENT_MODEL,
                        "labels": ["SPEAKER_00"],
                        "embeddings": [[0.1] * 256],
                    }
                ),
                encoding="utf-8",
            )
            (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
                json.dumps({"version": 1, "segments": {"1": {"SPEAKER_00": "Al"}}}),
                encoding="utf-8",
            )
        (tmp_path / "2026-01-01_10-00-00" / ".scarecrow.moving").mkdir()

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert [sample[0] for sample in labeled] == ["2026-01-02_10-00-00"]

    # ------------------------------------------------------------------ #
    # 8. collect_labeled_embeddings — skips zero-norm rows                #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_skips_zero_norm(self, tmp_path: Path) -> None:
        """Zero-norm embedding row is skipped; non-zero row on same sidecar kept."""
        session_dir = tmp_path / "2026-01-02_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00", "SPEAKER_01"],
            "embeddings": [[0.0] * 256, [0.2] * 256],  # first is zero-norm
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        labeled, _ = collect_labeled_embeddings(tmp_path)

        names = [t[3] for t in labeled]
        assert "Bob" in names
        assert "Alice" not in names  # zero-norm skipped

    # ------------------------------------------------------------------ #
    # 9. collect_labeled_embeddings — fallback to flat speakers.json      #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_flat_fallback(self, tmp_path: Path) -> None:
        """No speakers_segments.json → falls back to speakers.json (segment 1)."""
        session_dir = tmp_path / "2026-01-03_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [[0.3] * 256],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        flat = {"version": 1, "mappings": {"SPEAKER_00": "Carol"}}
        (session_dir / "speakers.json").write_text(json.dumps(flat), encoding="utf-8")
        # Intentionally NO speakers_segments.json

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert len(labeled) == 1
        assert labeled[0][3] == "Carol"

    # ------------------------------------------------------------------ #
    # 9b. collect_labeled_embeddings — malformed non-dict segments value  #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_non_dict_segments_tolerated(
        self, tmp_path: Path
    ) -> None:
        """speakers_segments.json with a non-dict ``segments`` value must not
        crash collect_labeled_embeddings — the session is skipped instead."""
        session_dir = tmp_path / "2026-01-05_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [[0.4] * 256],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        # "segments" is a list, not a dict — malformed provenance.
        prov = {"version": 1, "segments": ["Dave"]}
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert labeled == []

    # ------------------------------------------------------------------ #
    # 9c. collect_labeled_embeddings — malformed non-dict flat mappings   #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_non_dict_flat_mappings_tolerated(
        self, tmp_path: Path
    ) -> None:
        """speakers.json with a non-empty non-dict ``mappings`` value must not
        crash collect_labeled_embeddings — the session is skipped instead.

        A non-empty list is required here: an empty-list fixture would pass
        trivially (falsy → seg_decisions stays {}) without ever reaching the
        ``.items()`` call this guards.
        """
        session_dir = tmp_path / "2026-01-06_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [[0.5] * 256],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        # "mappings" is a non-empty list, not a dict — malformed but truthy,
        # so it survives the `if mappings else {}` check and reaches the
        # later unguarded .items() call.
        flat = {"version": 1, "mappings": ["Dave"]}
        (session_dir / "speakers.json").write_text(json.dumps(flat), encoding="utf-8")
        # Intentionally NO speakers_segments.json — forces the flat fallback.

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert labeled == []

    # ------------------------------------------------------------------ #
    # 10. _cmd_calibrate end-to-end with --dry-run                        #
    # ------------------------------------------------------------------ #

    def test_cmd_calibrate_dry_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--dry-run: report printed, library thresholds NOT modified, exits 0."""
        import scarecrow.speaker_bootstrap as sb

        # Build a minimal labeled fixture in tmp_path
        session_dir = tmp_path / "2026-01-04_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
            emb_duration_s=10.0,
        )
        # Write provenance sidecar
        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        library_path = SpeakerLibrary.default_path(tmp_path)
        lib = SpeakerLibrary.load(library_path)
        lib.save()

        original_t_high, original_t_low = lib.thresholds

        # Monkeypatch config to use tmp_path as recordings dir
        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            exit_code = sb._cmd_calibrate(["--dry-run"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert exit_code == 0

        # Library on disk unchanged
        lib2 = SpeakerLibrary.load(library_path)
        assert lib2.thresholds == (original_t_high, original_t_low)

        captured = capsys.readouterr()
        assert "calibration report" in captured.out.lower()
        assert "dry-run" in captured.out.lower()

    # ------------------------------------------------------------------ #
    # 11. _cmd_calibrate writes thresholds without --dry-run              #
    # ------------------------------------------------------------------ #

    def test_cmd_calibrate_writes_thresholds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Without --dry-run: thresholds updated in library.json after call."""
        import scarecrow.speaker_bootstrap as sb

        # Build a two-speaker fixture so calibration can compute real thresholds
        rng = np.random.default_rng(seed=11)
        dim = 256
        c_a = rng.standard_normal(dim)
        c_a /= np.linalg.norm(c_a)
        c_b = rng.standard_normal(dim)
        c_b -= c_b.dot(c_a) * c_a
        c_b /= np.linalg.norm(c_b)
        vecs_a = _make_speaker_vecs(c_a, n=5, noise_scale=0.05, rng=rng)
        vecs_b = _make_speaker_vecs(c_b, n=5, noise_scale=0.05, rng=rng)

        session_dir = tmp_path / "2026-01-05_10-00-00"
        session_dir.mkdir()

        # Write embeddings for two speakers
        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00", "SPEAKER_01"],
            "embeddings": [vecs_a[0].tolist(), vecs_b[0].tolist()],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )
        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        library_path = SpeakerLibrary.default_path(tmp_path)
        lib = SpeakerLibrary.load(library_path)
        lib.save()

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            exit_code = sb._cmd_calibrate([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert exit_code == 0

        lib2 = SpeakerLibrary.load(library_path)
        captured = capsys.readouterr()
        assert "library thresholds updated" in captured.out.lower()
        # Thresholds should be written (non-trivially — check they're in the JSON)
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert "thresholds" in data
        assert "T_high" in data["thresholds"]
        assert "T_low" in data["thresholds"]
        _ = lib2  # used for type checking

    # ------------------------------------------------------------------ #
    # 12. _cmd_calibrate refuses on model mismatch                        #
    # ------------------------------------------------------------------ #

    def test_cmd_calibrate_refuses_model_mismatch(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Library with mismatched model → exit 1, library unchanged."""
        import scarecrow.speaker_bootstrap as sb

        library_path = SpeakerLibrary.default_path(tmp_path)
        # Write a library with a different model ID
        mismatched_data = {
            "version": 1,
            "embedding_model": "some/old-model-not-current",
            "thresholds": {"T_high": 0.70, "T_low": 0.55},
            "speakers": {},
        }
        library_path.write_text(json.dumps(mismatched_data), encoding="utf-8")

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            exit_code = sb._cmd_calibrate([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert exit_code == 1
        # Library on disk unchanged
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert data["thresholds"]["T_high"] == pytest.approx(0.70)
        assert data["thresholds"]["T_low"] == pytest.approx(0.55)
        assert data["embedding_model"] == "some/old-model-not-current"

    # ------------------------------------------------------------------ #
    # 13. label --no-calibrate skips calibration call                     #
    # ------------------------------------------------------------------ #

    def test_label_no_calibrate_skips_calibration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--no-calibrate flag: run_calibration is NOT called after labeling."""
        import scarecrow.speaker_bootstrap as sb

        calibration_calls: list[bool] = []

        def _fake_run_calibration(*args, **kwargs) -> CalibrationReport:
            calibration_calls.append(True)
            return compute_calibration([])

        monkeypatch.setattr(sb.calibration, "run_calibration", _fake_run_calibration)

        session_dir = tmp_path / "2026-01-06_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
        )

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            sb._cmd_label(["--no-calibrate", str(session_dir)])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        # Proof: calibration helper never invoked
        assert calibration_calls == [], (
            "run_calibration must not be called when --no-calibrate is passed"
        )

    # ------------------------------------------------------------------ #
    # 14. INV-8 (Bug 2, CR-6) — one non-finite embedding is skipped, does #
    #     NOT force defaults; remaining valid pairs still calibrate       #
    # ------------------------------------------------------------------ #

    def test_skips_non_finite_embedding_keeps_valid_thresholds(self) -> None:
        """A single non-finite embedding among otherwise-valid same/diff
        pairs is skipped -- it must not poison the remaining distributions
        or force ``used_defaults`` (CR-6: skipping one bad vector is not
        the same as having no usable data)."""
        rng = np.random.default_rng(seed=42)
        dim = 256

        c_alice = rng.standard_normal(dim)
        c_alice /= np.linalg.norm(c_alice)
        alice_vecs = _make_speaker_vecs(c_alice, n=10, noise_scale=0.05, rng=rng)

        c_bob = rng.standard_normal(dim)
        c_bob -= c_bob.dot(c_alice) * c_alice
        c_bob /= np.linalg.norm(c_bob)
        bob_vecs = _make_speaker_vecs(c_bob, n=10, noise_scale=0.05, rng=rng)

        clean_labeled = _labeled_from_groups({"Alice": alice_vecs, "Bob": bob_vecs})
        baseline = compute_calibration(clean_labeled, rng_seed=42)
        # Sanity precondition on our fixture: it must be well-separated
        # enough to produce non-default thresholds in the first place,
        # otherwise this test can't distinguish "skipped" from "defaulted".
        assert not baseline.used_defaults

        # Poison with BOTH a NaN and an Infinity component -- INV-8 covers
        # NaN *and* Infinity, and both must be skipped before grouping.
        nan_vec = np.array(c_alice, dtype=np.float64, copy=True)
        nan_vec[3] = float("nan")
        inf_vec = np.array(c_alice, dtype=np.float64, copy=True)
        inf_vec[7] = float("inf")
        poisoned_labeled = [
            *clean_labeled,
            ("session_poison_nan", "sys", 1, "Alice", nan_vec),
            ("session_poison_inf", "sys", 1, "Alice", inf_vec),
        ]

        report = compute_calibration(poisoned_labeled, rng_seed=42)

        # The poisoned vector must be dropped before grouping, so it
        # contributes zero pairs -- the report is bit-for-bit identical to
        # the clean baseline, proving it was SKIPPED rather than merely
        # tolerated (a poisoned vector that slipped through would change
        # same_mean/same_std and therefore t_high/t_low).
        assert report.n_labeled_clusters == baseline.n_labeled_clusters
        assert report.same_speaker_pairs == baseline.same_speaker_pairs
        assert report.diff_speaker_pairs == baseline.diff_speaker_pairs
        assert report.used_defaults is False
        assert math.isfinite(report.t_high)
        assert math.isfinite(report.t_low)
        assert report.t_high == pytest.approx(baseline.t_high)
        assert report.t_low == pytest.approx(baseline.t_low)
        assert report.t_high != pytest.approx(0.70) or report.t_low != pytest.approx(
            0.55
        )

    # ------------------------------------------------------------------ #
    # 15. INV-8 (Bug 2) — genuinely degenerate distribution (every        #
    #     embedding for one speaker is non-finite) falls to FINITE        #
    #     defaults rather than propagating NaN thresholds                 #
    # ------------------------------------------------------------------ #

    def test_all_embeddings_for_one_speaker_non_finite_falls_to_finite_defaults(
        self,
    ) -> None:
        """When every embedding for one speaker is non-finite, that speaker's
        group ends up empty (zero diff-speaker pairs) -- calibration must
        correctly fall back to used_defaults=True with FINITE default
        thresholds, not silently return NaN thresholds.

        Complements the sibling "skip" test above: that test proves ONE bad
        vector among many good ones must NOT force defaults; this test
        proves that when there really is no usable diff-speaker data, the
        fallback thresholds are still (0.70, 0.55), not NaN.
        """
        rng = np.random.default_rng(seed=43)
        dim = 256

        c_alice = rng.standard_normal(dim)
        c_alice /= np.linalg.norm(c_alice)
        alice_vecs = _make_speaker_vecs(c_alice, n=6, noise_scale=0.05, rng=rng)

        labeled = _labeled_from_groups({"Alice": alice_vecs})

        # Every "Bob" embedding is poisoned -- the Bob group must end up
        # empty after the finiteness skip, leaving zero diff-speaker pairs.
        for i in range(6):
            bad = np.full(dim, np.nan, dtype=np.float64)
            labeled.append((f"session_bob_{i}", "sys", 1, "Bob", bad))

        report = compute_calibration(labeled, rng_seed=43)

        assert report.n_labeled_clusters == 6  # only Alice's finite vectors counted
        assert report.diff_speaker_pairs == 0
        assert report.used_defaults is True
        assert math.isfinite(report.t_high)
        assert math.isfinite(report.t_low)
        assert report.t_high == pytest.approx(0.70)
        assert report.t_low == pytest.approx(0.55)
