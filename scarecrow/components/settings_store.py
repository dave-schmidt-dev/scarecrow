"""Guarded project-contained model references, with immutable admission snapshots."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path

from .assets import Asset, LoadReceipt, inspect_asset
from .gguf_metadata import GGUFMetadata


@dataclass(frozen=True)
class Selection:
    """A selection never activates a model; receipts have separate provenance."""

    revision: int = 0
    asset: Asset | None = None
    receipt: LoadReceipt | None = None
    invalidated: bool = False

    @property
    def load_verified(self) -> bool:
        return self.receipt is not None and not self.invalidated


class SettingsStore:
    """Revision guard and atomic persistence under an explicitly injected root."""

    def __init__(self, *, project_root: Path, state_root: Path):
        project = project_root.resolve()
        state = state_root.resolve()
        if state == project or not state.is_relative_to(project):
            raise ValueError("State root must be contained in the injected project")
        self.project = project
        self.root = state
        self.path = state / "component-selection.json"

    @contextmanager
    def _locked(self):
        if self.root.resolve() != self.root or not self.root.is_relative_to(
            self.project
        ):
            raise ValueError("State root changed")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(
            self.root / "component-selection.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _read(self) -> Selection:
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return Selection()
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("Settings exceed capacity")
        value = json.loads(raw)
        if (
            not isinstance(value, dict)
            or set(value) != {"schema", "revision", "asset", "receipt", "invalidated"}
            or type(value["schema"]) is not int
            or value["schema"] != 1
        ):
            raise ValueError("Unsupported settings schema")
        revision, invalidated = value["revision"], value["invalidated"]
        if type(revision) is not int or revision < 0 or type(invalidated) is not bool:
            raise ValueError("Invalid settings revision/state")
        asset = None
        if value["asset"] is not None:
            fields = dict(value["asset"])
            fields["metadata"] = GGUFMetadata(**fields["metadata"])
            asset = Asset(**fields)
            if (
                not Path(asset.path).is_absolute()
                or type(asset.size) is not int
                or asset.size <= 0
                or len(asset.sha256) != 64
                or any(c not in "0123456789abcdef" for c in asset.sha256)
            ):
                raise ValueError("Invalid stored asset")
        receipt = LoadReceipt(**value["receipt"]) if value["receipt"] else None
        if receipt and (
            not asset
            or receipt.asset_sha256 != asset.sha256
            or not receipt.owner_id
            or not receipt.runtime
            or type(receipt.synthetic) is not bool
            or invalidated
        ):
            raise ValueError("Invalid stored receipt")
        return Selection(revision, asset, receipt, invalidated)

    def _write(self, selection: Selection, publication=None) -> None:
        data = json.dumps({"schema": 1, **asdict(selection)}, sort_keys=True).encode()
        if len(data) > 65536:
            raise ValueError("Settings exceed capacity")
        descriptor, name = tempfile.mkstemp(dir=self.root, prefix=".selection-")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Inspection, flock and staging precede the caller's short fence.
            with publication(selection) if publication else nullcontext():
                os.replace(name, self.path)
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)

    def _validated(self, publication=None) -> Selection:
        current = self._read()
        if current.asset and not current.invalidated:
            try:
                unchanged = inspect_asset(current.asset.path) == current.asset
            except (OSError, ValueError):
                unchanged = False
            if not unchanged:
                current = Selection(current.revision + 1, current.asset, None, True)
                self._write(current, publication)
        return current

    def snapshot(self, *, publication=None) -> Selection:
        """Invalidate changed assets durably before reporting or admitting work."""
        with self._locked():
            return self._validated(publication)

    def save(
        self,
        asset: Asset,
        *,
        expected_revision: int,
        receipt: LoadReceipt | None = None,
        publication=None,
    ) -> Selection:
        """Save a reference with CAS semantics, without activating it."""
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("Invalid expected revision")
        if inspect_asset(asset.path) != asset:
            raise ValueError("Asset changed before save")
        if receipt and (
            receipt.asset_sha256 != asset.sha256
            or not receipt.owner_id
            or not receipt.runtime
            or type(receipt.synthetic) is not bool
        ):
            raise ValueError("Receipt does not match asset")
        with self._locked():
            current = self._validated(publication)
            if current.revision != expected_revision:
                raise ValueError("Stale settings revision")
            if current.asset == asset and receipt is None and not current.invalidated:
                return current
            if (
                current.asset == asset
                and current.receipt == receipt
                and not current.invalidated
            ):
                return current
            result = Selection(current.revision + 1, asset, receipt)
            self._write(result, publication)
            return result

    def clear(self, *, expected_revision: int, publication=None) -> Selection:
        """Clear only the saved reference under CAS, preserving admitted snapshots."""
        if type(expected_revision) is not int or not 0 <= expected_revision < 2**53:
            raise ValueError("Invalid expected revision")
        with self._locked():
            # Clearing does not inspect or activate the former asset.
            current = self._read()
            if current.revision != expected_revision:
                raise ValueError("Stale settings revision")
            if (
                current.asset is None
                and current.receipt is None
                and not current.invalidated
            ):
                return current
            result = Selection(current.revision + 1)
            self._write(result, publication)
            return result

    def admit(self) -> Selection:
        """Return a frozen job reference; later selections cannot mutate it."""
        selection = self.snapshot()
        if not selection.asset or selection.invalidated:
            raise ValueError("No unchanged selected asset")
        return selection
