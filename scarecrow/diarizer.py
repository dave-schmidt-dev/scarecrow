"""Speaker diarization — post-session pipeline for speaker-attributed transcripts.

Uses pyannote-audio to assign speaker labels to transcript events.  All
diarization logic lives here: execution, JSON I/O, and consumption by the
summarizer via ``label_events()``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shlex
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from scarecrow import config
from scarecrow.annotations import project_annotations
from scarecrow.session import resolve_audio_path

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# /speakers parsing
# ---------------------------------------------------------------------------


@dataclass
class SpeakersInfo:
    """Parsed result of a /speakers command."""

    mic_speakers: list[str] = field(default_factory=list)
    sys_speakers: list[str] = field(default_factory=list)


_PREFIX_GLUE_RE = re.compile(r"(?i)(?<=\S)(?=(?:mic|sys):)")


def _tokenize_speakers_note(text: str) -> list[str]:
    """Split a /speakers note into channel/name tokens, quote- and glue-aware.

    Tokenization is two-stage:

    1. ``shlex.split`` (with ``comments=False`` so ``#`` is literal) performs
       quote-aware splitting — a double-quoted run keeps its internal spaces
       and the surrounding quotes are stripped.  So ``sys:"Dr. Smith"`` becomes
       the single token ``sys:Dr. Smith``.  An unbalanced/open quote makes
       shlex raise ``ValueError``; we fall back to plain whitespace splitting so
       a stray quote never crashes note submission.
    2. Each resulting token is then re-split where a ``mic:``/``sys:`` prefix
       runs together with prior content (e.g. ``mic:Dave,sys:Mike`` →
       ``mic:Dave,`` + ``sys:Mike``).  This runs AFTER quotes are consumed, so
       it cannot reach inside a quoted name.

    Returns the ordered list of tokens (channel-prefixed or bare).
    """
    try:
        raw_tokens = shlex.split(text, comments=False)
    except ValueError:
        # Unbalanced quote — degrade gracefully to the legacy whitespace split.
        raw_tokens = text.strip().split()

    tokens: list[str] = []
    for tok in raw_tokens:
        # Insert a sentinel before any run-together mic:/sys: prefix, then split.
        glued = _PREFIX_GLUE_RE.sub("\x00", tok)
        tokens.extend(part for part in glued.split("\x00") if part)
    return tokens


def parse_speakers_note(text: str) -> SpeakersInfo:
    """Parse a /speakers note text into structured speaker info.

    Syntax:
        mic:Dave sys:Mike,Justin     → mic=["Dave"], sys=["Mike", "Justin"]
        mic:Dave,sys:Mike            → mic=["Dave"], sys=["Mike"]   (comma OK)
        sys:Mike,Justin              → mic=[], sys=["Mike", "Justin"]
        mic:Dave                     → mic=["Dave"], sys=[]
        Dave,Sarah,Mike              → mic=["Dave", "Sarah", "Mike"], sys=[]
        sys:"Dr. Smith",Jane         → mic=[], sys=["Dr. Smith", "Jane"]
        mic:Dave sys:"Dr. Smith"     → mic=["Dave"], sys=["Dr. Smith"]
        "Dr. Smith",Sarah  (bare)    → mic=["Dr. Smith", "Sarah"], sys=[]

    Double-quote a name to keep spaces inside it (``sys:"Dr. Smith"``).
    Commas remain the name separator, so a name cannot itself contain a
    comma; everything else (spaces) is preserved when quoted.  An unbalanced
    quote degrades gracefully to the unquoted whitespace-split behaviour.
    """
    info = SpeakersInfo()
    tokens = _tokenize_speakers_note(text)
    bare_names: list[str] = []

    for token in tokens:
        lower = token.lower()
        if lower.startswith("mic:"):
            names = token[4:]
            info.mic_speakers = [n.strip() for n in names.split(",") if n.strip()]
        elif lower.startswith("sys:"):
            names = token[4:]
            info.sys_speakers = [n.strip() for n in names.split(",") if n.strip()]
        else:
            # Bare names — treat as mic speakers (in-person fallback)
            bare_names.extend(n.strip() for n in token.split(",") if n.strip())

    # Strip conjunctions that aren't real speaker names
    bare_names = [n for n in bare_names if n.lower() not in ("and", "&")]

    if bare_names and not info.mic_speakers:
        info.mic_speakers = bare_names

    return info


def find_last_speakers_note_text(events: list[dict]) -> str | None:
    """Find the raw text of the last SPEAKERS note in a list of events.

    Returns None if no /speakers command was used in the session.
    """
    last_text: str | None = None
    for event in project_annotations(events):
        if event.get("type") == "note" and event.get("tag") == "SPEAKERS":
            last_text = event.get("text", "")
    return last_text


def find_speakers_note(events: list[dict]) -> SpeakersInfo | None:
    """Find the last SPEAKERS note in a list of events.

    Returns None if no /speakers command was used in the session.
    """
    last_text = find_last_speakers_note_text(events)
    if last_text is None:
        return None
    return parse_speakers_note(last_text)


def format_speakers_confirmation(info: SpeakersInfo) -> str:
    """Format a human-readable confirmation string for the /speakers command."""
    parts: list[str] = []
    if info.mic_speakers:
        parts.append(f"mic: {', '.join(info.mic_speakers)}")
    if info.sys_speakers:
        parts.append(f"sys: {', '.join(info.sys_speakers)}")
    if not parts:
        return "No speakers set"
    return f"Speakers set — {' | '.join(parts)}"


# ---------------------------------------------------------------------------
# JSONL reader (standalone — no scarecrow imports needed beyond config)
# ---------------------------------------------------------------------------


def read_events(transcript_path: Path) -> list[dict]:
    """Read events from a transcript.jsonl file."""
    events: list[dict] = []
    with transcript_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


# ---------------------------------------------------------------------------
# Segment elapsed offsets
# ---------------------------------------------------------------------------


def _extract_segment_offsets(events: list[dict], n_segments: int) -> list[int]:
    """Extract the elapsed offset for each segment.

    Segment 1 offset is always 0.  Segment N offset is the elapsed value
    from the segment_boundary event where segment == N.
    """
    offsets = [0]
    for event in events:
        if event.get("type") == "segment_boundary":
            offsets.append(int(event.get("elapsed", 0)))
    # Pad if fewer boundaries than expected
    while len(offsets) < n_segments:
        offsets.append(offsets[-1] if offsets else 0)
    return offsets[:n_segments]


# ---------------------------------------------------------------------------
# Diarization execution
# ---------------------------------------------------------------------------

# JSON sidecar schema version
_SCHEMA_VERSION = 1

# Embeddings sidecar schema version (separate from diarization sidecar)
_EMBEDDINGS_SCHEMA_VERSION = 1

# Embedding model bundled inside pyannote/speaker-diarization-3.1 (V3)
_EMBEDDING_MODEL_ID = "pyannote/wespeaker-voxceleb-resnet34-LM"


def _diarization_path(session_dir: Path, channel: str, segment: int) -> Path:
    """Build the sidecar JSON path for a given channel and segment."""
    if segment == 1:
        return session_dir / f"diarization_{channel}.json"
    return session_dir / f"diarization_{channel}_seg{segment}.json"


def _audio_path(session_dir: Path, channel: str, segment: int) -> Path:
    """Build the audio file path for a given channel and segment."""
    resolved = resolve_audio_path(session_dir, channel, segment)
    return (
        resolved if resolved is not None else session_dir / f"audio_{channel}_NOT_FOUND"
    )


def _prepare_mono_audio(audio_path: Path, tmp_dir: Path) -> Path:
    """Convert stereo audio to mono WAV in a temp directory.

    Returns the original path if already mono.
    """
    import soundfile as sf

    info = sf.info(str(audio_path))
    if info.channels <= 1:
        return audio_path

    data, sr = sf.read(str(audio_path), dtype="float32", always_2d=True)
    if data.shape[1] > 1:
        data = data.mean(axis=1, keepdims=True)

    tmp_path = tmp_dir / f"{audio_path.stem}_mono.wav"
    sf.write(str(tmp_path), data, sr, subtype="FLOAT")
    return tmp_path


def _probe_embedder_device(pipeline: object) -> None:
    """Log the diarization embedder's actual compute device (diagnostic only).

    ``Pipeline.to(device)`` moving the top-level pipeline does not guarantee
    every sub-model landed on that device — notably the ONNX WeSpeaker
    embedder bundled with V3 has no MPS execution provider and silently
    falls back to CPU even while the rest of the pipeline reports "mps".
    This is measure-first diagnostics only: it never changes load behavior.

    The attribute path to the embedder's underlying model is
    checkpoint-specific (``model_`` for torch checkpoints, ``session_`` for
    ONNX checkpoints), so every attribute access is best-effort. Any failure
    here — missing attribute, unexpected shape, whatever — is swallowed and
    logged at debug; a diagnostic must never fail the pipeline load (PM-7).
    """
    try:
        embedding = getattr(pipeline, "_embedding", None)
        if embedding is None:
            log.debug("Device probe: pipeline has no _embedding attribute")
            return

        reported = getattr(embedding, "device", None)
        model = getattr(embedding, "model_", None)
        if model is not None:
            actual = getattr(model, "device", None)
        else:
            session = getattr(embedding, "session_", None)
            actual = session.get_providers() if session is not None else None

        log.debug(
            "Diarization embedder device probe: reported=%s actual=%s",
            reported,
            actual,
        )
    except Exception as exc:
        log.debug("Device probe failed (non-fatal): %s", exc)


def _load_pipeline(model_id: str, device: str):
    """Load pyannote diarization pipeline. Returns (pipeline, device_used)."""
    import os

    import torch
    from pyannote.audio import Pipeline

    # Allow HF Hub network access for model download
    old_offline = os.environ.pop("HF_HUB_OFFLINE", None)
    try:
        hf_token = os.environ.get("HF_TOKEN")
        pipeline = Pipeline.from_pretrained(model_id, token=hf_token)
    finally:
        if old_offline is not None:
            os.environ["HF_HUB_OFFLINE"] = old_offline

    if device == "mps":
        try:
            pipeline.to(torch.device("mps"))
            _probe_embedder_device(pipeline)
            return pipeline, "mps"
        except RuntimeError:
            log.warning("MPS failed, falling back to CPU for diarization")
            pipeline.to(torch.device("cpu"))
            _probe_embedder_device(pipeline)
            return pipeline, "cpu"

    return pipeline, device


def _run_diarization(
    pipeline,
    audio_path: Path,
    num_speakers: int | None,
) -> tuple[list[dict], list[str], np.ndarray | None]:
    """Run diarization on one audio file.

    Returns (segments, labels, embeddings):
      segments: list of {start, end, speaker} dicts (unchanged).
      labels: ordered list of unique speaker labels as returned by
        annotation.labels() — alphabetical (SPEAKER_00, SPEAKER_01, ...).
        Row i of embeddings corresponds to labels[i] (V2).
      embeddings: (N, 256) float numpy array, or None when pyannote
        produces no embeddings (legacy=True, or empty diarization).
        May have zero-norm rows when num_speakers hint exceeds actual
        clusters (V5: NaN guard is downstream's responsibility).
    """
    kwargs: dict = {}
    if num_speakers is not None:
        kwargs["num_speakers"] = num_speakers

    output = pipeline(str(audio_path), **kwargs)

    # pyannote 4.x: DiarizeOutput has speaker_diarization + speaker_embeddings
    annotation = getattr(output, "speaker_diarization", output)
    embeddings: np.ndarray | None = getattr(output, "speaker_embeddings", None)
    labels = list(
        annotation.labels()
    )  # alphabetical sort by Annotation.labels() contract

    # Validate row-to-label alignment (defensive: don't crash the live pipeline)
    if embeddings is not None and embeddings.shape[0] != len(labels):
        log.warning(
            "Embeddings shape mismatch: %d rows vs %d labels — discarding embeddings",
            embeddings.shape[0],
            len(labels),
        )
        embeddings = None

    # Treat empty embeddings array (0, 256) same as None
    if embeddings is not None and embeddings.shape[0] == 0:
        embeddings = None

    segments: list[dict] = []
    for turn, _, speaker in annotation.itertracks(yield_label=True):
        segments.append(
            {
                "start": round(turn.start, 3),
                "end": round(turn.end, 3),
                "speaker": speaker,
            }
        )
    return segments, labels, embeddings


def _embeddings_path(session_dir: Path, channel: str, segment: int) -> Path:
    """Build the embeddings sidecar JSON path for a given channel and segment."""
    if segment == 1:
        return session_dir / f"embeddings_{channel}.json"
    return session_dir / f"embeddings_{channel}_seg{segment}.json"


def _cleanup_diarization_files(session_dir: Path) -> None:
    """Delete all diarization and embeddings sidecar files from a session directory."""
    for f in session_dir.glob("diarization_*.json"):
        with contextlib.suppress(OSError):
            f.unlink()
    for f in session_dir.glob("embeddings_*.json"):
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
) -> bool:
    """Run post-session diarization on a completed session.

    Returns True if diarization was performed, False if skipped.
    On failure, cleans up partial output so the summarizer sees either
    complete diarization or none.  ``protected_sidecars`` names pre-existing
    files whose safety rename failed; they are never overwritten or removed.
    """

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    protected_names = protected_sidecars or set()

    speakers = find_speakers_note(events)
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
        pipeline, device_used = _load_pipeline(model_id, device)
    except Exception:
        log.exception("Failed to load diarization pipeline")
        _progress("Diarization failed (model load error).")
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

                mono_audio = _prepare_mono_audio(audio, tmp_path)

                t0 = time.monotonic()
                segments, labels, embeddings = _run_diarization(
                    pipeline, mono_audio, num_speakers
                )
                wall_time = time.monotonic() - t0

                all_detected_speakers.update(
                    s["speaker"] for s in segments if s.get("speaker")
                )

                # Write diarization sidecar JSON
                sidecar = {
                    "version": _SCHEMA_VERSION,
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

                out_path = _diarization_path(session_dir, diarize_channel, seg)
                if out_path.name in protected_names:
                    log.warning(
                        "Not overwriting sidecar whose safety rename failed: %s",
                        out_path,
                    )
                else:
                    out_path.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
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
                            emb_path.write_text(
                                json.dumps(emb_sidecar, indent=2), encoding="utf-8"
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

    except Exception:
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


# ---------------------------------------------------------------------------
# Transcript labeling (consumption side)
# ---------------------------------------------------------------------------


def _load_diarization(session_dir: Path, segment: int) -> dict | None:
    """Load diarization sidecar JSON for a segment. Tries sys then mic."""
    for channel in ("sys", "mic"):
        path = _diarization_path(session_dir, channel, segment)
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                log.warning("Failed to read diarization file: %s", path)
    return None


def _find_speaker_at(audio_pos: float, segments: list[dict]) -> str | None:
    """Find the speaker label for a given audio position (seconds)."""
    for seg in segments:
        if seg["start"] <= audio_pos <= seg["end"]:
            return seg["speaker"]
    # If not in a segment, find the nearest one within 5 seconds
    best_dist = 5.0
    best_speaker = None
    for seg in segments:
        mid = (seg["start"] + seg["end"]) / 2
        dist = abs(audio_pos - mid)
        if dist < best_dist:
            best_dist = dist
            best_speaker = seg["speaker"]
    return best_speaker


def _map_speaker_label(
    raw_label: str,
    speaker_names: list[str],
    all_labels: list[str],
    overrides: dict[str, str] | None = None,
) -> str:
    """Map a pyannote speaker label (SPEAKER_00) to a display name.

    Resolution order:
    1. Per-session overrides from ``speakers.json`` (review pass output) win.
    2. ``speaker_names`` matched by sorted position (legacy /sp fallback).
    3. Generic labels (Speaker A, Speaker B, …).
    """
    if overrides and raw_label in overrides:
        return overrides[raw_label]

    if not all_labels:
        return raw_label

    # Sort labels to get stable ordering (SPEAKER_00, SPEAKER_01, ...)
    sorted_labels = sorted(set(all_labels))
    try:
        idx = sorted_labels.index(raw_label)
    except ValueError:
        idx = -1

    if speaker_names and len(speaker_names) == len(sorted_labels) and idx >= 0:
        return speaker_names[idx]

    # Generic labels: Speaker A, Speaker B, ...
    if idx >= 0:
        letter = chr(ord("A") + idx) if idx < 26 else str(idx)
        return f"Speaker {letter}"

    return raw_label


def label_events(
    events: list[dict],
    session_dir: Path,
    segment: int,
    segment_elapsed_offset: int,
) -> list[dict]:
    """Return events with 'speaker' field added to transcript entries.

    Reads .diarization.json for the segment.  For each transcript event:
    - mic source + mic_speaker known → speaker = mic_speaker name
    - sys source + diarization data → speaker = mapped name
    - no diarization → speaker field not added (unchanged)

    If ``speakers.json`` exists in the session dir, its per-cluster mappings
    override the position-order fallback derived from the /sp note.
    """
    events = project_annotations(events)
    diar = _load_diarization(session_dir, segment)
    if diar is None:
        return events

    diar_segments = diar.get("segments", [])
    diar_channel = diar.get("channel", "sys")
    speaker_names = diar.get("speaker_names", [])
    mic_speaker = diar.get("mic_speaker")
    offset = diar.get("segment_elapsed_offset", segment_elapsed_offset)
    seg_overrides = _load_segment_overrides(session_dir, segment)
    seg_file_present = (session_dir / _SEG_OVERRIDES_FILENAME).exists()
    if seg_overrides is not None:
        # Per-segment provenance is authoritative; covers all segments correctly.
        overrides: dict[str, str] | None = seg_overrides
    elif seg_file_present:
        # The provenance sidecar exists but has no entry for THIS segment.
        # Never borrow another segment's (or the flat map's) names — degrade
        # to generic labels rather than a confident wrong name (INV-7).
        overrides = None
        speaker_names = []
    elif segment == 1:
        # No provenance sidecar at all. Segment 1: the flat speakers.json
        # label space matches pyannote's SPEAKER_xx numbering for this segment.
        overrides = load_speaker_overrides(session_dir)
    else:
        # Segment >1 with no per-segment provenance: pyannote restarts its
        # SPEAKER_xx numbering so the flat map and position-order names both
        # refer to the wrong people.  Emit generic labels rather than confident
        # wrong names.
        overrides = None
        speaker_names = []

    # Collect all unique speaker labels for stable ordering
    all_labels = list({seg["speaker"] for seg in diar_segments})

    labeled: list[dict] = []
    for event in events:
        event = dict(event)  # shallow copy

        if event.get("type") != "transcript":
            labeled.append(event)
            continue

        source = event.get("source", "mic")
        elapsed = event.get("elapsed", 0)

        if source == diar_channel:
            # This is the diarized channel — look up speaker
            audio_pos = elapsed - offset
            raw_label = _find_speaker_at(audio_pos, diar_segments)
            if raw_label:
                event["speaker"] = _map_speaker_label(
                    raw_label, speaker_names, all_labels, overrides=overrides
                )
        elif mic_speaker and source == "mic":
            # Mic source with known mic speaker — label regardless of which
            # channel was diarized.  The user explicitly named the mic speaker,
            # so their mic events should carry that name.
            event["speaker"] = mic_speaker

        labeled.append(event)

    return labeled


# ---------------------------------------------------------------------------
# Per-session overrides (review-pass output)
# ---------------------------------------------------------------------------

_OVERRIDES_FILENAME = "speakers.json"
_OVERRIDES_VERSION = 1


def _overrides_path(session_dir: Path) -> Path:
    return session_dir / _OVERRIDES_FILENAME


def load_speaker_overrides(session_dir: Path) -> dict[str, str] | None:
    """Return cluster→name mappings from ``speakers.json``, or None.

    None means the file is absent, malformed, or contains no usable mappings.
    Empty-string values are filtered out so a skip becomes "use the fallback."
    """
    path = _overrides_path(session_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        log.warning("Failed to read speaker overrides: %s", path)
        return None
    mappings = data.get("mappings")
    if not isinstance(mappings, dict):
        return None
    filtered = {str(k): str(v).strip() for k, v in mappings.items() if str(v).strip()}
    return filtered or None


_SEG_OVERRIDES_FILENAME = "speakers_segments.json"
_SEG_OVERRIDES_VERSION = 1


def _load_segment_overrides(session_dir: Path, segment: int) -> dict[str, str] | None:
    """Return the label→name map for *segment* from ``speakers_segments.json``.

    Reads the per-segment provenance file written by the offline labeler.
    Returns ``None`` when the file is absent, malformed, or contains no entry
    for *segment*.

    Args:
        session_dir: Session directory that may contain ``speakers_segments.json``.
        segment: 1-based segment number to look up.

    Returns:
        A ``{label: name}`` mapping for this segment, or ``None`` if unavailable.
    """
    path = session_dir / _SEG_OVERRIDES_FILENAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        seg_map: dict[int, dict[str, str]] = {
            int(seg_str): {lbl: name for lbl, name in decisions.items()}
            for seg_str, decisions in data.get("segments", {}).items()
        }
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        log.debug("Could not read %s: %s", path, exc)
        return None
    return seg_map.get(segment) or None


def save_segment_overrides(
    session_dir: Path,
    segments_provenance: dict[str, dict[str, str]],
) -> None:
    """Atomically write ``speakers_segments.json`` to *session_dir*.

    Args:
        session_dir: Session directory.
        segments_provenance: Mapping ``{seg_str: {label: name}}`` to persist.
    """
    payload = {"version": _SEG_OVERRIDES_VERSION, "segments": segments_provenance}
    path = session_dir / _SEG_OVERRIDES_FILENAME
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def save_speaker_overrides(session_dir: Path, mappings: dict[str, str]) -> None:
    """Write cluster→name mappings to ``speakers.json``.

    Empty-string values are dropped before writing. Existing files are
    overwritten atomically (write to temp, then rename).
    """
    cleaned = {str(k): str(v).strip() for k, v in mappings.items() if str(v).strip()}
    payload = {"version": _OVERRIDES_VERSION, "mappings": cleaned}
    path = _overrides_path(session_dir)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Sample-utterance extraction (review-pass input)
# ---------------------------------------------------------------------------


def extract_speaker_samples(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    max_samples: int = 2,
) -> dict[str, dict]:
    """Return ``{cluster_label: {duration_s, samples}}`` for the review pass.

    ``duration_s`` is the total wall time the cluster speaks across all
    segments. ``samples`` is up to ``max_samples`` of the cluster's longest
    transcript utterances, ordered longest-first. Clusters with no matched
    text still get an entry with an empty samples list.

    Returns an empty dict if no diarization sidecars exist.
    """
    cluster_total_duration: dict[str, float] = {}
    cluster_segments: dict[str, list[tuple[float, float, int]]] = {}
    diar_channel: str | None = None

    for seg in range(1, n_segments + 1):
        diar = _load_diarization(session_dir, seg)
        if diar is None:
            continue
        if diar_channel is None:
            diar_channel = diar.get("channel")
        offset = int(diar.get("segment_elapsed_offset", 0))
        for s in diar.get("segments", []):
            label = s.get("speaker")
            if not label:
                continue
            start = float(s.get("start", 0.0))
            end = float(s.get("end", 0.0))
            cluster_total_duration[label] = cluster_total_duration.get(
                label, 0.0
            ) + max(0.0, end - start)
            cluster_segments.setdefault(label, []).append((start, end, offset))

    if not cluster_segments:
        return {}

    cluster_texts: dict[str, list[tuple[int, str]]] = {}
    for ev in events:
        if ev.get("type") != "transcript":
            continue
        if diar_channel and ev.get("source") != diar_channel:
            continue
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        elapsed = int(ev.get("elapsed", 0))
        # Sorted iteration so events at exact cluster boundaries attribute
        # deterministically to the lower-sorted label, not dict insertion order.
        for label in sorted(cluster_segments.keys()):
            segs = cluster_segments[label]
            matched = False
            for start, end, offset in segs:
                audio_pos = elapsed - offset
                if start <= audio_pos <= end:
                    cluster_texts.setdefault(label, []).append(
                        (len(text.split()), text)
                    )
                    matched = True
                    break
            if matched:
                break

    samples_by_label: dict[str, dict] = {}
    for label in sorted(cluster_segments.keys()):
        items = sorted(cluster_texts.get(label, []), reverse=True)
        samples_by_label[label] = {
            "duration_s": round(cluster_total_duration.get(label, 0.0), 1),
            "samples": [text for _, text in items[:max_samples]],
        }
    return samples_by_label
