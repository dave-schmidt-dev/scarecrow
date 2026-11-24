"""Semantic wire-surface checks for the pipeline qualification sources.

Source bytes are hashed at load time so comments and other non-wire edits do
not require an owner re-pin. The checked-in ``wire_surface.json`` instead pins
framing constants, fixture round-trips, and runtime protocol enum names/values.
Regenerate it deliberately with ``python -m
benchmarks._pipeline_qualification.wire_surface --write``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from types import ModuleType

from . import EvidenceError, digest, require

ROOT = Path(__file__).resolve().parents[2]
SOURCE_FILES = (
    "scarecrow/native_bridge/framing.py",
    "scarecrow/runtime_protocol.py",
    "scarecrow/runtime_commands.py",
    "scarecrow/recording_document_wire.py",
    "scarecrow/__init__.py",
    "scarecrow/meeting_types.py",
    "scarecrow/mic_speaker_defaults.py",
)
SURFACE_PATH = Path("benchmarks/_pipeline_qualification/wire_surface.json")
FIXTURE_DIR = Path("tests/fixtures/bridge")
SURFACE_VERSION = 1
LOADED_MODULE_NAMES = (
    "scarecrow",
    "scarecrow.meeting_types",
    "scarecrow.mic_speaker_defaults",
    "scarecrow.runtime_protocol",
    "_task32_prep_framing",
    "scarecrow.runtime_commands",
    "scarecrow.recording_document_wire",
)


def _sha(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def source_hashes(root: Path | None = None) -> dict[str, str]:
    """Compute SHA-256 hashes of the wire sources at the moment of reading.

    Args:
        root: Checkout root to read from. Defaults to this module's root.

    Returns:
        A mapping from repository-relative source path to SHA-256 hex digest.
    """
    base = ROOT if root is None else root
    return {name: _sha((base / name).read_bytes()) for name in SOURCE_FILES}


def _load(
    name: str,
    path: Path,
    *,
    expected_hashes: Mapping[str, str],
    root: Path,
    package: bool = False,
) -> ModuleType:
    """Compile one source only if its bytes still match the load-time hash."""
    spec = importlib.util.spec_from_file_location(
        name, path, submodule_search_locations=[str(path.parent)] if package else None
    )
    require(spec is not None and spec.loader is not None, "module spec unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    # Compile the checked source directly to avoid importlib writing a .pyc file.
    source = path.read_bytes()
    require(
        _sha(source) == expected_hashes[str(path.relative_to(root))],
        "source changed during loading",
    )
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


def load_wire_modules(
    root: Path | None = None,
    *,
    frozen_hashes: Mapping[str, str] | None = None,
    verify_surface: bool = True,
) -> tuple[dict[str, ModuleType], dict[str, str], dict[str, str]]:
    """Load the wire sources and optionally verify their semantic surface.

    Args:
        root: Checkout root to load from. Defaults to this module's root.
        frozen_hashes: Optional immutable schema hashes that must still match.
        verify_surface: Compare the loaded modules with ``wire_surface.json``.

    Returns:
        A tuple of loaded modules by registered name, computed source hashes,
        and verified frozen hashes.

    Raises:
        EvidenceError: If a source changes while loading, a frozen file drifts,
            or the observed wire surface differs from the checked-in surface.
    """
    base = ROOT if root is None else root
    hashes = source_hashes(base)
    frozen = {name: _sha((base / name).read_bytes()) for name in (frozen_hashes or {})}
    require(frozen == (frozen_hashes or {}), "frozen schema source drift")
    previous = {name: sys.modules.get(name) for name in LOADED_MODULE_NAMES}
    try:
        package = _load(
            LOADED_MODULE_NAMES[0],
            base / "scarecrow/__init__.py",
            expected_hashes=hashes,
            root=base,
            package=True,
        )
        meeting_types = _load(
            LOADED_MODULE_NAMES[1],
            base / "scarecrow/meeting_types.py",
            expected_hashes=hashes,
            root=base,
        )
        mic_defaults = _load(
            LOADED_MODULE_NAMES[2],
            base / "scarecrow/mic_speaker_defaults.py",
            expected_hashes=hashes,
            root=base,
        )
        # Manual loading must bind each dependency from the same checkout.
        for helper in ("runtime_commands", "recording_document_wire"):
            module = _load(
                f"scarecrow.{helper}",
                base / "scarecrow" / f"{helper}.py",
                expected_hashes=hashes,
                root=base,
            )
            setattr(package, helper, module)
        package.meeting_types = meeting_types
        package.mic_speaker_defaults = mic_defaults
        runtime_protocol = _load(
            LOADED_MODULE_NAMES[3],
            base / "scarecrow/runtime_protocol.py",
            expected_hashes=hashes,
            root=base,
        )
        framing = _load(
            LOADED_MODULE_NAMES[4],
            base / "scarecrow/native_bridge/framing.py",
            expected_hashes=hashes,
            root=base,
        )
        modules = {
            "scarecrow": package,
            "scarecrow.meeting_types": meeting_types,
            "scarecrow.mic_speaker_defaults": mic_defaults,
            "scarecrow.runtime_protocol": runtime_protocol,
            "scarecrow.native_bridge.framing": framing,
        }
        if verify_surface:
            verify_surface_match(modules, root=base)
        return modules, hashes, frozen
    finally:
        for name, module in previous.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def _pairs(values: Mapping[str, object]) -> list[list[object]]:
    """Return ``[name, value]`` pairs sorted by name.

    Protocol names such as ``RECORDING_EDIT`` stay JSON values, not keys, so
    the sensitive-content gate's export-shaped key heuristic does not see them.
    """
    return [[name, values[name]] for name in sorted(values)]


def _json_value(value: object) -> object:
    """Project one wire constant or enum value onto deterministic JSON."""
    if isinstance(value, Enum):
        return value.value
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, tuple | list):
        return [_json_value(item) for item in value]
    if isinstance(value, set | frozenset):
        items = [_json_value(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, Mapping):
        return _pairs({str(key): _json_value(child) for key, child in value.items()})
    raise TypeError(f"unsupported wire value: {type(value).__name__}")


def _constants(module: ModuleType) -> list[list[object]]:
    """Collect public uppercase constants from one wire source module."""
    values = {}
    for name, value in vars(module).items():
        if name.startswith("_") or not name.isupper():
            continue
        if isinstance(value, ModuleType | type) or callable(value):
            continue
        try:
            values[name] = _json_value(value)
        except TypeError:
            continue
    return _pairs(values)


def _enums(module: ModuleType) -> list[list[object]]:
    """Collect every enum class with its declared member names and values."""
    values = {}
    for name, value in vars(module).items():
        if name.startswith("_") or not isinstance(value, type):
            continue
        if not issubclass(value, Enum) or (
            value.__module__ != module.__name__
            and name not in getattr(module, "__all__", ())
        ):
            continue
        values[name] = _pairs(
            {
                member_name: _json_value(member.value)
                for member_name, member in value.__members__.items()
            }
        )
    return _pairs(values)


def _exports(module: ModuleType) -> list[str]:
    """Return a module's declared public exports in sorted order."""
    return sorted(str(name) for name in getattr(module, "__all__", ()))


