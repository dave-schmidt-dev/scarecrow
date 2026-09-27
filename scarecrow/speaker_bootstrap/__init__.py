"""Bootstrap engine for the voice-fingerprint library.

Provides session discovery, coherence checking, safety-rename/restore
around diarization runs, the ``scarecrow speakers precompute`` CLI
entry point, the ``scarecrow speakers label`` interactive loop, and the
``scarecrow speakers calibrate`` post-hoc threshold calibration command.

Typical usage::

    scarecrow speakers precompute --all
    scarecrow speakers precompute --since 2026-01-01
    scarecrow speakers label --all-pending
    scarecrow speakers label /path/to/session-dir
    scarecrow speakers calibrate
"""

from __future__ import annotations

import contextlib  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import math  # noqa: F401
import os  # noqa: F401
import select  # noqa: F401
import shutil  # noqa: F401
import subprocess  # noqa: F401
import sys  # noqa: F401
import time  # noqa: F401
from collections.abc import Callable  # noqa: F401
from dataclasses import dataclass, field  # noqa: F401
from datetime import date  # noqa: F401
from enum import StrEnum  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import Any  # noqa: F401

import numpy as np  # noqa: F401

from scarecrow import config as _cfg  # noqa: F401
from scarecrow.diarizer import (
    _SEG_OVERRIDES_FILENAME,  # noqa: F401
    diarize_session,  # noqa: F401
    read_events,  # noqa: F401
    save_segment_overrides,  # noqa: F401
    save_speaker_overrides,  # noqa: F401
)
from scarecrow.segments import _count_segments, _max_ondisk_segment  # noqa: F401
from scarecrow.session import resolve_audio_path  # noqa: F401
from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,  # noqa: F401
    SampleMeta,  # noqa: F401
    SpeakerLibrary,  # noqa: F401
    _library_lock,  # noqa: F401
)

from .calibration import _print_calibration_report as _print_calibration_report
from .calibration import run_calibration as run_calibration
from .calibration_collect import (
    collect_labeled_embeddings as collect_labeled_embeddings,
)
from .calibration_compute import _DEFAULT_T_HIGH as _DEFAULT_T_HIGH
from .calibration_compute import _DEFAULT_T_LOW as _DEFAULT_T_LOW
from .calibration_compute import CalibrationReport as CalibrationReport
from .calibration_compute import compute_calibration as compute_calibration
from .cli_entry import _cmd_precompute as _cmd_precompute
from .cli_entry import cli_speakers as cli_speakers
from .cmd_labeling import _cmd_calibrate as _cmd_calibrate
from .cmd_labeling import _cmd_label as _cmd_label
from .cmd_labeling import (
    _discover_pending_label_sessions as _discover_pending_label_sessions,
)
from .cmd_library import _RULE as _RULE
from .cmd_library import _cmd_list as _cmd_list
from .cmd_library import _cmd_prune as _cmd_prune
from .cmd_library import _cmd_show as _cmd_show
from .cmd_rebuild import _cmd_rebuild as _cmd_rebuild
from .cmd_rebuild import _compute_cluster_duration as _compute_cluster_duration
from .discovery import _AUDIO_PATTERNS as _AUDIO_PATTERNS
from .discovery import _CURRENT_MODEL as _CURRENT_MODEL
from .discovery import _has_audio as _has_audio
from .discovery import _is_session_candidate as _is_session_candidate
from .discovery import discover_sessions as discover_sessions
from .discovery import has_coherent_artifacts as has_coherent_artifacts
from .discovery import is_live_session as is_live_session
from .discovery import log as log
from .labeling import LabelResult as LabelResult
from .labeling import label_session as label_session
from .playback import _audio_path_for_channel as _audio_path_for_channel
from .playback import _default_play_fn as _default_play_fn
from .playback import _wait_for_stop_or_done as _wait_for_stop_or_done
from .precompute import _BAK_SUFFIX as _BAK_SUFFIX
from .precompute import PrecomputeOutcome as PrecomputeOutcome
from .precompute import PrecomputeResult as PrecomputeResult
from .precompute import _cleanup_new_sidecars as _cleanup_new_sidecars
from .precompute import (
    _inject_speakers_note_if_absent as _inject_speakers_note_if_absent,
)
from .precompute import _rename_to_bak as _rename_to_bak
from .precompute import _restore_baks as _restore_baks
from .precompute import precompute_session as precompute_session
from .sidecars import (
    _extract_segment_cluster_samples as _extract_segment_cluster_samples,
)
from .sidecars import _get_centroid_embedding as _get_centroid_embedding
from .sidecars import _load_diar_sidecar as _load_diar_sidecar
from .sidecars import _load_emb_sidecar as _load_emb_sidecar
from .usage import _USAGE as _USAGE

__all__ = [
    "_AUDIO_PATTERNS",
    "_BAK_SUFFIX",
    "_CURRENT_MODEL",
    "_DEFAULT_T_HIGH",
    "_DEFAULT_T_LOW",
    "_RULE",
    "_USAGE",
    "CalibrationReport",
    "LabelResult",
    "PrecomputeOutcome",
    "PrecomputeResult",
    "_audio_path_for_channel",
    "_cleanup_new_sidecars",
    "_cmd_calibrate",
    "_cmd_label",
    "_cmd_list",
    "_cmd_precompute",
    "_cmd_prune",
    "_cmd_rebuild",
    "_cmd_show",
    "_compute_cluster_duration",
    "_default_play_fn",
    "_discover_pending_label_sessions",
    "_extract_segment_cluster_samples",
    "_get_centroid_embedding",
    "_has_audio",
    "_inject_speakers_note_if_absent",
    "_is_session_candidate",
    "_load_diar_sidecar",
    "_load_emb_sidecar",
    "_print_calibration_report",
    "_rename_to_bak",
    "_restore_baks",
    "_wait_for_stop_or_done",
    "cli_speakers",
    "collect_labeled_embeddings",
    "compute_calibration",
    "discover_sessions",
    "has_coherent_artifacts",
    "is_live_session",
    "label_session",
    "log",
    "precompute_session",
    "run_calibration",
]
