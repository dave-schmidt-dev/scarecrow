"""Persistent speaker fingerprint library for Scarecrow.

Stores up to 64 voice embeddings per person, matches incoming embeddings
by cosine similarity, and gates admission on duration, norm, dimensionality, and
embedding model ID.

No pyannote, torch, or diarizer imports — pure numpy + stdlib.

Typical usage::

    library = SpeakerLibrary.load(SpeakerLibrary.default_path())
    matches = library.match(embedding)
    if matches and matches[0].tier == "high":
        print(f"Looks like {matches[0].name} ({matches[0].score:.2f})")
    result = library.admit("Alice", embedding, meta)
    library.save()
"""

from __future__ import annotations

import contextlib  # noqa: F401
import fcntl  # noqa: F401
import hashlib  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import math  # noqa: F401
import os  # noqa: F401
from collections.abc import Callable, Iterator  # noqa: F401
from dataclasses import asdict, dataclass  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TypeVar  # noqa: F401

import numpy as np  # noqa: F401

from scarecrow.config import config  # noqa: F401

from .core import SpeakerLibrary as SpeakerLibrary
from .identities import AmbiguousNameError as AmbiguousNameError
from .identities import CompatibilityTuple as CompatibilityTuple
from .identities import IdentityMatch as IdentityMatch
from .migration import MigrationReceipt as MigrationReceipt
from .migration import migrate_library as migrate_library
from .migration import rollback_library as rollback_library
from .primitives import DEFAULT_T_HIGH as DEFAULT_T_HIGH
from .primitives import DEFAULT_T_LOW as DEFAULT_T_LOW
from .primitives import EMBEDDING_DIM as EMBEDDING_DIM
from .primitives import EMBEDDING_MODEL_ID as EMBEDDING_MODEL_ID
from .primitives import MAX_SAMPLES_PER_PERSON as MAX_SAMPLES_PER_PERSON
from .primitives import MAX_STORED_SAMPLES_PER_PERSON as MAX_STORED_SAMPLES_PER_PERSON
from .primitives import MIN_DURATION_S as MIN_DURATION_S
from .primitives import MIN_REFERENCE_SECONDS as MIN_REFERENCE_SECONDS
from .primitives import SCHEMA_VERSION as SCHEMA_VERSION
from .primitives import AdmitResult as AdmitResult
from .primitives import Match as Match
from .primitives import SampleMeta as SampleMeta
from .primitives import T as T
from .primitives import _cosine_sim as _cosine_sim
from .primitives import _library_lock as _library_lock
from .primitives import _make_sample_id as _make_sample_id
from .primitives import _normalize as _normalize
from .primitives import log as log

__all__ = [
    "DEFAULT_T_HIGH",
    "DEFAULT_T_LOW",
    "EMBEDDING_DIM",
    "EMBEDDING_MODEL_ID",
    "MAX_SAMPLES_PER_PERSON",
    "MAX_STORED_SAMPLES_PER_PERSON",
    "MIN_DURATION_S",
    "MIN_REFERENCE_SECONDS",
    "SCHEMA_VERSION",
    "AdmitResult",
    "AmbiguousNameError",
    "CompatibilityTuple",
    "IdentityMatch",
    "Match",
    "MigrationReceipt",
    "SampleMeta",
    "SpeakerLibrary",
    "T",
    "_cosine_sim",
    "_library_lock",
    "_make_sample_id",
    "_normalize",
    "log",
    "migrate_library",
    "rollback_library",
]
