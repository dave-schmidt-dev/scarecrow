"""Bounded GGUF v2/v3 inspection, never an inference/load compatibility claim.

Format: https://github.com/ggml-org/ggml/blob/master/docs/gguf.md
Unknown tensor layouts fail closed; optional descriptive metadata stays unknown.
"""

from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass
from typing import BinaryIO

MAX_HEADER = 64 * 1024 * 1024
MAX_ITEMS = 100_000
MAX_ARRAY_ITEMS = 1_000_000
MAX_ARRAY_VALUES = 2_000_000
MAX_VALUES = 1_000_000
SMALL_ARRAY = 4096
# ggml block element counts and byte sizes (ggml-common.h block structures).
LAYOUTS = {
    0: (1, 4),
    1: (1, 2),
    2: (32, 18),
    3: (32, 20),
    6: (32, 22),
    7: (32, 24),
    8: (32, 34),
    10: (256, 84),
    11: (256, 110),
    12: (256, 144),
    13: (256, 176),
    14: (256, 210),
    15: (256, 292),
    30: (1, 2),
}


@dataclass(frozen=True)
class GGUFMetadata:
    """Inspected format facts; absence is represented by None."""

    architecture: str
    name: str | None
    quantization: int | None
    license: str | None
    tensor_count: int


class Reader:
    """Bound reads and allocation independently of attacker supplied counts."""

    def __init__(self, stream: BinaryIO, *, keep_arrays: bool = False):
        self.stream = stream
        self.items = 0
        self.array_values = 0
        # Return short numeric arrays (per-layer shapes) instead of None.
        self.keep_arrays = keep_arrays

    def read(self, size: int) -> bytes:
        if size < 0 or self.stream.tell() + size > MAX_HEADER:
            raise ValueError("GGUF header exceeds inspection budget")
        data = self.stream.read(size)
        if len(data) != size:
            raise ValueError("Incomplete GGUF header")
        return data

    def number(self, fmt: str):
        return struct.unpack("<" + fmt, self.read(struct.calcsize(fmt)))[0]

    def text(self, limit: int = 65535) -> str:
        length = self.number("Q")
        if length > limit:
            raise ValueError("GGUF string exceeds inspection budget")
        try:
            return self.read(length).decode("utf-8")
        except UnicodeError as exc:
            raise ValueError("Invalid GGUF UTF-8") from exc

    def value(self, kind: int, depth: int = 0, *, array_item: bool = False):
        if array_item:
            self.array_values += 1
            if self.array_values > MAX_ARRAY_VALUES:
                raise ValueError("GGUF array value budget exceeded")
        else:
            self.items += 1
            if self.items > MAX_VALUES:
                raise ValueError("GGUF value budget exceeded")
        if depth > 4:
            raise ValueError("GGUF value budget exceeded")
        formats = {
            0: "B",
            1: "b",
            2: "H",
            3: "h",
            4: "I",
            5: "i",
            6: "f",
            7: "B",
            10: "Q",
            11: "q",
            12: "d",
        }
        if kind in formats:
            value = self.number(formats[kind])
            if kind == 7 and value not in (0, 1):
                raise ValueError("Invalid GGUF boolean")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Nonfinite GGUF value")
            return value
        if kind == 8:
            return self.text(MAX_HEADER)
        if kind == 9:
            subtype, count = self.number("I"), self.number("Q")
            if count > MAX_ARRAY_ITEMS or subtype not in range(13):
                raise ValueError("Invalid GGUF array")
            if count > MAX_ARRAY_VALUES - self.array_values:
                raise ValueError("GGUF array value budget exceeded")
            values = [
                self.value(subtype, depth + 1, array_item=True) for _ in range(count)
            ]
            keep = self.keep_arrays and count <= SMALL_ARRAY and subtype not in (8, 9)
            return values if keep else None
        raise ValueError("Unknown GGUF metadata type")


