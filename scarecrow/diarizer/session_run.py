"""Sidecar paths, cleanup, and the diarize_session orchestrator."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from scarecrow import config
from scarecrow import diarizer as _diarizer_facade
from scarecrow.atomic_io import atomic_write_text
from scarecrow.session import resolve_audio_path
from scarecrow.session_layout import diarization_path, embeddings_path, state_glob

from .diar_pipeline import log
from .events import _extract_segment_offsets
from .speakers_note import find_speakers_note

# ---------------------------------------------------------------------------
# Diarization execution
# ---------------------------------------------------------------------------

# JSON sidecar schema version
_SCHEMA_VERSION = 1

# Embeddings sidecar schema version (separate from diarization sidecar)
_EMBEDDINGS_SCHEMA_VERSION = 1

# Embedding model bundled inside pyannote/speaker-diarization-3.1 (V3)
_EMBEDDING_MODEL_ID = "pyannote/wespeaker-voxceleb-resnet34-LM"


class DiarizationFailedError(RuntimeError):
    """Diarization was attempted and failed (``diarize_session(strict=True)``)."""


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    """Return stable metadata for fencing imported audio replacement."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verify_import_audio(path: Path, expected_digest: str) -> tuple[int, ...]:
    """Hash a regular imported WAV without following links or accepting races."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("imported_audio_not_regular")
        digest = hashlib.sha256()
        while block := os.read(fd, 1024 * 1024):
            digest.update(block)
        after = os.fstat(fd)
        path_identity = _file_identity(path.stat(follow_symlinks=False))
        if (
            _file_identity(before) != _file_identity(after)
            or _file_identity(after) != path_identity
            or digest.hexdigest() != expected_digest
        ):
            raise ValueError("imported_audio_changed_during_diarization")
        return path_identity
    finally:
        os.close(fd)


def _phone_wav_timeline(
    path: Path,
    receipt: dict,
    receipt_digest: str,
    expected_identity: tuple[int, ...],
) -> dict:
    """Bind an exact, complete PCM WAV frame axis to its phone receipt."""
    import soundfile as sf

    from scarecrow.session.wav_extent import header_covers_file

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or _file_identity(before) != expected_identity
        ):
            raise ValueError("phone_import_audio_timeline_identity_changed")
        info = sf.info(path)
        if (
            info.format != "WAV"
            or info.subtype != "PCM_16"
            or info.samplerate != 16_000
            or info.channels != 1
            or type(info.frames) is not int
            or info.frames <= 0
            or not header_covers_file(path, info, before.st_size)
        ):
            raise ValueError("phone_import_audio_timeline_invalid")
        after = os.fstat(fd)
        if (
            _file_identity(after) != expected_identity
            or _file_identity(path.stat(follow_symlinks=False)) != expected_identity
        ):
            raise ValueError("phone_import_audio_timeline_identity_changed")
        return {
            "version": 1,
            "session_id": receipt["session_id"],
            "manifest_digest": receipt["manifest_digest"],
            "receipt_sha256": receipt_digest,
            "audio_sha256": receipt["audio_sha256"],
            "sample_rate": 16_000,
            "frame_count": info.frames,
        }
    finally:
        os.close(fd)


def _verified_phone_import(session_dir: Path) -> tuple[dict, str]:
    """Return the receipt and digest of a pair-bound, provenance-verified import."""
    from scarecrow.session.phone_import_processing import validate_phone_admission

    evidence = validate_phone_admission(
        session_dir.parent, directory_name=session_dir.name
    )
    return evidence["receipt"], evidence["receipt_sha256"]


def _diarization_path(session_dir: Path, channel: str, segment: int) -> Path:
    """Build the sidecar JSON path for a given channel and segment."""
    return diarization_path(session_dir, channel, segment)


def _audio_path(session_dir: Path, channel: str, segment: int) -> Path:
    """Build the audio file path for a given channel and segment."""
    resolved = resolve_audio_path(session_dir, channel, segment)
    if resolved is not None:
        return resolved
    return session_dir / f"audio_{channel}_NOT_FOUND"  # layout-ok: root: sentinel


def _embeddings_path(session_dir: Path, channel: str, segment: int) -> Path:
    """Build the embeddings sidecar JSON path for a given channel and segment."""
    return embeddings_path(session_dir, channel, segment)


def _cleanup_diarization_files(session_dir: Path) -> None:
    """Delete all diarization and embeddings sidecar files from a session directory."""
    for f in state_glob(
        session_dir,
        "diarization_*.json",  # layout-ok: text: state_glob pattern
    ):
        with contextlib.suppress(OSError):
            f.unlink()
    for f in state_glob(
        session_dir,
        "embeddings_*.json",  # layout-ok: text: state_glob pattern
    ):
        with contextlib.suppress(OSError):
            f.unlink()


def _cleanup_segment_diarization_files(
    session_dir: Path,
    channel: str,
    segment: int,
    protected_sidecars: set[str] | None = None,
) -> None:
    """Delete only the given channel+segment's diarization/embeddings sidecars.

    Scoped so a failure on a later segment never destroys a completed
    earlier segment's output (INV-4).
    """
    protected_names = protected_sidecars or set()
    for path in (
        _diarization_path(session_dir, channel, segment),
        _embeddings_path(session_dir, channel, segment),
    ):
        if path.name in protected_names:
            continue
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def diarize_session(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    sys_audio_enabled: bool,
    progress_callback: Callable[[str], None] | None = None,
    protected_sidecars: set[str] | None = None,
    *,
    strict: bool = False,
) -> bool:
    """Run post-session diarization on a completed session.

    Returns True if diarization was performed, False if skipped.
    On failure, cleans up partial output so the summarizer sees either
    complete diarization or none.  ``protected_sidecars`` names pre-existing
    files whose safety rename failed; they are never overwritten or removed.
    With ``strict`` a failure raises :class:`DiarizationFailedError` instead of
    returning False, so a resumable caller can tell it from a deliberate skip.
    """

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    protected_names = protected_sidecars or set()

    audio_import_receipt = None
    phone_import_receipt = None
    from scarecrow.audio_import_receipt import (
        AUDIO_FILENAME,
        is_audio_import_address,
        validate_audio_import,
    )

    if is_audio_import_address(session_dir.name):
        try:
            audio_import_receipt = validate_audio_import(session_dir)
            if audio_import_receipt.get("recording_id") != session_dir.name:
                raise ValueError("audio_import_recording_address_mismatch")
            if n_segments != 1:
                raise ValueError("audio_import_requires_one_segment")
        except (OSError, ValueError, TypeError) as exc:
            log.warning("Imported audio is not eligible for diarization: %s", exc)
            _progress("Diarization skipped (imported audio verification failed).")
            if strict:
                raise DiarizationFailedError(
                    "imported audio verification failed"
                ) from exc
            return False
        # The imported WAV is the sole system channel, regardless of the
        # capture-era flag supplied by ordinary recording callers.
        sys_audio_enabled = True

    phone_receipt_path = session_dir / "phone_import.json"
    if phone_receipt_path.exists() or phone_receipt_path.is_symlink():
        try:
            # Phone recordings use the regular mic-channel `audio.wav` layout.
            # Validate the receipt, import index, transcript and both source
            # assets before trusting it as diarization input.
            phone_import_receipt, phone_receipt_digest = _verified_phone_import(
                session_dir
            )
            if n_segments != 1:
                raise ValueError("phone_import_requires_one_segment")
            # iPhone audio is a single local capture channel. It has no
            # synthetic audio_import.json receipt and must not be treated as
            # the generic importer's system-audio channel.
            sys_audio_enabled = False
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            log.warning("Phone import is not eligible for diarization: %s", exc)
            _progress("Diarization skipped (phone import verification failed).")
            if strict:
                raise DiarizationFailedError(
                    "phone import verification failed"
                ) from exc
            return False

    speakers = find_speakers_note(events)
    if phone_import_receipt is not None and speakers is None:
        # A verified phone transfer has no capture-time speaker roster. Ask
        # the Mac diarizer to find anonymous local clusters; human naming is a
        # later Mac review decision.
        from .speakers_note import SpeakersInfo

        speakers = SpeakersInfo()
    if speakers is None:
        _progress("Diarization skipped (no /speakers set).")
        return False

    # An empty /sp note ("just /sp" with no names) is now a valid opt-in:
    # diarize and let the post-session review pass name the clusters.
    # Without names, sys audio is preferred when available because that's
    # where multi-speaker content usually lives.
    diarize_channel: str | None = None
    num_speakers: int | None = None

    if speakers.sys_speakers and sys_audio_enabled:
        diarize_channel = "sys"
        num_speakers = len(speakers.sys_speakers)
    elif speakers.mic_speakers and not speakers.sys_speakers:
        diarize_channel = "mic"
        num_speakers = len(speakers.mic_speakers)
    elif not speakers.mic_speakers and not speakers.sys_speakers:
        # Empty /sp note → auto-detect; pick sys if available, else mic.
        diarize_channel = "sys" if sys_audio_enabled else "mic"
        num_speakers = None
    else:
        _progress("Diarization skipped (no matching audio channel).")
        return False

    offsets = _extract_segment_offsets(events, n_segments)
    model_id = config.DIARIZATION_MODEL
    device = config.DIARIZATION_DEVICE

    _progress(f"Loading diarization model ({model_id})…")

    try:
        pipeline, device_used = _diarizer_facade._load_pipeline(model_id, device)
    except Exception as exc:
        log.exception("Failed to load diarization pipeline")
        _progress("Diarization failed (model load error).")
        if strict:
            raise DiarizationFailedError("model load error") from exc
        return False

    all_detected_speakers: set[str] = set()
    current_seg: int | None = None

    try:
        with tempfile.TemporaryDirectory(prefix="scarecrow_diar_") as tmp_dir:
            tmp_path = Path(tmp_dir)

            for seg in range(1, n_segments + 1):
                current_seg = seg
                seg_label = f" seg {seg}" if n_segments > 1 else ""
                _progress(f"Diarizing {diarize_channel}{seg_label}…")

                audio = _audio_path(session_dir, diarize_channel, seg)
                if not audio.exists():
                    log.warning("Audio file not found: %s", audio)
                    continue

                verified_import_receipt = audio_import_receipt or phone_import_receipt
                import_audio_identity = None
                if verified_import_receipt is not None:
                    expected_channel = "sys" if audio_import_receipt else "mic"
                    expected_filename = (
                        AUDIO_FILENAME if audio_import_receipt else "audio.wav"
                    )
                    expected_audio = session_dir / expected_filename
                    if (
                        diarize_channel != expected_channel
                        or seg != 1
                        or audio != expected_audio
                    ):
                        raise ValueError("unexpected_imported_audio_path")
                    import_audio_identity = _verify_import_audio(
                        audio, verified_import_receipt["audio_sha256"]
                    )

                from scarecrow.poststop_speaker_reconciliation import (
                    freeze_archive_input,
                )

                archive_binding = None
                invocation_id = str(uuid.uuid4())
                with contextlib.suppress(OSError, ValueError):
                    archive_binding = freeze_archive_input(
                        session_dir, audio, invocation_id, diarize_channel, str(seg)
                    )
                mono_audio = _diarizer_facade._prepare_mono_audio(audio, tmp_path)

                t0 = time.monotonic()
                segments, labels, embeddings = _diarizer_facade._run_diarization(
                    pipeline, mono_audio, num_speakers
                )
                wall_time = time.monotonic() - t0

                if verified_import_receipt is not None:
                    verified_identity = _verify_import_audio(
                        audio, verified_import_receipt["audio_sha256"]
                    )
                    if verified_identity != import_audio_identity:
                        raise ValueError("imported_audio_replaced_during_diarization")
                    import_audio_identity = verified_identity
                    if phone_import_receipt is not None:
                        _, current_receipt_digest = _verified_phone_import(session_dir)
                        if current_receipt_digest != phone_receipt_digest:
                            raise ValueError("phone_import_changed_during_diarization")

                all_detected_speakers.update(
                    s["speaker"] for s in segments if s.get("speaker")
                )

                # Write diarization sidecar JSON
                sidecar = {
                    "version": _SCHEMA_VERSION,
                    "run_id": invocation_id,
                    "channel": diarize_channel,
                    "segment": seg,
                    "model": model_id,
                    "device": device_used,
                    "num_speakers_hint": num_speakers,
                    "speaker_names": (
                        speakers.sys_speakers
                        if diarize_channel == "sys"
                        else speakers.mic_speakers
                    ),
                    "mic_speaker": (
                        speakers.mic_speakers[0] if speakers.mic_speakers else None
                    ),
                    "segment_elapsed_offset": offsets[seg - 1],
                    "wall_time_seconds": round(wall_time, 2),
                    "segments": segments,
                }
                if verified_import_receipt is not None:
                    sidecar["audio_sha256"] = verified_import_receipt["audio_sha256"]
                if phone_import_receipt is not None:
                    sidecar["phone_wav_timeline"] = _phone_wav_timeline(
                        audio,
                        phone_import_receipt,
                        phone_receipt_digest,
                        import_audio_identity,
                    )

                if archive_binding is not None:
                    from scarecrow.poststop_speaker_reconciliation import (
                        finish_archive_input,
                    )

                    try:
                        sidecar["archive_reconciliation"] = finish_archive_input(
                            session_dir, audio, mono_audio, archive_binding, segments
                        )
                    except (OSError, ValueError, RuntimeError):
                        sidecar["archive_reconciliation_unavailable"] = (
                            "input_or_frame_axis_changed"
                        )
                else:
                    sidecar["archive_reconciliation_unavailable"] = (
                        "unbound_archive_input"
                    )

                out_path = _diarization_path(session_dir, diarize_channel, seg)
                if out_path.name in protected_names:
                    log.warning(
                        "Not overwriting sidecar whose safety rename failed: %s",
                        out_path,
                    )
                else:
                    if (
                        verified_import_receipt is not None
                        and _file_identity(audio.stat(follow_symlinks=False))
                        != import_audio_identity
                    ):
                        raise ValueError(
                            "imported_audio_replaced_before_sidecar_publish"
                        )
                    atomic_write_text(out_path, json.dumps(sidecar, indent=2))
                _progress(
                    f"  {len(segments)} segments, {wall_time:.1f}s ({device_used})"
                )

                # Write embeddings sidecar JSON (D3) when embeddings were produced
                if embeddings is None:
                    log.debug(
                        "No embeddings produced for %s seg%d; "
                        "skipping embeddings sidecar",
                        diarize_channel,
                        seg,
                    )
                else:
                    emb_sidecar = {
                        "version": _EMBEDDINGS_SCHEMA_VERSION,
                        "channel": diarize_channel,
                        "segment": seg,
                        "model": model_id,
                        "embedding_model": _EMBEDDING_MODEL_ID,
                        "device": device_used,
                        "labels": labels,
                        "embeddings": embeddings.tolist(),
                    }
                    emb_path = _embeddings_path(session_dir, diarize_channel, seg)
                    if emb_path.name in protected_names:
                        log.warning(
                            "Not overwriting sidecar whose safety rename failed: %s",
                            emb_path,
                        )
                    else:
                        try:
                            atomic_write_text(
                                emb_path, json.dumps(emb_sidecar, indent=2)
                            )
                        except OSError:
                            log.exception(
                                "Failed to write embeddings sidecar %s; "
                                "diarization continues without it",
                                emb_path,
                            )

                # A channel-change re-run must not leave the previous channel's
                # sidecar behind — _load_diarization prefers sys over mic, so a
                # stale sys sidecar would shadow a fresh mic result (and vice-versa).
                # Remove the other channel's sidecars for this segment now that
                # ours are written.
                _other_channel = "mic" if diarize_channel == "sys" else "sys"
                for _stale in (
                    _diarization_path(session_dir, _other_channel, seg),
                    _embeddings_path(session_dir, _other_channel, seg),
                ):
                    if _stale.name in protected_names:
                        continue
                    with contextlib.suppress(OSError):
                        _stale.unlink(missing_ok=True)

    except Exception as exc:
        log.exception(
            "Diarization failed on segment %s; "
            "cleaning up only that segment's partial output",
            current_seg,
        )
        _progress("Diarization failed (see log for details).")
        if current_seg is not None:
            _cleanup_segment_diarization_files(
                session_dir, diarize_channel, current_seg, protected_names
            )
        if strict:
            raise DiarizationFailedError(f"segment {current_seg} failed") from exc
        return False
    finally:
        # Free pipeline before summarizer loads. Only touch PyTorch's MPS
        # runtime when the diarization pipeline actually used MPS; importing
        # torch.mps during CPU-only unit tests can segfault in native teardown.
        del pipeline
        if device_used == "mps":
            try:
                import torch

                if hasattr(torch.mps, "empty_cache"):
                    torch.mps.empty_cache()
            except Exception:
                pass

    n_detected = len(all_detected_speakers)
    plural = "s" if n_detected != 1 else ""
    _progress(f"Diarization complete — {n_detected} speaker{plural} detected.")
    return True