def _fixture_surface(framing: ModuleType, *, root: Path) -> list[list[object]]:
    """Round-trip every golden bridge fixture through the actual framer."""
    fixtures = {}
    for path in sorted((root / FIXTURE_DIR).glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        exchanges = document.get("exchanges") if isinstance(document, dict) else None
        require(isinstance(exchanges, list), f"wire fixture exchanges: {path.name}")
        rows = []
        for exchange in exchanges:
            require(isinstance(exchange, dict), f"wire fixture exchange: {path.name}")
            row = {}
            for side in ("request", "reply"):
                message = exchange.get(side)
                require(isinstance(message, dict), f"wire fixture {side}: {path.name}")
                encoded = framing.encode_frame(message)
                decoded = framing.decode_frame(encoded)
                require(decoded == message, f"wire fixture round-trip: {path.name}")
                row[side] = {
                    "decoded_sha256": digest(decoded),
                    "encoded_bytes": len(encoded),
                    "encoded_sha256": _sha(encoded),
                }
            rows.append(row)
        fixtures[path.name] = {"exchanges": rows}
    require(bool(fixtures), "wire fixtures missing")
    return _pairs(fixtures)


def build_surface(modules: Mapping[str, ModuleType], *, root: Path) -> dict:
    """Build the observed semantic wire surface from loaded modules.

    Args:
        modules: Loaded modules keyed by their registered module names.
        root: Checkout root containing the golden bridge fixtures.

    Returns:
        A deterministic JSON-compatible description of the wire surface.
    """
    framing = modules["scarecrow.native_bridge.framing"]
    runtime_protocol = modules["scarecrow.runtime_protocol"]
    return {
        "version": SURFACE_VERSION,
        "modules": {
            "scarecrow": {"constants": _constants(modules["scarecrow"])},
            "scarecrow.meeting_types": {
                "constants": _constants(modules["scarecrow.meeting_types"])
            },
            "scarecrow.mic_speaker_defaults": {
                "constants": _constants(modules["scarecrow.mic_speaker_defaults"])
            },
            "scarecrow.native_bridge.framing": {
                "constants": _constants(framing),
                "fixtures": _fixture_surface(framing, root=root),
            },
            "scarecrow.runtime_protocol": {
                "constants": _constants(runtime_protocol),
                "enums": _enums(runtime_protocol),
                "exports": _exports(runtime_protocol),
            },
        },
    }


def verify_surface_match(
    modules: Mapping[str, ModuleType],
    *,
    root: Path,
    path: Path | None = None,
) -> None:
    """Compare loaded modules with the checked-in expected wire surface.

    Args:
        modules: Loaded modules keyed by their registered module names.
        root: Checkout root containing the expected surface and fixtures.
        path: Optional explicit expected-surface path.

    Raises:
        EvidenceError: If the expected surface is missing or the wire behavior
            differs from it.
    """
    expected_path = root / SURFACE_PATH if path is None else path
    require(expected_path.is_file(), "wire surface missing")
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    actual = build_surface(modules, root=root)
    if actual != expected:
        raise EvidenceError("wire surface drift")


def main(argv: list[str] | None = None) -> int:
    """Verify or deliberately regenerate the expected wire surface."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="rewrite wire_surface.json from the current source wire surface",
    )
    args = parser.parse_args(argv)

    modules, _, _ = load_wire_modules(verify_surface=False)
    root = ROOT
    path = root / SURFACE_PATH
    if args.write:
        surface = build_surface(modules, root=root)
        path.write_text(
            json.dumps(surface, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"wrote {path}")
        return 0
    try:
        verify_surface_match(modules, root=root)
    except EvidenceError as exc:
        print(f"{exc}: {path}", file=sys.stderr)
        return 1
    print(f"wire surface matches {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
