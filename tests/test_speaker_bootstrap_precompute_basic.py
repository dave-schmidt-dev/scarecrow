"""
precompute_session skip/fail-and-restore/force-retry paths and the speakers-note
injection helper.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import scarecrow.diarizer
from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
    PrecomputeOutcome,
    _inject_speakers_note_if_absent,
    has_coherent_artifacts,
    precompute_session,
)
from tests._speaker_bootstrap_support import (
    _complete_transcript,
    _touch_audio,
    _write_diar_sidecar,
    _write_emb_sidecar,
    _write_transcript,
)

# ---------------------------------------------------------------------------
# 20. Skip-if-done: coherent pair → skipped, pipeline never called
# ---------------------------------------------------------------------------


class TestPrecomputeSkipIfDone:
    def test_coherent_session_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Coherent existing sidecars → skipped; pipeline must not be called."""
        _write_diar_sidecar(tmp_path)
        _write_emb_sidecar(tmp_path, embedding_model=_CURRENT_MODEL)
        _write_transcript(tmp_path, _complete_transcript())
        _touch_audio(tmp_path)

        # Patching _load_pipeline to raise proves it was never invoked
        monkeypatch.setattr(
            scarecrow.diarizer,
            "_load_pipeline",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("pipeline called")),
        )

        result = precompute_session(tmp_path)
        assert result.outcome == PrecomputeOutcome.SKIPPED


# ---------------------------------------------------------------------------
# 22. Fail-and-restore
# ---------------------------------------------------------------------------


class TestPrecomputeFailAndRestore:
    def test_diarize_raises_restores_baks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When diarize_session raises, .bak files are restored."""
        old_diar = _write_diar_sidecar(tmp_path)
        old_emb = _write_emb_sidecar(tmp_path, embedding_model="old/model")

        _write_transcript(tmp_path, _complete_transcript())
        _touch_audio(tmp_path)

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(scarecrow.diarizer, "_load_pipeline", _raise)

        result = precompute_session(tmp_path)

        assert result.outcome == PrecomputeOutcome.FAILED

        # Original files restored
        assert old_diar.exists(), "diarization sidecar should be restored"
        assert old_emb.exists(), "embeddings sidecar should be restored"

        # Bak files must be gone (consumed by restore)
        bak_diar = tmp_path / (old_diar.name + ".pre-voiceprint.bak")
        bak_emb = tmp_path / (old_emb.name + ".pre-voiceprint.bak")
        assert not bak_diar.exists()
        assert not bak_emb.exists()

    def test_diarize_returns_false_restores_baks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When diarize_session returns False, .bak files are also restored.

        B1 proof: patch target is scarecrow.speaker_bootstrap.diarize_session
        (module-top import), NOT scarecrow.diarizer.diarize_session.  If the
        restore logic were removed from precompute_session, old_diar.exists()
        would fail because the .bak would not be moved back.
        """
        import scarecrow.speaker_bootstrap

        old_diar = _write_diar_sidecar(tmp_path)

        _write_transcript(tmp_path, _complete_transcript())
        _touch_audio(tmp_path)

        monkeypatch.setattr(
            scarecrow.speaker_bootstrap.precompute,
            "diarize_session",
            lambda *a, **k: False,
        )

        result = precompute_session(tmp_path)
        assert result.outcome == PrecomputeOutcome.FAILED

        # Bak consumed (restored back to orig): proves the restore branch ran.
        assert old_diar.exists(), "diarize_session=False must trigger bak restore"
        bak = tmp_path / (old_diar.name + ".pre-voiceprint.bak")
        assert not bak.exists(), ".bak must be consumed (renamed back) on restore"


# ---------------------------------------------------------------------------
# _inject_speakers_note_if_absent unit tests
# ---------------------------------------------------------------------------


