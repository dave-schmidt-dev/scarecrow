"""Speaker diarization — post-session pipeline for speaker-attributed transcripts.

Uses pyannote-audio to assign speaker labels to transcript events.  All
diarization logic lives here: execution, JSON I/O, and consumption by the
summarizer via ``label_events()``.
"""

from __future__ import annotations

import contextlib  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import re  # noqa: F401
import shlex  # noqa: F401
import tempfile  # noqa: F401
import time  # noqa: F401
from collections.abc import Callable  # noqa: F401
from dataclasses import dataclass, field  # noqa: F401
from pathlib import Path  # noqa: F401

import numpy as np  # noqa: F401

from scarecrow import config  # noqa: F401
from scarecrow.annotations import project_annotations  # noqa: F401
from scarecrow.session import resolve_audio_path  # noqa: F401

from .diar_pipeline import _load_pipeline as _load_pipeline
from .diar_pipeline import _prepare_mono_audio as _prepare_mono_audio
from .diar_pipeline import _probe_embedder_device as _probe_embedder_device
from .diar_pipeline import _run_diarization as _run_diarization
from .diar_pipeline import log as log
from .events import _extract_segment_offsets as _extract_segment_offsets
from .events import read_events as read_events
from .labels import _find_speaker_at as _find_speaker_at
from .labels import _load_diarization as _load_diarization
from .labels import _map_speaker_label as _map_speaker_label
from .labels import extract_speaker_samples as extract_speaker_samples
from .labels import label_events as label_events
from .overrides import _OVERRIDES_FILENAME as _OVERRIDES_FILENAME
from .overrides import _OVERRIDES_VERSION as _OVERRIDES_VERSION
from .overrides import _SEG_OVERRIDES_FILENAME as _SEG_OVERRIDES_FILENAME
from .overrides import _SEG_OVERRIDES_VERSION as _SEG_OVERRIDES_VERSION
from .overrides import _load_segment_overrides as _load_segment_overrides
from .overrides import _overrides_path as _overrides_path
from .overrides import load_speaker_overrides as load_speaker_overrides
from .overrides import save_segment_overrides as save_segment_overrides
from .overrides import save_speaker_overrides as save_speaker_overrides
from .session_run import _EMBEDDING_MODEL_ID as _EMBEDDING_MODEL_ID
from .session_run import _EMBEDDINGS_SCHEMA_VERSION as _EMBEDDINGS_SCHEMA_VERSION
from .session_run import _SCHEMA_VERSION as _SCHEMA_VERSION
from .session_run import DiarizationFailedError as DiarizationFailedError
from .session_run import _audio_path as _audio_path
from .session_run import _cleanup_diarization_files as _cleanup_diarization_files
from .session_run import (
    _cleanup_segment_diarization_files as _cleanup_segment_diarization_files,
)
from .session_run import _diarization_path as _diarization_path
from .session_run import _embeddings_path as _embeddings_path
from .session_run import diarize_session as diarize_session
from .speakers_note import _PREFIX_GLUE_RE as _PREFIX_GLUE_RE
from .speakers_note import SpeakersInfo as SpeakersInfo
from .speakers_note import _tokenize_speakers_note as _tokenize_speakers_note
from .speakers_note import find_last_speakers_note_text as find_last_speakers_note_text
from .speakers_note import find_speakers_note as find_speakers_note
from .speakers_note import format_speakers_confirmation as format_speakers_confirmation
from .speakers_note import parse_speakers_note as parse_speakers_note

__all__ = [
    "_EMBEDDINGS_SCHEMA_VERSION",
    "_EMBEDDING_MODEL_ID",
    "_OVERRIDES_FILENAME",
    "_OVERRIDES_VERSION",
    "_PREFIX_GLUE_RE",
    "_SCHEMA_VERSION",
    "_SEG_OVERRIDES_FILENAME",
    "_SEG_OVERRIDES_VERSION",
    "DiarizationFailedError",
    "SpeakersInfo",
    "_audio_path",
    "_cleanup_diarization_files",
    "_cleanup_segment_diarization_files",
    "_diarization_path",
    "_embeddings_path",
    "_extract_segment_offsets",
    "_find_speaker_at",
    "_load_diarization",
    "_load_pipeline",
    "_load_segment_overrides",
    "_map_speaker_label",
    "_overrides_path",
    "_prepare_mono_audio",
    "_probe_embedder_device",
    "_run_diarization",
    "_tokenize_speakers_note",
    "diarize_session",
    "extract_speaker_samples",
    "find_last_speakers_note_text",
    "find_speakers_note",
    "format_speakers_confirmation",
    "label_events",
    "load_speaker_overrides",
    "log",
    "parse_speakers_note",
    "read_events",
    "save_segment_overrides",
    "save_speaker_overrides",
]
