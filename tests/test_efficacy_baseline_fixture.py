"""Hermetic checks for the checked-in synthetic replay fixtures."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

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
ENRICHMENT_DIR = PROJECT_ROOT / "scripts" / "fixtures" / "aec-corpus-enrichment"
PROVENANCE_PATH = PROJECT_ROOT / "scripts" / "fixtures" / "audio-provenance.json"

EXPECTED_LABELS = {
    "synthetic-silence-steady.wav": EXPECTED_SILENCE,
    "synthetic-speech-neutral.wav": EXPECTED_SPEECH,
    "synthetic-silence-pulsed.wav": EXPECTED_SILENCE,
}


def test_fixture_resolves_synthetic_label_mapping() -> None:
    """The production loader resolves exactly the synthetic base corpus."""
    assert FIXTURE_DIR.is_dir()
    assert (FIXTURE_DIR / LABELS_FILENAME).is_file()
    assert load_labeled_clips(FIXTURE_DIR) == EXPECTED_LABELS
    check_corpus_schema(EXPECTED_LABELS)


def test_enrichment_resolves_synthetic_label_mapping() -> None:
    """The enrichment labels resolve to five synthetic clips."""
    resolved = load_labeled_clips(ENRICHMENT_DIR)
    assert resolved == {
        "synthetic-enrichment-silence-steady-gain.wav": EXPECTED_SILENCE,
        "synthetic-enrichment-silence-pulsed-segment.wav": EXPECTED_SILENCE,
        "synthetic-enrichment-speech-quiet.wav": EXPECTED_SPEECH,
        "synthetic-enrichment-speech-segment.wav": EXPECTED_SPEECH,
        "synthetic-enrichment-speech-quieter.wav": EXPECTED_SPEECH,
    }
    check_corpus_schema(resolved)


def test_fixture_audio_is_mono_16k_and_nonempty() -> None:
    for filename in EXPECTED_LABELS:
        path = FIXTURE_DIR / filename
        assert path.is_file() and path.stat().st_size > 44
        header = path.read_bytes()[:44]
        assert header[:4] == b"RIFF"
        assert int.from_bytes(header[22:24], "little") == 1
        assert int.from_bytes(header[24:28], "little") == 16_000
        assert int.from_bytes(header[34:36], "little") == 16


def test_synthetic_provenance_covers_every_checked_in_wav() -> None:
    manifest = json.loads(PROVENANCE_PATH.read_text())
    entries = manifest["files"]
    wav_paths = {
        path.relative_to(PROJECT_ROOT).as_posix()
        for path in (PROJECT_ROOT / "scripts" / "fixtures").rglob("*.wav")
    }
    assert wav_paths == {path for path in entries if path.endswith(".wav")}
    for relative_path, entry in entries.items():
        assert entry["kind"] == "synthetic"
        assert (
            entry["sha256"]
            == hashlib.sha256((PROJECT_ROOT / relative_path).read_bytes()).hexdigest()
        )


def test_fixture_provenance_rejects_private_origin_claims() -> None:
    """Fixture source records cannot claim a private harvest origin."""
    manifest_text = PROVENANCE_PATH.read_text().lower()
    fixture_text = "\n".join(
        path.read_text(errors="replace")
        for path in (PROJECT_ROOT / "scripts" / "fixtures").rglob("*.md")
    ).lower()
    forbidden = (
        ".logs/",
        "real-" + "hardware",
        "hardware-" + "captured",
        "recorded baseline",
    )
    assert not any(token in manifest_text for token in forbidden)
    assert not any(token in fixture_text for token in forbidden)
