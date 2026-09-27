"""Calibration report type and same/diff-speaker threshold math."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

# ---------------------------------------------------------------------------
# Calibration — data types and math (D6 / Task 4.2)
# ---------------------------------------------------------------------------


@dataclass
class CalibrationReport:
    """Summary of a calibration run.

    Attributes:
        n_sessions_scanned: Number of session directories inspected.
        n_labeled_clusters: Count of (session, channel, segment, name, embedding)
            tuples collected with a usable (non-zero-norm) embedding.
        same_speaker_pairs: Number of within-name cosine pairs evaluated.
        diff_speaker_pairs: Number of cross-name cosine pairs evaluated.
        same_mean: Mean cosine similarity of same-speaker pairs (L2-normalised).
        same_std: Standard deviation of same-speaker pairs.
        diff_mean: Mean cosine similarity of diff-speaker pairs.
        diff_std: Standard deviation of diff-speaker pairs.
        t_high: Chosen high-confidence threshold.
        t_low: Chosen low-confidence threshold.
        used_defaults: True when no reliable distribution was available and
            the pre-calibration defaults (0.70, 0.55) were retained.
        warnings: Human-readable notes (e.g. single-speaker corpus).
    """

    n_sessions_scanned: int
    n_labeled_clusters: int
    same_speaker_pairs: int
    diff_speaker_pairs: int
    same_mean: float
    same_std: float
    diff_mean: float
    diff_std: float
    t_high: float
    t_low: float
    used_defaults: bool
    warnings: list[str]


#: Default thresholds retained when calibration cannot produce reliable stats.
_DEFAULT_T_HIGH = 0.70
_DEFAULT_T_LOW = 0.55


def compute_calibration(
    labeled: list[tuple[str, str, int, str, np.ndarray]],
    *,
    rng_seed: int = 0,
    max_pairs_per_class: int = 10_000,
) -> CalibrationReport:
    """Compute same/different-speaker cosine distributions and pick thresholds.

    Pair generation:
    - Same-speaker: all within-name pairs, capped to *max_pairs_per_class*.
    - Diff-speaker: cross-name pairs, capped — sampled deterministically via
      ``np.random.default_rng(rng_seed)``.

    Threshold heuristic (intentionally simple and defensive — re-run after
    more labeling to refine):
    - ``t_high = mean(same) - 1*std(same)``, clamped to ``[0.55, 0.95]``.
      Intuition: 1 SD below same-speaker mean catches the bulk of true
      matches while leaving headroom.  Tunable: change the SD multiplier.
    - ``t_low = max(diff_mean + 2*std(diff), 0.45)``, clamped to
      ``[0.40, t_high - 0.05]``.  2 SDs above diff-mean suppresses most
      cross-speaker noise; never above t_high; never below 0.40.
    - If either distribution is empty or t_high <= t_low after clamping:
      keep defaults (0.70, 0.55), set used_defaults=True, append a warning.

    All cosines are computed on L2-normalised vectors (V4).

    Args:
        labeled: List of ``(session, channel, segment, name, embedding)``
            tuples as returned by :func:`collect_labeled_embeddings`.
        rng_seed: Seed for the diff-speaker pair sampler (deterministic).
        max_pairs_per_class: Maximum pair count per distribution
            (protects memory/runtime — 10 k is plenty).

    Returns:
        :class:`CalibrationReport` with distributions, chosen thresholds,
        and any diagnostic warnings.
    """
    warnings_list: list[str] = []

    # Group normalised embeddings by name.
    groups: dict[str, list[np.ndarray]] = {}
    for _, _channel, _seg, name, emb in labeled:
        norm = float(np.linalg.norm(emb))
        # A non-finite norm (NaN/Infinity) must be skipped explicitly --
        # `NaN <= 0.0` is False, so a bare `norm <= 0.0` guard lets a
        # poisoned embedding through, where it then poisons every cosine
        # computed against it (INV-8 root cause).
        if not np.isfinite(norm) or norm <= 0.0:
            continue
        groups.setdefault(name, []).append(emb / norm)

    n_labeled = sum(len(v) for v in groups.values())

    # --- Build same-speaker pairs ---
    same_cosines: list[float] = []
    rng = np.random.default_rng(rng_seed)

    for _name, vecs in groups.items():
        pairs: list[tuple[int, int]] = []
        n = len(vecs)
        for i in range(n):
            for j in range(i + 1, n):
                pairs.append((i, j))
        if len(pairs) > max_pairs_per_class:
            idxs = rng.choice(len(pairs), size=max_pairs_per_class, replace=False)
            pairs = [pairs[int(k)] for k in idxs]
        for i, j in pairs:
            same_cosines.append(float(np.dot(vecs[i], vecs[j])))

    # --- Build diff-speaker pairs ---
    diff_cosines: list[float] = []
    name_list = sorted(groups.keys())
    all_diff_pairs: list[tuple[str, int, str, int]] = []
    for ni, name_a in enumerate(name_list):
        for name_b in name_list[ni + 1 :]:
            for i in range(len(groups[name_a])):
                for j in range(len(groups[name_b])):
                    all_diff_pairs.append((name_a, i, name_b, j))

    if len(all_diff_pairs) > max_pairs_per_class:
        idxs = rng.choice(len(all_diff_pairs), size=max_pairs_per_class, replace=False)
        all_diff_pairs = [all_diff_pairs[int(k)] for k in idxs]

    for name_a, i, name_b, j in all_diff_pairs:
        diff_cosines.append(float(np.dot(groups[name_a][i], groups[name_b][j])))

    n_same = len(same_cosines)
    n_diff = len(diff_cosines)

    same_arr = np.array(same_cosines, dtype=np.float64)
    diff_arr = np.array(diff_cosines, dtype=np.float64)

    same_mean = float(np.mean(same_arr)) if n_same > 0 else 0.0
    same_std = float(np.std(same_arr)) if n_same > 0 else 0.0
    diff_mean = float(np.mean(diff_arr)) if n_diff > 0 else 0.0
    diff_std = float(np.std(diff_arr)) if n_diff > 0 else 0.0

    # --- Threshold computation ---
    use_defaults = False
    t_high = _DEFAULT_T_HIGH
    t_low = _DEFAULT_T_LOW

    if n_same == 0 or n_diff == 0:
        use_defaults = True
        if n_same == 0:
            warnings_list.append(
                "No same-speaker pairs found (single speaker or no embeddings);"
                " retaining default thresholds."
            )
        if n_diff == 0:
            if len(groups) == 1:
                warnings_list.append(
                    "Only one speaker name in corpus; cannot compute"
                    " diff-speaker distribution — retaining default thresholds."
                )
            else:
                warnings_list.append(
                    "No diff-speaker pairs found; retaining default thresholds."
                )
    else:
        # t_high = mean(same) - 1*std(same), clamped to [0.55, 0.95]
        raw_t_high = same_mean - 1.0 * same_std
        t_high = float(np.clip(raw_t_high, 0.55, 0.95))

        # t_low = max(diff_mean + 2*std(diff), 0.45), clamped to [0.40, t_high - 0.05]
        raw_t_low = max(diff_mean + 2.0 * diff_std, 0.45)
        t_low = float(np.clip(raw_t_low, 0.40, t_high - 0.05))

        # INV-8: never return a non-finite threshold. A NaN embedding that
        # slipped past the norm guard above would poison same/diff cosines,
        # then their mean/std, then this clip -- and `NaN <= t_low` is False,
        # so a bare `t_high <= t_low` check alone would not catch it.
        finite = math.isfinite(t_high) and math.isfinite(t_low)
        if not finite or t_high <= t_low:
            use_defaults = True
            bad_t_high, bad_t_low = t_high, t_low
            t_high = _DEFAULT_T_HIGH
            t_low = _DEFAULT_T_LOW
            if not finite:
                warnings_list.append(
                    f"Computed threshold(s) non-finite (t_high={bad_t_high!r},"
                    f" t_low={bad_t_low!r}); retaining default thresholds."
                )
            else:
                warnings_list.append(
                    f"Computed t_high ({bad_t_high:.3f}) <= t_low"
                    f" ({bad_t_low:.3f}) after clamping; retaining default"
                    " thresholds."
                )

    if use_defaults and not warnings_list:
        warnings_list.append("Retaining default thresholds (0.70, 0.55).")

    return CalibrationReport(
        n_sessions_scanned=0,  # filled in by run_calibration
        n_labeled_clusters=n_labeled,
        same_speaker_pairs=n_same,
        diff_speaker_pairs=n_diff,
        same_mean=same_mean,
        same_std=same_std,
        diff_mean=diff_mean,
        diff_std=diff_std,
        t_high=t_high,
        t_low=t_low,
        used_defaults=use_defaults,
        warnings=warnings_list,
    )
