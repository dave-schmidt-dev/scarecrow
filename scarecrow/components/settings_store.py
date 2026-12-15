"""Guarded project-contained model references, with immutable admission snapshots."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from ..atomic_io import atomic_write_bytes
from .assets import Asset, LoadReceipt, inspect_asset
from .gguf_metadata import GGUFMetadata


def _loads(raw: bytes) -> object:
    """Parse a settings file, reporting any parser failure as ``ValueError``.

    Deeply nested JSON raises ``RecursionError`` inside the standard parser and
    fits in the size limit, so every reader maps it to the invalid-settings error
    its callers already handle.
    """
    try:
        return json.loads(raw)
    except RecursionError as exc:
        raise ValueError("Settings are nested too deeply") from exc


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
        value = _loads(raw)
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
            fields["shards"] = tuple(fields.get("shards", ()))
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
        # Inspection, flock and staging precede the caller's short fence.
        atomic_write_bytes(
            self.path,
            data,
            mode=0o600,
            publish=(lambda: publication(selection)) if publication else None,
        )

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
        data = _loads(raw)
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
            atomic_write_bytes(self.template_path, data, mode=0o600)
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
        data = _loads(raw)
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
            atomic_write_bytes(self.connection_path, data, mode=0o600)
            return revision + 1

    @property
    def transcription_model_path(self) -> Path:
        return self.root / "transcription-model.json"

    def transcription_model_snapshot(self, *, lock: bool = True) -> tuple[int, str]:
        """Return ``(revision, key)``; unknown values resolve to Parakeet 1.1B.

        Args:
            lock: Take the store lock. ``False`` reads the atomically replaced
                file without creating the state directory (used at startup).
        """
        if not lock:
            revision, resolved, _raw = self._read_transcription_model()
            return revision, resolved
        with self._locked():
            revision, resolved, _raw = self._read_transcription_model()
            return revision, resolved

    def _read_transcription_model(self) -> tuple[int, str, object]:
        from scarecrow.transcription_models import (
            DEFAULT_TRANSCRIPTION_MODEL_KEY,
            resolve_transcription_model_key,
        )

        # O_NONBLOCK: opening a FIFO with no writer must not hang Start. The
        # type check below rejects anything that is not a regular file, and the
        # callers keep the last good selection when this raises.
        try:
            descriptor = os.open(
                self.transcription_model_path,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            )
        except FileNotFoundError:
            return 0, DEFAULT_TRANSCRIPTION_MODEL_KEY, DEFAULT_TRANSCRIPTION_MODEL_KEY
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Transcription model settings are not a regular file")
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("Transcription model settings exceed capacity")
        data = _loads(raw)
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise ValueError("Unsupported transcription model settings schema")
        revision = data.get("revision")
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid stored transcription model revision")
        stored_key = data.get("key")
        resolved = resolve_transcription_model_key(stored_key)
        return revision, resolved, stored_key

    def save_transcription_model(
        self, key: str, *, expected_revision: int, publication=None
    ) -> int:
        """Persist a validated transcription model key under CAS.

        ``publication`` is an optional context-manager factory called with
        ``(key, new_revision)`` and held around the atomic rename only, so a
        caller can fence the commit (deadline, generation, shutdown).
        """
        from scarecrow.transcription_models import is_known_transcription_model_key

        if type(expected_revision) is not int or not 0 <= expected_revision < 2**53:
            raise ValueError("Invalid expected revision")
        if not is_known_transcription_model_key(key):
            raise ValueError(f"Unknown transcription model key: {key!r}")
        with self._locked():
            revision, _resolved, raw_stored = self._read_transcription_model()
            if revision != expected_revision:
                raise ValueError("Stale settings revision")
            if raw_stored == key:
                return revision
            data = json.dumps(
                {"schema": 1, "revision": revision + 1, "key": key},
                sort_keys=True,
            ).encode()
            atomic_write_bytes(
                self.transcription_model_path,
                data,
                mode=0o600,
                publish=(lambda: publication((key, revision + 1)))
                if publication
                else None,
            )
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
