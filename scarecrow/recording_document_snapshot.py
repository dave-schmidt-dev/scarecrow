"""Immutable job values built exclusively from the canonical projection."""

from __future__ import annotations

import json
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RecordingJobSnapshot:
    """Frozen serialized value; each export returns independent mutable values."""

    canonical_json: bytes

    def to_dict(self) -> dict:
        """Return an isolated wire representation."""
        return json.loads(self.canonical_json)

    def __getitem__(self, key: str):
        return self.to_dict()[key]

    @property
    def input_digest(self) -> str:
        return self["input_digest"]

    @property
    def projection_digest(self) -> str:
        return self["projection_digest"]

    @property
    def selected_summary_version_id(self) -> str | None:
        return self["selected_summary_version_id"]
