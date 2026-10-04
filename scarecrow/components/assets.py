"""Reference explicit existing assets; only injected owner receipts prove loading."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .gguf_metadata import GGUFMetadata, inspect_metadata


@dataclass(frozen=True)
class Asset:
    """Immutable content-bound reference, independent of configured/loaded state."""

    path: str
    sha256: str
    size: int
    metadata: GGUFMetadata

    @property
    def load_verified(self) -> bool:
        return False


def inspect_asset(
    path: Path | str, *, progress: Callable[[str], None] = lambda _: None
) -> Asset:
    """Inspect one named regular file without scanning, copying or loading it."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("An explicit absolute asset path is required")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Asset must be a regular file")
    progress("Inspecting GGUF metadata")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 64 * 1024**3:
            raise ValueError("Invalid asset size/type")
        metadata = inspect_metadata(stream, before.st_size)
        stream.seek(0)
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError("Asset changed during inspection")
            remaining -= len(chunk)
            digest.update(chunk)
            progress("Verifying asset content")
        after = os.fstat(stream.fileno())
    current = path.stat()

    def fingerprint(s):
        return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)

    if fingerprint(before) != fingerprint(after) or fingerprint(before) != fingerprint(
        current
    ):
        raise ValueError("Asset changed during inspection")
    return Asset(str(path), digest.hexdigest(), before.st_size, metadata)


@dataclass(frozen=True)
class LoadReceipt:
    """Explicit owner evidence; synthetic provenance is retained in storage/UI."""

    owner_id: str
    asset_sha256: str
    runtime: str
    synthetic: bool


class ProcessingOwner(Protocol):
    """Injected canonical owner seam; this module creates no processing owner."""

    owner_id: str

    def verify(self, asset: Asset, progress: Callable[[str], None]) -> LoadReceipt: ...


def verify_with_owner(
    asset: Asset, owner: ProcessingOwner, progress: Callable[[str], None]
) -> LoadReceipt:
    """Bind an explicit compatibility receipt to an unchanged named asset."""
    if inspect_asset(asset.path, progress=progress) != asset:
        raise ValueError("Asset changed before owner verification")
    progress("Waiting for processing owner receipt")
    receipt = owner.verify(asset, progress)
    if (
        not isinstance(receipt, LoadReceipt)
        or receipt.owner_id != owner.owner_id
        or not receipt.owner_id
        or receipt.asset_sha256 != asset.sha256
        or not receipt.runtime
        or type(receipt.synthetic) is not bool
    ):
        raise ValueError("Invalid processing owner receipt")
    if inspect_asset(asset.path, progress=progress) != asset:
        raise ValueError("Asset changed during owner verification")
    return receipt
