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

    @property
    def template_path(self) -> Path:
        return self.root / "summary-template.json"

    def template_snapshot(self) -> tuple[int, str | None]:
        """Return ``(revision, template)``; no template means the built-in default."""
        with self._locked():
            return self._read_template()

    def _read_template(self) -> tuple[int, str | None]:
        try:
            raw = self.template_path.read_bytes()
        except FileNotFoundError:
            return 0, None
        if len(raw) > 65536:
            raise ValueError("Template settings exceed capacity")
        data = json.loads(raw)
        revision, template = data.get("revision"), data.get("template")
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid stored template revision")
        if template is not None:
            from scarecrow.summarizer.templates import validate_template

            validate_template(template)
        return revision, template

    def save_template(self, template: str | None, *, expected_revision: int) -> int:
        """Persist a validated template (``None`` restores the default) under CAS."""
        if type(expected_revision) is not int or not 0 <= expected_revision < 2**53:
            raise ValueError("Invalid expected revision")
        if template is not None:
            from scarecrow.summarizer.templates import validate_template

            validate_template(template)
        with self._locked():
            revision, current = self._read_template()
            if revision != expected_revision:
                raise ValueError("Stale settings revision")
            if current == template:
                return revision
            data = json.dumps(
                {"schema": 1, "revision": revision + 1, "template": template},
                sort_keys=True,
            ).encode()
            descriptor, name = tempfile.mkstemp(dir=self.root, prefix=".template-")
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.template_path)
            finally:
                Path(name).unlink(missing_ok=True)
            return revision + 1

    @property
    def connection_path(self) -> Path:
        return self.root / "service-connection.json"

    def connection_snapshot(self) -> tuple[int, dict[str, object] | None]:
        """Return ``(revision, connection)``; ``None`` means the embedded default."""
        with self._locked():
            return self._read_connection()

    def _read_connection(self) -> tuple[int, dict[str, object] | None]:
        from .connections import parse_connection

        try:
            raw = self.connection_path.read_bytes()
        except FileNotFoundError:
            return 0, None
        if len(raw) > 65536:
            raise ValueError("Connection settings exceed capacity")
        data = json.loads(raw)
        revision, stored = data.get("revision"), data.get("connection")
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid stored connection revision")
        if stored is not None:
            stored = parse_connection(stored).to_payload()
        return revision, stored

    def save_connection(
        self, connection: dict[str, object] | None, *, expected_revision: int
    ) -> int:
        """Persist a validated loopback connection (``None`` restores the default)."""
        from .connections import parse_connection

        if type(expected_revision) is not int or not 0 <= expected_revision < 2**53:
            raise ValueError("Invalid expected revision")
        if connection is not None:
            connection = parse_connection(connection).to_payload()
        with self._locked():
            revision, current = self._read_connection()
            if revision != expected_revision:
                raise ValueError("Stale settings revision")
            if current == connection:
                return revision
            data = json.dumps(
                {"schema": 1, "revision": revision + 1, "connection": connection},
                sort_keys=True,
            ).encode()
            descriptor, name = tempfile.mkstemp(dir=self.root, prefix=".connection-")
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.connection_path)
            finally:
                Path(name).unlink(missing_ok=True)
            return revision + 1


def default_settings_store(
    project_root: str | Path | None = None, state_root: str | Path | None = None
) -> SettingsStore:
    """Return the store the native bridge saves to.

    Roots resolve as: explicit argument, then env, then the project checkout.
    """
    project = Path(
        project_root
        or os.environ.get("SCARECROW_COMPONENT_PROJECT_ROOT")
        or Path(__file__).resolve().parents[2]
    )
    state = Path(
        state_root
        or os.environ.get("SCARECROW_COMPONENT_STATE_ROOT")
        or project / ".state" / "components"
    )
    return SettingsStore(project_root=project, state_root=state)