class TestInjectSpeakersNoteIfAbsent:
    def test_injects_when_absent(self) -> None:
        events = [{"type": "transcript", "text": "hi"}]
        result = _inject_speakers_note_if_absent(events)
        assert result[0] == {"type": "note", "tag": "SPEAKERS", "text": ""}
        assert result[1:] == events

    def test_no_injection_when_note_present(self) -> None:
        events = [
            {"type": "note", "tag": "SPEAKERS", "text": "sys:Dave"},
            {"type": "transcript", "text": "hi"},
        ]
        result = _inject_speakers_note_if_absent(events)
        assert result is events  # same object — no copy made

    def test_empty_events_injects(self) -> None:
        result = _inject_speakers_note_if_absent([])
        assert len(result) == 1
        assert result[0]["tag"] == "SPEAKERS"

    def test_does_not_mutate_original_list(self) -> None:
        events = [{"type": "transcript", "text": "hi"}]
        _inject_speakers_note_if_absent(events)
        assert len(events) == 1  # original unmodified


# ---------------------------------------------------------------------------
# Force-retry with stale .bak — prior good diarization must survive
# ---------------------------------------------------------------------------


class TestForceRetryPreservesGoodDiarization:
    """Bug fix: force-retry failure must not destroy the prior good sidecars.

    Two wipe layers exist:
      Layer 1 — precompute_session's _cleanup_new_sidecars (returns-False path)
      Layer 2 — diarize_session's internal _cleanup_diarization_files (raises path)

    The fix moves the live sidecar to a .bak.N name before diarization so it
    falls outside both glob patterns and survives regardless of which layer fires.
    """

    def _make_session(self, tmp_path: Path) -> tuple[Path, Path, Path, str, str]:
        """Write good sidecars + stale .bak + minimal transcript/audio."""
        diar = _write_diar_sidecar(tmp_path)
        emb = _write_emb_sidecar(tmp_path, embedding_model=_CURRENT_MODEL)
        stale_bak = tmp_path / (diar.name + ".pre-voiceprint.bak")
        stale_bak.write_text("{}", encoding="utf-8")
        diar_content = diar.read_text(encoding="utf-8")
        emb_content = emb.read_text(encoding="utf-8")
        _write_transcript(
            tmp_path,
            _complete_transcript(
                [{"type": "note", "tag": "SPEAKERS", "text": "sys:Dave"}]
            ),
        )
        (tmp_path / "audio_sys.wav").touch()
        return diar, emb, stale_bak, diar_content, emb_content

    def test_case_a_diarize_returns_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Layer 1: good sidecars survive when diarize_session returns False."""
        import scarecrow.speaker_bootstrap

        diar, emb, stale_bak, diar_content, emb_content = self._make_session(tmp_path)

        monkeypatch.setattr(
            scarecrow.speaker_bootstrap.precompute,
            "diarize_session",
            lambda *a, **k: False,
        )

        result = precompute_session(tmp_path, force=True)

        assert result.outcome == PrecomputeOutcome.FAILED
        assert diar.exists(), "good diarization sidecar must be restored"
        assert emb.exists(), "good embeddings sidecar must be restored"
        assert diar.read_text(encoding="utf-8") == diar_content, (
            "diarization content unchanged"
        )
        assert emb.read_text(encoding="utf-8") == emb_content, (
            "embeddings content unchanged"
        )
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL), (
            "session must not be re-queued"
        )
        assert stale_bak.read_text(encoding="utf-8") == "{}", (
            "stale .bak must be untouched"
        )

    def test_case_b_diarize_cleans_up_then_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Layer 2: good sidecars survive when diarize_session wipes then raises."""
        import scarecrow.speaker_bootstrap

        diar, emb, stale_bak, diar_content, emb_content = self._make_session(tmp_path)

        def _wipe_and_raise(session_dir, *a, **k):
            scarecrow.diarizer._cleanup_diarization_files(session_dir)
            raise RuntimeError("diarizer internal failure")

        monkeypatch.setattr(
            scarecrow.speaker_bootstrap.precompute,
            "diarize_session",
            _wipe_and_raise,
        )

        result = precompute_session(tmp_path, force=True)

        assert result.outcome == PrecomputeOutcome.FAILED
        assert diar.exists(), "good diarization sidecar must be restored"
        assert emb.exists(), "good embeddings sidecar must be restored"
        assert diar.read_text(encoding="utf-8") == diar_content, (
            "diarization content unchanged"
        )
        assert emb.read_text(encoding="utf-8") == emb_content, (
            "embeddings content unchanged"
        )
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL), (
            "session must not be re-queued"
        )
        assert stale_bak.read_text(encoding="utf-8") == "{}", (
            "stale .bak must be untouched"
        )
