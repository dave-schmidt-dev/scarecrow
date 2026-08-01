"""Unit tests for the Task A0.3 pinned reproducibility fixture.

Hermetic: no STT model load, no daemon, no CoreAudio. Verifies the checked-in
``scripts/fixtures/aec-corpus/`` fixture (a byte-identical copy of 3 clips
from the gitignored ``.logs/aec-corpus/`` harvest -- see
``FIXTURE_CORPUS_DIR``'s docstring in
``scripts/efficacy_hallucination_corpus.py`` and this fixture's own
``README.md``) is present, well-formed, and resolves to the expected 3-clip
label mapping via the SAME loader (``load_labeled_clips``) and schema check
(``check_corpus_schema``) the real daemon-backed runs use -- so a corrupted
or incomplete fixture commit is caught by the hermetic gate, not discovered
only when someone runs the opt-in daemon script.

Does NOT re-run mode (a)/(b) against the fixture (that needs the resident
speech daemon and is opt-in by design -- see this module's own docstring's
"opt-in, real-daemon-call script" framing). The actual two-run reproduction
gate and recorded baseline numbers live in
``scripts/fixtures/aec-corpus/README.md``, produced by manually running
``scripts/efficacy_hallucination_corpus.py --corpus-dir
scripts/fixtures/aec-corpus`` against the fixture.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Mirror the import mechanism from tests/test_efficacy_corpus_schema.py.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from efficacy_hallucination_corpus import (  # noqa: E402
    EXPECTED_SILENCE,
    EXPECTED_SPEECH,
    FIXTURE_CORPUS_DIR,
    LABELS_FILENAME,
    check_corpus_schema,
    load_labeled_clips,
)

FIXTURE_DIR = PROJECT_ROOT / FIXTURE_CORPUS_DIR

EXPECTED_LABELS = {
    "aec-corpus-20260731T164023.wav": EXPECTED_SILENCE,
    "aec-corpus-20260731T164309.wav": EXPECTED_SPEECH,
    "aec-corpus-20260731T164411.wav": EXPECTED_SILENCE,
}


def test_fixture_directory_exists() -> None:
    assert FIXTURE_DIR.is_dir(), (
        f"{FIXTURE_DIR} is missing -- Task A0.3's checked-in reproducibility "
        "fixture should be committed alongside scripts/efficacy_hallucination_corpus.py"
    )


def test_fixture_labels_file_exists() -> None:
    assert (FIXTURE_DIR / LABELS_FILENAME).is_file()


def test_fixture_clip_files_exist() -> None:
    for filename in EXPECTED_LABELS:
        clip_path = FIXTURE_DIR / filename
        assert clip_path.is_file(), f"expected fixture clip missing: {clip_path}"
        assert clip_path.stat().st_size > 0, f"fixture clip is empty: {clip_path}"


def test_fixture_resolves_expected_label_mapping() -> None:
    """The real loader (not a hand-parsed JSON read) must resolve exactly
    the 3 expected clips -- catches a stale/incomplete commit (e.g. a clip
    file present but not in ``labels.json``, or vice versa) the same way
    the daemon-backed run would encounter it.
    """
    resolved = load_labeled_clips(FIXTURE_DIR)
    assert resolved == EXPECTED_LABELS


def test_fixture_label_split_matches_documented_baseline() -> None:
    """2 EXPECTED_SILENCE + 1 EXPECTED_SPEECH, per the fixture's README and
    the Cluster 2 plan doc's evidence base (Section 2)."""
    resolved = load_labeled_clips(FIXTURE_DIR)
    silence = [f for f, label in resolved.items() if label == EXPECTED_SILENCE]
    speech = [f for f, label in resolved.items() if label == EXPECTED_SPEECH]
    assert len(silence) == 2
    assert len(speech) == 1


def test_fixture_passes_schema_check() -> None:
    """The fixture must clear the same degenerate-corpus guard a real run
    hits before any daemon call -- both labels represented, non-empty."""
    resolved = load_labeled_clips(FIXTURE_DIR)
    check_corpus_schema(resolved)  # must not raise


def test_fixture_omits_the_known_empty_source_clip() -> None:
    """The source harvest's 44-byte empty near-only run
    (aec-corpus-20260731T164151.wav, AEC never started that session) is
    intentionally NOT part of the fixture -- assert it never crept in."""
    assert not (FIXTURE_DIR / "aec-corpus-20260731T164151.wav").exists()