def inspect_metadata(stream: BinaryIO, size: int) -> GGUFMetadata:
    """Validate metadata and complete nonoverlapping tensor byte ranges."""
    reader = Reader(stream)
    if reader.read(4) != b"GGUF" or reader.number("I") not in (2, 3):
        raise ValueError("Unsupported GGUF magic/version")
    tensors, entries = reader.number("Q"), reader.number("Q")
    if not 0 < tensors <= MAX_ITEMS or entries > MAX_ITEMS:
        raise ValueError("Invalid GGUF counts")
    metadata = {}
    kinds = {}
    for _ in range(entries):
        key = reader.text()
        if not re.fullmatch(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*", key):
            raise ValueError("Invalid GGUF key")
        if key in metadata:
            raise ValueError("Duplicate GGUF key")
        kind = reader.number("I")
        metadata[key] = reader.value(kind)
        kinds[key] = kind
    architecture = metadata.get("general.architecture")
    if not isinstance(architecture, str) or not re.fullmatch("[a-z0-9]+", architecture):
        raise ValueError("Missing/invalid architecture")
    if architecture == "clip" or any(k.startswith("clip.") for k in metadata):
        raise ValueError("Projector is not a standalone language model")
    if metadata.get("general.type", "model") != "model":
        raise ValueError("Not a standalone model")
    if any(k.startswith("split.") for k in metadata):
        raise ValueError("Sharded assets are unsupported")
    alignment = metadata.get("general.alignment", 32)
    if (
        type(alignment) is not int
        or not 8 <= alignment <= 4096
        or alignment % 8
        or kinds.get("general.alignment", 4) != 4
    ):
        raise ValueError("Invalid GGUF alignment")
    ranges = []
    names = set()
    quantized = False
    for _ in range(tensors):
        name = reader.text(64)
        if not name or name in names:
            raise ValueError("Invalid/duplicate tensor name")
        names.add(name)
        dimensions = reader.number("I")
        if not 1 <= dimensions <= 4:
            raise ValueError("Invalid tensor dimensions")
        shape = [reader.number("Q") for _ in range(dimensions)]
        if any(not 0 < n <= 2**32 for n in shape):
            raise ValueError("Invalid tensor shape")
        kind, offset = reader.number("I"), reader.number("Q")
        if kind not in LAYOUTS:
            raise ValueError("Unsupported tensor layout")
        block, width = LAYOUTS[kind]
        quantized |= block > 1
        if shape[0] % block or offset % alignment:
            raise ValueError("Invalid tensor block/alignment")
        length = math.prod(shape) // block * width
        ranges.append((offset, offset + length))
    if quantized and (
        kinds.get("general.quantization_version") != 4
        or metadata["general.quantization_version"] <= 0
    ):
        raise ValueError("Missing quantization version")
    start = (stream.tell() + alignment - 1) // alignment * alignment
    previous = 0
    for offset, end in sorted(ranges):
        if offset < previous or start + end > size:
            raise ValueError("Overlapping/incomplete GGUF tensors")
        previous = end
    for key in ("general.name", "general.license"):
        if key in metadata and (kinds[key] != 8 or len(metadata[key]) > 512):
            raise ValueError("Invalid descriptive metadata")
    quantization = metadata.get("general.file_type")
    if quantization is not None and kinds["general.file_type"] != 4:
        raise ValueError("Invalid file type")
    return GGUFMetadata(
        architecture,
        metadata.get("general.name"),
        quantization,
        metadata.get("general.license"),
        tensors,
    )


def read_context_facts(stream: BinaryIO) -> dict:
    """Return the ``<architecture>.*`` metadata that sizes a context window.

    Reads only the key/value header, keeping short per-layer arrays such as
    ``attention.head_count_kv`` and ``attention.sliding_window_pattern``. Keys
    are returned without the architecture prefix. Raises ValueError on a
    malformed header; the caller decides what an unreadable model means.
    """
    reader = Reader(stream, keep_arrays=True)
    if reader.read(4) != b"GGUF" or reader.number("I") not in (2, 3):
        raise ValueError("Unsupported GGUF magic/version")
    _tensors, entries = reader.number("Q"), reader.number("Q")
    if entries > MAX_ITEMS:
        raise ValueError("Invalid GGUF counts")
    metadata = {}
    for _ in range(entries):
        key = reader.text()
        metadata[key] = reader.value(reader.number("I"))
    architecture = metadata.get("general.architecture")
    if not isinstance(architecture, str):
        raise ValueError("Missing/invalid architecture")
    prefix = architecture + "."
    return {k[len(prefix) :]: v for k, v in metadata.items() if k.startswith(prefix)}
