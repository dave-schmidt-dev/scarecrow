"""Recovery of interrupted native capture pipelines and their saved decisions."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.capture_resources import ResourceState
from scarecrow.decision_runtime import DurableDecisionAdapter, journal_has_records
from scarecrow.session import Session, durable_wav_capture_layout, read_active_marker
from scarecrow.session.audio_layout import sparse_capture_layout_warning
from scarecrow.session.wav_salvage import salvage_interrupted_wavs
from scarecrow.session_layout import NATIVE_PIPELINE, NATIVE_PROCESSING_CONTROL

from .gap_recovery import (
    is_saved_gap_capture,
)
from .gap_recovery import (
    summary_source_pin_status as _summary_source_pin_status,
)


class PostprocessingRecoveryMixin:
    """Adopt interrupted capture work only when its ownership is proven."""

    def recover_postprocessing(self, session_name: str | None = None) -> str | None:
        """Discover one exact protected local pipeline or decision journal.

        When `session_name` is given, recover exactly that directory (a bare
        name under the recordings root) instead of requiring auto-discovery
        to find exactly one candidate under it.
        """
        root = Path(self._default_cfg().DEFAULT_RECORDINGS_DIR)
        from scarecrow.pipeline import legacy_interruption_warning

        from .legacy_reprocessing import publish_legacy_warning

        legacy_warning = legacy_interruption_warning(root, session_name)
        self._recovery_warning = legacy_warning
        self._legacy_recovery_published_message = None
        if legacy_warning is not None:
            publish_legacy_warning(self, root, session_name)
        from scarecrow.session import (
            session_is_live,
        )

        if session_name is not None:
            child = root / session_name
            marker_path = child / ".active"
            if not marker_path.exists():
                return None
            marker = read_active_marker(child)
            checkpoint_exists = NATIVE_PIPELINE.at(child).exists()
            control_exists = NATIVE_PROCESSING_CONTROL.at(child).exists()
            decisions_exist = journal_has_records(child)
            summary_pin_present, pending_summary_pin = _summary_source_pin_status(
                marker
            )
            protected_evidence = (
                checkpoint_exists
                or control_exists
                or decisions_exist
                or summary_pin_present
                or is_saved_gap_capture(child, marker)
            )
            if marker is None:
                if not protected_evidence:
                    return None
                self._recovery_warning = (
                    "Protected session has an unreadable or malformed active marker; "
                    f"manual recovery required: {child.name}"
                )
                return "protected"
            if (
                marker.get("owner") != "local-capture"
                or marker.get("origin") == "audio-file-import"
            ):
                return None
            if summary_pin_present and not pending_summary_pin:
                self._recovery_warning = (
                    "Protected native summary source snapshot is malformed; "
                    f"manual recovery required: {child.name}"
                )
                return "protected"
            interrupted_recording = marker.get("phase") is None
            may_adopt_wavs = (
                (interrupted_recording or pending_summary_pin)
                and not checkpoint_exists
                and not control_exists
                and not session_is_live(child)
            )
            wav_layout = durable_wav_capture_layout(child) if may_adopt_wavs else None
            if (
                wav_layout is None
                and may_adopt_wavs
                and interrupted_recording
                and not summary_pin_present
                and salvage_interrupted_wavs(child)
            ):
                # A killed writer never closed its WAV headers (audit R13).
                wav_layout = durable_wav_capture_layout(child)
            if (
                pending_summary_pin
                and not checkpoint_exists
                and not control_exists
                and wav_layout is None
            ):
                self._recovery_warning = (
                    "Protected native capture has incomplete or unreadable WAV files; "
                    f"manual recovery required: {child.name}"
                )
                return "protected"
            if not protected_evidence and wav_layout is None:
                if interrupted_recording:
                    self._recovery_warning = (
                        "Interrupted recording has incomplete or unreadable WAV files; "
                        f"manual recovery required: {child.name}"
                    )
                    return "protected"
                return None
            decision_only_candidates = (
                [child]
                if decisions_exist
                and not (checkpoint_exists or control_exists or pending_summary_pin)
                else []
            )
            candidate_markers = {child: marker}
            all_candidates = [child]
        else:
            if not root.exists():
                return None
            pipeline_candidates: list[Path] = []
            decision_only_candidates = []
            candidate_markers = {}
            wav_layout = None
            for child in sorted(path for path in root.iterdir() if path.is_dir()):
                marker_path = child / ".active"
                if not marker_path.exists():
                    continue
                marker = read_active_marker(child)
                checkpoint_exists = NATIVE_PIPELINE.at(child).exists()
                control_exists = NATIVE_PROCESSING_CONTROL.at(child).exists()
                decisions_exist = journal_has_records(child)
                if marker is None:
                    if not (checkpoint_exists or control_exists or decisions_exist):
                        continue
                    self._recovery_warning = (
                        "Protected session has an unreadable or malformed active "
                        f"marker; manual recovery required: {child.name}"
                    )
                    return "protected"
                if (
                    marker.get("owner") != "local-capture"
                    or marker.get("origin") == "audio-file-import"
                ):
                    continue
                summary_pin_present, pending_summary_pin = _summary_source_pin_status(
                    marker
                )
                if summary_pin_present and not pending_summary_pin:
                    self._recovery_warning = (
                        "Protected native summary source snapshot is malformed; "
                        f"manual recovery required: {child.name}"
                    )
                    return "protected"
                candidate_markers[child] = marker
                if (
                    checkpoint_exists
                    or control_exists
                    or pending_summary_pin
                    or is_saved_gap_capture(child, marker)
                ):
                    pipeline_candidates.append(child)
                elif decisions_exist:
                    decision_only_candidates.append(child)
            all_candidates = pipeline_candidates + decision_only_candidates
            # An unpinned no-phase marker has no durable stop/checkpoint
            # contract. Keep it for the explicit Recordings action instead of
            # silently beginning old-audio processing during worker startup.
            if not all_candidates:
                return None
            if len(all_candidates) != 1:
                self._recovery_warning = (
                    "Multiple protected native sessions require manual recovery"
                )
                return "protected"

        session_dir = all_candidates[0]
        if session_dir in decision_only_candidates:
            with self._lock:
                self._session = Session.open_existing(session_dir)
                self._post_processing_pending = True
                self._postprocessing_resumable = False
                self._recovery_warning = (
                    "Protected native decisions were recovered, but the pipeline "
                    "checkpoint is missing; answers will be saved and manual "
                    "reprocessing is required"
                )
                self._sync_resource_projection(state=ResourceState.CLOSED)
            return "protected"
        checkpoint_path = NATIVE_PIPELINE.at(session_dir)
        control_path = NATIVE_PROCESSING_CONTROL.at(session_dir)
        _pin_present, pinned_summary_source = _summary_source_pin_status(
            candidate_markers[session_dir]
        )
        marker_adopted = False
        layout_warning: str | None = None
        interrupted_recording = candidate_markers[session_dir].get("phase") is None
        if (
            not checkpoint_path.exists()
            and not control_path.exists()
            and (interrupted_recording or pinned_summary_source)
        ):
            wav_layout = durable_wav_capture_layout(session_dir)
            if wav_layout is None:
                self._recovery_warning = (
                    "Interrupted recording has incomplete or unreadable WAV files; "
                    f"manual recovery required: {session_dir.name}"
                )
                return "protected"
            try:
                layout_warning = sparse_capture_layout_warning(session_dir)
            except OSError:
                self._recovery_warning = (
                    "Interrupted recording layout became unreadable; manual "
                    f"recovery required: {session_dir.name}"
                )
                return "protected"
            recovered_session = Session.open_existing(session_dir)
            if not recovered_session.adopt_stale_active_marker(
                candidate_markers[session_dir]
            ):
                self._recovery_warning = (
                    "Interrupted recording ownership changed during recovery; "
                    f"manual recovery required: {session_dir.name}"
                )
                return "protected"
            marker_adopted = True
            # No v1 checkpoint here: summary admission refuses v1, so an
            # unpinned interrupted capture admits v2 from its closed WAVs.
        else:
            recovered_session = Session.open_existing(session_dir)
        try:
            if not checkpoint_path.exists():
                if pinned_summary_source or marker_adopted:
                    if control_path.exists():
                        control = json.loads(control_path.read_text(encoding="utf-8"))
                        segments = int(control["n_segments"])
                        sys_audio = bool(control["sys_audio_enabled"])
                    elif wav_layout is not None:
                        segments, sys_audio = wav_layout
                    else:
                        raise ValueError("pinned recovery metadata is unavailable")
                    checkpoint = None
                else:
                    control = json.loads(control_path.read_text(encoding="utf-8"))
                    DurableDecisionAdapter._atomic_write(
                        checkpoint_path,
                        {
                            "version": 1,
                            "completed": [],
                            "n_segments": int(control["n_segments"]),
                            "sys_audio_enabled": bool(control["sys_audio_enabled"]),
                            "skip_summary": bool(control.get("skip_summary", False)),
                        },
                    )
            if checkpoint_path.exists():
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                if not isinstance(checkpoint, dict) or checkpoint.get(
                    "version"
                ) not in {
                    1,
                    2,
                }:
                    raise ValueError("unsupported checkpoint")
                segments = int(checkpoint["n_segments"])
                sys_audio = bool(checkpoint["sys_audio_enabled"])
            if segments < 1:
                raise ValueError("invalid segment count")
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            self._recovery_warning = (
                "Protected native pipeline checkpoint is malformed; manual "
                f"recovery required: {session_dir.name}"
            )
            return "protected"
        if not marker_adopted and not recovered_session.adopt_stale_active_marker(
            candidate_markers[session_dir]
        ):
            self._recovery_warning = (
                "Protected native pipeline ownership changed during recovery; "
                f"manual recovery required: {session_dir.name}"
            )
            return "protected"
        with self._lock:
            self._session = recovered_session
            self._segment = segments
            self._sys_audio = sys_audio
            self._post_processing_pending = True
            self._postprocessing_resumable = True
            # A recovered pipeline always resumes into the summary steps; the
            # persisted "skip_summary" flag records the original quick stop
            # but never suppresses recovery.
            self._skip_summary = False
            self._sync_resource_projection(state=ResourceState.CLOSED)
        if layout_warning is not None:
            self._recovery_warning = layout_warning
            if self._runtime is not None:
                self._runtime.emit_status(layout_warning, warning=True)
        return "resumable"
