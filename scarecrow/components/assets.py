"""Reference explicit existing assets; only injected owner receipts prove loading."""

from __future__ import annotations

import hashlib
import os
import re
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
    shards: tuple[str, ...] = ()

    @property
    def load_verified(self) -> bool:
        return False


def inspect_asset(
    path: Path | str, *, progress: Callable[[str], None] = lambda _: None
) -> Asset:
    """Inspect one explicitly named model, including its complete shard set."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("An explicit absolute asset path is required")
    progress("Inspecting GGUF metadata")
    metadata, files = _inspect_shard_set(path, progress)
    if len(files) == 1:
        return Asset(str(path), files[0][1], files[0][2], metadata)

    digest = hashlib.sha256()
    total_size = 0
    shard_paths = []
    for shard_path, shard_digest, shard_size in files:
        encoded_name = shard_path.name.encode("utf-8")
        digest.update(len(encoded_name).to_bytes(4, "big"))
        digest.update(encoded_name)
        digest.update(shard_size.to_bytes(8, "big"))
        digest.update(bytes.fromhex(shard_digest))
        total_size += shard_size
        shard_paths.append(str(shard_path))
    if total_size > 64 * 1024**3:
        raise ValueError("Invalid asset size/type")
    return Asset(
        str(path), digest.hexdigest(), total_size, metadata, tuple(shard_paths[1:])
    )


def inspect_asset_metadata(path: Path | str) -> GGUFMetadata:
    """Validate shard completeness and structure without hashing model weights."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("An explicit absolute asset path is required")
    metadata, files = _inspect_shard_set(path, lambda _: None, hash_files=False)
    if sum(file_size for _, _, file_size in files) > 64 * 1024**3:
        raise ValueError("Invalid asset size/type")
    return metadata


def inspect_gguf_metadata(path: Path | str) -> GGUFMetadata:
    """Read one GGUF header for runtime dispatch without claiming full selection."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("An explicit absolute asset path is required")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 64 * 1024**3:
            raise ValueError("Invalid asset size/type")
        metadata = inspect_metadata(stream, before.st_size)
        after = os.fstat(stream.fileno())
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("Asset changed during inspection")
    return metadata


def _inspect_shard_set(path: Path, progress, *, hash_files: bool = True):
    """Inspect and hash the exact ordered files named by GGUF split metadata."""

    def fingerprint(value):
        return (
            value.st_dev,
            value.st_ino,
            value.st_size,
            value.st_mtime_ns,
            value.st_ctime_ns,
        )

    def inspect_one(shard_path):
        with shard_path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or not 0 < before.st_size <= 64 * 1024**3
            ):
                raise ValueError("Invalid asset size/type")
            shard_metadata = inspect_metadata(stream, before.st_size)
            if hash_files:
                stream.seek(0)
                part_digest = hashlib.sha256()
                remaining = before.st_size
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("Asset changed during inspection")
                    remaining -= len(chunk)
                    part_digest.update(chunk)
                    progress("Verifying asset content")
            else:
                part_digest = None
            after = os.fstat(stream.fileno())
        try:
            current = shard_path.stat()
        except OSError as exc:
            raise ValueError("Asset changed during inspection") from exc
        if fingerprint(before) != fingerprint(after) or fingerprint(
            before
        ) != fingerprint(current):
            raise ValueError("Asset changed during inspection")
        return (
            shard_metadata,
            part_digest.hexdigest() if part_digest is not None else None,
            before.st_size,
        )

    first_metadata, first_digest, first_size = inspect_one(path)
    if first_metadata.split_count == 1:
        return first_metadata, [(path, first_digest, first_size)]

    match = re.fullmatch(r"(.+)-(\d{5})-of-(\d{5})\.gguf", path.name)
    if (
        match is None
        or int(match.group(2)) != 1
        or int(match.group(3)) != first_metadata.split_count
        or first_metadata.split_index != 0
    ):
        raise ValueError("Select the first GGUF shard with its complete shard set")

    files = [(path, first_digest, first_size)]
    total_tensors = first_metadata.tensor_count
    for index in range(2, first_metadata.split_count + 1):
        shard_path = path.with_name(
            f"{match.group(1)}-{index:05d}-of-{match.group(3)}.gguf"
        )
        shard_metadata, shard_digest, shard_size = inspect_one(shard_path)
        if (
            shard_metadata.split_index != index - 1
            or shard_metadata.split_count != first_metadata.split_count
            or shard_metadata.total_tensor_count != first_metadata.total_tensor_count
            or (
                shard_metadata.architecture
                and shard_metadata.architecture != first_metadata.architecture
            )
            or (
                shard_metadata.name is not None
                and shard_metadata.name != first_metadata.name
            )
            or (
                shard_metadata.quantization is not None
                and shard_metadata.quantization != first_metadata.quantization
            )
            or (
                shard_metadata.license is not None
                and shard_metadata.license != first_metadata.license
            )
        ):
            raise ValueError("Inconsistent GGUF shard set")
        total_tensors += shard_metadata.tensor_count
        files.append((shard_path, shard_digest, shard_size))
    if total_tensors != first_metadata.total_tensor_count:
        raise ValueError("Incomplete GGUF tensor set")
    if sum(size for _, _, size in files) > 64 * 1024**3:
        raise ValueError("Invalid asset size/type")
    return first_metadata, files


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
