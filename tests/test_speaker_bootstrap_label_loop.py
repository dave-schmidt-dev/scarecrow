"""The label_session interactive labeling loop."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from scarecrow.diarizer import _SEG_OVERRIDES_FILENAME
from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
    label_session,
)
from scarecrow.speaker_library import SpeakerLibrary
from tests._speaker_bootstrap_support import (
    _CapturedOutput,
    _flat_overrides,
    _make_library,
    _provenance,
    _ScriptedInput,
    _write_label_fixture,
)

# ---------------------------------------------------------------------------
# TestLabelLoop — 11 required cases
# ---------------------------------------------------------------------------


class TestLabelLoop:
    """Unit tests for label_session interactive loop (Task 4.1)."""

    # ------------------------------------------------------------------ #
    # 1. Accept suggestion — mic_speaker prefilled → Enter → admission    #
    # ------------------------------------------------------------------ #

    def test_accept_suggestion_mic_prefill(self, tmp_path: Path) -> None:
        """mic_speaker prefilled → user hits Enter → admission succeeds;
        both speakers.json and speakers_segments.json written."""
        session_dir = tmp_path / "2026-01-01_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="mic",
            labels_per_seg=[["SPEAKER_00"]],
            mic_speaker="Dave",
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["y", ""])  # batch-accept Y, then no manual pairs
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.flat_speakers_json == {"SPEAKER_00": "Dave"}
        assert result.segments_provenance == {"1": {"SPEAKER_00": "Dave"}}
        assert len(result.admitted_samples) == 1
        assert result.conflict_warnings == []
        prov = _provenance(session_dir)
        assert prov["version"] == 1
        assert prov["segments"]["1"]["SPEAKER_00"] == "Dave"
        assert _flat_overrides(session_dir) == {"SPEAKER_00": "Dave"}

    # ------------------------------------------------------------------ #
    # 2. Correct via typed name                                            #
    # ------------------------------------------------------------------ #

    def test_correct_via_typed_name(self, tmp_path: Path) -> None:
        """Suggestion present but user types a different name → typed wins."""
        session_dir = tmp_path / "2026-01-02_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="mic",
            labels_per_seg=[["SPEAKER_00"]],
            mic_speaker="Dave",
        )
        lib = _make_library(tmp_path)
        # Decline batch-accept, then type a different name
        inp = _ScriptedInput(["n", "Alice"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.flat_speakers_json == {"SPEAKER_00": "Alice"}
        assert result.segments_provenance["1"]["SPEAKER_00"] == "Alice"
        assert len(result.admitted_samples) == 1

    # ------------------------------------------------------------------ #
    # 3. Skip cluster                                                      #
    # ------------------------------------------------------------------ #

    def test_skip_cluster(self, tmp_path: Path) -> None:
        """'s' → no label, no admit, cluster recorded in skipped_clusters."""
        session_dir = tmp_path / "2026-01-03_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
        )
        lib = _make_library(tmp_path)
        # No batch-eligible suggestions; skip manually
        inp = _ScriptedInput(["s"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.skipped_clusters == [(1, "SPEAKER_00")]
        assert result.admitted_samples == []
        assert result.flat_speakers_json == {}
        # Provenance sidecar still written (empty decisions)
        prov = _provenance(session_dir)
        assert prov["version"] == 1
        assert prov["segments"] == {}

    # ------------------------------------------------------------------ #
    # 4. Play invoked → play_fn called with correct args                  #
    # ------------------------------------------------------------------ #

    def test_auto_play_on_cluster_entry(self, tmp_path: Path) -> None:
        """Snippet auto-plays once per cluster without the user typing 'p'."""
        session_dir = tmp_path / "2026-01-04_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=12.0,
        )
        (session_dir / "audio_sys.wav").touch()

        play_calls: list[tuple] = []

        def _stub_play(path: Path, start: float, duration: float) -> None:
            play_calls.append((path, start, duration))

        lib = _make_library(tmp_path)
        # User just types the name — no 'p' — auto-play must still fire.
        inp = _ScriptedInput(["Mira"])
        out = _CapturedOutput()

        result = label_session(
            session_dir, lib, input_fn=inp, output_fn=out, play_fn=_stub_play
        )

        assert len(play_calls) == 1, "auto-play did not fire"
        _, start, dur = play_calls[0]
        assert start == pytest.approx(0.0)
        assert dur == pytest.approx(12.0)
        assert result.flat_speakers_json == {"SPEAKER_00": "Mira"}

    def test_explicit_p_replays_snippet(self, tmp_path: Path) -> None:
        """'p' at the prompt replays the snippet after the auto-play already ran."""
        session_dir = tmp_path / "2026-01-04b_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=12.0,
        )
        (session_dir / "audio_sys.wav").touch()

        play_calls: list[tuple] = []

        def _stub_play(path: Path, start: float, duration: float) -> None:
            play_calls.append((path, start, duration))

        lib = _make_library(tmp_path)
        # Auto-play fires once; user presses 'p' to replay; then types name.
        inp = _ScriptedInput(["p", "Mira"])
        out = _CapturedOutput()

        label_session(session_dir, lib, input_fn=inp, output_fn=out, play_fn=_stub_play)

        assert len(play_calls) == 2, "expected auto-play + explicit replay"

    # ------------------------------------------------------------------ #
    # 5. EOF mid-loop → partial results saved gracefully                  #
    # ------------------------------------------------------------------ #

    def test_eof_mid_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """EOFError mid-loop → partial results saved; function returns."""
        session_dir = tmp_path / "2026-01-05_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)
        # Answer first cluster (SPEAKER_00), then EOF before SPEAKER_01
        # No batch-eligible → goes straight to per-cluster loop
        inp = _ScriptedInput(["Mira"])  # Only one answer; second raises EOFError
        out = _CapturedOutput()

        # commit() (Task 3.1) reloads a fresh instance before saving, so the
        # patch must be class-level to observe the save that actually runs.
        save_called: list[bool] = []
        monkeypatch.setattr(
            SpeakerLibrary, "save", lambda self: save_called.append(True)
        )

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # First cluster labeled, second never reached
        assert result.segments_provenance.get("1", {}).get("SPEAKER_00") == "Mira"
        assert "SPEAKER_01" not in result.segments_provenance.get("1", {})
        # Provenance sidecar was written despite incomplete labeling
        assert (session_dir / _SEG_OVERRIDES_FILENAME).exists()
        # library.save() must be called even on partial/EOF exit
        assert save_called, "library.save() was not called on EOF exit"

    # ------------------------------------------------------------------ #
    # 5b. Quit records current cluster as skipped                         #
    # ------------------------------------------------------------------ #

    def test_quit_records_current_cluster_as_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """User types 'q' on first cluster → that cluster in skipped_clusters;
        speakers_segments.json written; library.save() called."""
        session_dir = tmp_path / "2026-01-05b_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)
        # Quit immediately on first cluster (SPEAKER_00)
        inp = _ScriptedInput(["q"])
        out = _CapturedOutput()

        # commit() (Task 3.1) reloads a fresh instance before saving, so the
        # patch must be class-level to observe the save that actually runs.
        save_called: list[bool] = []
        monkeypatch.setattr(
            SpeakerLibrary, "save", lambda self: save_called.append(True)
        )

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # The cluster the user quit ON must appear in skipped_clusters
        assert (1, "SPEAKER_00") in result.skipped_clusters, (
            "quit cluster not recorded in skipped_clusters"
        )
        # The second cluster was never reached — not silently added to skipped
        assert (1, "SPEAKER_01") not in result.skipped_clusters
        # Provenance sidecar written despite quit
        assert (session_dir / _SEG_OVERRIDES_FILENAME).exists()
        # library.save() must be called even on quit
        assert save_called, "library.save() was not called on quit"
        # quit_requested must propagate so --all-pending breaks the outer loop
        assert result.quit_requested, (
            "quit_requested flag not set — batch driver won't stop"
        )

    # ------------------------------------------------------------------ #
    # 5c. Ctrl-C (KeyboardInterrupt) at per-cluster prompt → graceful     #
    # ------------------------------------------------------------------ #

    def test_keyboard_interrupt_graceful_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """KeyboardInterrupt mid-loop → partial results saved, no traceback
        propagated; the cluster Ctrl-C was raised on is recorded as skipped.
        """
        session_dir = tmp_path / "2026-01-05c_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)

        class _CtrlCInput:
            """Answer first cluster, raise KeyboardInterrupt on second."""

            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, prompt: str = "") -> str:
                self.calls += 1
                if self.calls == 1:
                    return "Mira"
                raise KeyboardInterrupt

        inp = _CtrlCInput()
        out = _CapturedOutput()

        # commit() (Task 3.1) reloads a fresh instance before saving, so the
        # patch must be class-level to observe the save that actually runs.
        save_called: list[bool] = []
        monkeypatch.setattr(
            SpeakerLibrary, "save", lambda self: save_called.append(True)
        )

        # Must not raise — KeyboardInterrupt should be caught and converted to
        # the same graceful-quit path as 'q' / EOFError.
        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # First cluster labeled, second never decided
        assert result.segments_provenance.get("1", {}).get("SPEAKER_00") == "Mira"
        assert "SPEAKER_01" not in result.segments_provenance.get("1", {})
        # Cluster Ctrl-C was raised on appears in skipped_clusters
        assert (1, "SPEAKER_01") in result.skipped_clusters, (
            "Ctrl-C cluster not recorded in skipped_clusters"
        )
        # Provenance sidecar written, library saved
        assert (session_dir / _SEG_OVERRIDES_FILENAME).exists()
        assert save_called, "library.save() was not called on KeyboardInterrupt"
        # quit_requested propagates so --all-pending breaks the outer loop
        assert result.quit_requested, (
            "quit_requested flag not set on Ctrl-C — batch driver won't stop"
        )

    # ------------------------------------------------------------------ #
    # 6. Multi-segment conflict warning                                    #
    # ------------------------------------------------------------------ #

    def test_multi_segment_conflict_warning(self, tmp_path: Path) -> None:
        """SPEAKER_00 labeled differently in seg1 vs seg2 → conflict_warnings
        non-empty; flat speakers.json contains neither; speakers_segments.json
        contains both per-segment decisions."""
        session_dir = tmp_path / "2026-01-06_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            n_segments=2,
            labels_per_seg=[["SPEAKER_00"], ["SPEAKER_00"]],
        )
        lib = _make_library(tmp_path)
        # No batch suggestions (library empty + sys channel, no mic_speaker)
        # Per-cluster: seg1/SPEAKER_00 → "Mira", seg2/SPEAKER_00 → "Jordan"
        inp = _ScriptedInput(["Mira", "Jordan"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert len(result.conflict_warnings) == 1
        assert "SPEAKER_00" in result.conflict_warnings[0]
        assert result.flat_speakers_json == {}
        assert _flat_overrides(session_dir) is None
        prov = _provenance(session_dir)
        assert prov["segments"]["1"]["SPEAKER_00"] == "Mira"
        assert prov["segments"]["2"]["SPEAKER_00"] == "Jordan"

    # ------------------------------------------------------------------ #
    # 7. Multi-segment consistent → flat speakers.json written            #
    # ------------------------------------------------------------------ #

    def test_multi_segment_consistent(self, tmp_path: Path) -> None:
        """Same cluster, same name in seg1 and seg2 → flat speakers.json."""
        session_dir = tmp_path / "2026-01-07_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            n_segments=2,
            labels_per_seg=[["SPEAKER_00"], ["SPEAKER_00"]],
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["Mira", "Mira"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.conflict_warnings == []
        assert result.flat_speakers_json == {"SPEAKER_00": "Mira"}
        assert _flat_overrides(session_dir) == {"SPEAKER_00": "Mira"}

    # ------------------------------------------------------------------ #
    # 8. Provenance sidecar written — shape check                         #
    # ------------------------------------------------------------------ #

    def test_provenance_sidecar_shape(self, tmp_path: Path) -> None:
        """Every test scenario: speakers_segments.json exists with correct shape."""
        session_dir = tmp_path / "2026-01-08_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["Alice", "Bob"])
        out = _CapturedOutput()

        label_session(session_dir, lib, input_fn=inp, output_fn=out)

        prov = _provenance(session_dir)
        assert prov["version"] == 1
        assert "segments" in prov
        seg1 = prov["segments"]["1"]
        assert seg1["SPEAKER_00"] == "Alice"
        assert seg1["SPEAKER_01"] == "Bob"

    # ------------------------------------------------------------------ #
    # 9. Library admission gated on duration                               #
    # ------------------------------------------------------------------ #

    def test_library_admission_gated_duration(self, tmp_path: Path) -> None:
        """duration < 5s → library.admit returns ok=False; provenance still
        records the label decision (decision is durable)."""
        session_dir = tmp_path / "2026-01-09_10-00-00"
        session_dir.mkdir()
        # 3-second cluster — below the 5s gate
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=3.0,
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["Mira"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # Decision is recorded in provenance
        assert result.segments_provenance["1"]["SPEAKER_00"] == "Mira"
        # But no sample admitted (gate rejected)
        assert result.admitted_samples == []
        # Flat speakers.json still written (consistency rule applies)
        assert result.flat_speakers_json == {"SPEAKER_00": "Mira"}

    # ------------------------------------------------------------------ #
    # 10. Batch-accept happy path                                          #
    # ------------------------------------------------------------------ #

    def test_batch_accept_happy_path(self, tmp_path: Path) -> None:
        """3 high-confidence library matches → Y at prompt → all admitted."""
        session_dir = tmp_path / "2026-01-10_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"]],
            emb_duration_s=10.0,
        )

        # Pre-seed the library so match returns high-tier for each cluster
        lib = _make_library(tmp_path)
        from scarecrow.speaker_library import SampleMeta

        # Read the embeddings we just wrote so we can seed the library with them
        emb_data = json.loads(
            (session_dir / "embeddings_sys.json").read_text(encoding="utf-8")
        )
        for i, _lbl in enumerate(emb_data["labels"]):
            name = ["Alice", "Bob", "Carol"][i]
            emb = np.array(emb_data["embeddings"][i], dtype=np.float64)
            meta = SampleMeta(
                session="seed",
                date="2025-01-01",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=_CURRENT_MODEL,
            )
            lib.admit(name, emb, meta)
        lib.save()

        inp = _ScriptedInput(["y"])  # batch-accept Y, then loop ends (0 remaining)
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # All three clusters should be labeled and admitted
        assert len(result.admitted_samples) == 3
        assert len(result.segments_provenance.get("1", {})) == 3
        assert result.conflict_warnings == []

    # ------------------------------------------------------------------ #
    # 11. Batch-accept rejected → per-cluster loop runs                   #
    # ------------------------------------------------------------------ #

    def test_batch_accept_rejected(self, tmp_path: Path) -> None:
        """User types 'n' at batch-accept → falls through to per-cluster loop."""
        session_dir = tmp_path / "2026-01-11_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="mic",
            labels_per_seg=[["SPEAKER_00"]],
            mic_speaker="Dave",
        )
        lib = _make_library(tmp_path)
        # Decline batch, then manually type name
        inp = _ScriptedInput(["n", "NotDave"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # Manual loop ran → typed name wins
        assert result.flat_speakers_json == {"SPEAKER_00": "NotDave"}
        assert result.segments_provenance["1"]["SPEAKER_00"] == "NotDave"
        assert len(result.admitted_samples) == 1

    def test_unverifiable_corrections_skip_admission_with_visible_warning(
        self, tmp_path: Path
    ) -> None:
        from scarecrow.recording_document import RECORDING_DOCUMENT_FILENAME

        session_dir = tmp_path / "2026-01-12_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir, channel="sys", labels_per_seg=[["SPEAKER_00"]]
        )
        (session_dir / "transcript.jsonl").write_text(
            json.dumps({"type": "transcript", "text": "synthetic transcript"}) + "\n",
            encoding="utf-8",
        )
        (session_dir / RECORDING_DOCUMENT_FILENAME).write_text(
            "not a valid document", encoding="utf-8"
        )
        output = _CapturedOutput()

        result = label_session(
            session_dir,
            _make_library(tmp_path),
            input_fn=_ScriptedInput(["Mira"]),
            output_fn=output,
        )

        assert result.admitted_samples == []
        assert any(
            "skipped speaker data from 1 recording" in line for line in output.lines
        )
        assert not any(session_dir.name in line for line in output.lines)

    def test_separate_short_turns_keep_name_but_fail_admission(
        self, tmp_path: Path
    ) -> None:
        session_dir = tmp_path / "2026-01-13_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=6.0,
        )
        diar_path = session_dir / "diarization_sys.json"
        diar = json.loads(diar_path.read_text(encoding="utf-8"))
        diar["segments"] = [
            {"start": 0.0, "end": 6.0, "speaker": "SPEAKER_00"},
            {"start": 7.0, "end": 13.0, "speaker": "SPEAKER_00"},
        ]
        diar_path.write_text(json.dumps(diar), encoding="utf-8")
        library = _make_library(tmp_path)
        output = _CapturedOutput()

        result = label_session(
            session_dir,
            library,
            input_fn=_ScriptedInput(["Alice"]),
            output_fn=output,
        )

        assert result.segments_provenance == {"1": {"SPEAKER_00": "Alice"}}
        assert result.flat_speakers_json == {"SPEAKER_00": "Alice"}
        assert result.admitted_samples == []
        assert library.stats()["total_samples"] == 0
        assert any("12s speaking" in line for line in output.lines)

    def test_exact_ten_second_occurrence_is_admitted(self, tmp_path: Path) -> None:
        session_dir = tmp_path / "2026-01-14_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=10.0,
        )
        library = _make_library(tmp_path)

        result = label_session(
            session_dir,
            library,
            input_fn=_ScriptedInput(["Alice"]),
            output_fn=_CapturedOutput(),
        )

        assert len(result.admitted_samples) == 1
        assert library.stats()["samples_per_speaker"] == {"Alice": 1}
        assert library._speakers["Alice"][0]["meta"]["duration_s"] == 10.0
