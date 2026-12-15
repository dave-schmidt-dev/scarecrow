"""Synthetic GGUF fixtures: no model runtime, network, or private input."""

import io
import struct
from dataclasses import replace
from pathlib import Path

import pytest

from scarecrow.components.assets import (
    LoadReceipt,
    inspect_asset,
    verify_with_owner,
)
from scarecrow.components.gguf_metadata import (
    MAX_ARRAY_ITEMS,
    MAX_ARRAY_VALUES,
    MAX_VALUES,
    Reader,
    inspect_metadata,
)
from tests.helpers import suite_test_files


def gguf_bytes(
    *,
    architecture="gemma4",
    extra=None,
    arrays=None,
    kind=0,
    shape=1,
    offset=0,
    payload=b"\0\0\0\0",
):
    """Encode GGUF v3 with one real descriptor and synthetic tensor payload."""

    def text(value):
        raw = value.encode()
        return struct.pack("<Q", len(raw)) + raw

    metadata = {"general.architecture": architecture, **(extra or {})}
    arrays = arrays or {}
    result = b"GGUF" + struct.pack("<IQQ", 3, 1, len(metadata) + len(arrays))
    for key, value in metadata.items():
        result += text(key)
        if isinstance(value, str):
            result += struct.pack("<I", 8) + text(value)
        else:
            result += struct.pack("<II", 4, value)
    formats = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "B"}
    formats.update({10: "Q", 11: "q", 12: "d"})
    for key, (subtype, count) in arrays.items():
        result += text(key) + struct.pack("<IIQ", 9, subtype, count)
        if subtype == 8:
            result += struct.pack("<Q", 0) * count
        elif subtype in formats:
            result += struct.pack("<" + formats[subtype], 0) * count
        else:
            raise ValueError("fixture requires a supported scalar array subtype")
    result += text("token_embd.weight") + struct.pack("<IQIQ", 1, shape, kind, offset)
    result += b"\0" * (-len(result) % 32)
    return result + payload


def test_large_tokenizer_arrays_are_bounded_and_inspected():
    arrays = {
        "tokenizer.ggml.tokens": (8, 262_144),
        "tokenizer.ggml.scores": (6, 262_144),
        "tokenizer.ggml.token_type": (5, 262_144),
        "tokenizer.ggml.merges": (8, 514_906),
    }
    data = gguf_bytes(arrays=arrays)
    metadata = inspect_metadata(io.BytesIO(data), len(data))
    assert metadata.architecture == "gemma4"
    assert len(data) < 64 * 1024 * 1024


def test_gguf_array_limits_reject_oversized_malformed_nested_and_short_values():
    oversized = Reader(io.BytesIO(struct.pack("<IQ", 8, MAX_ARRAY_ITEMS + 1)))
    with pytest.raises(ValueError, match="Invalid GGUF array"):
        oversized.value(9)

    aggregate = Reader(io.BytesIO(struct.pack("<IQ", 8, MAX_ARRAY_ITEMS)))
    aggregate.array_values = MAX_ARRAY_VALUES - MAX_ARRAY_ITEMS + 1
    with pytest.raises(ValueError, match="array value budget"):
        aggregate.value(9)

    malformed = Reader(io.BytesIO(struct.pack("<IQ", 13, 0)))
    with pytest.raises(ValueError, match="Invalid GGUF array"):
        malformed.value(9)

    nested = Reader(io.BytesIO(struct.pack("<IQ", 9, 1) * 6))
    with pytest.raises(ValueError, match="value budget"):
        nested.value(9)

    short = Reader(io.BytesIO(struct.pack("<IQ", 8, 1) + struct.pack("<Q", 4) + b"ab"))
    with pytest.raises(ValueError, match="Incomplete GGUF header"):
        short.value(9)

    value_budget = Reader(io.BytesIO(b"\0"))
    value_budget.items = MAX_VALUES
    with pytest.raises(ValueError, match="value budget"):
        value_budget.value(0)


@pytest.fixture
def asset_path(tmp_path):
    path = tmp_path / "synthetic.gguf"
    path.write_bytes(gguf_bytes())
    return path


def test_metadata_presence_is_not_load_evidence(asset_path):
    asset = inspect_asset(asset_path)
    assert not asset.load_verified
    assert asset.metadata.name is None
    assert asset.metadata.quantization is None
    assert asset.metadata.license is None
    assert asset.size == asset_path.stat().st_size


def test_sharded_asset_hashes_and_validates_every_ordered_part(tmp_path):
    paths = []
    for number in range(3):
        path = tmp_path / f"Qwen4-35B-A3B-Q8_0-{number + 1:05d}-of-00003.gguf"
        path.write_bytes(
            gguf_bytes(
                architecture="qwen4",
                extra={
                    "split.no": number,
                    "split.count": 3,
                    "split.tensors.count": 3,
                },
                payload=bytes([number]) * 4,
            )
        )
        paths.append(path)

    asset = inspect_asset(paths[0])
    assert asset.path == str(paths[0])
    assert asset.shards == tuple(map(str, paths[1:]))
    assert asset.metadata.architecture == "qwen4"
    assert asset.metadata.split_count == 3
    assert asset.metadata.total_tensor_count == 3
    assert asset.size == sum(path.stat().st_size for path in paths)

    paths[1].write_bytes(paths[1].read_bytes()[:-1] + b"x")
    changed = inspect_asset(paths[0])
    assert changed.sha256 != asset.sha256


@pytest.mark.parametrize("missing_number", [1, 2])
def test_sharded_asset_rejects_missing_parts(tmp_path, missing_number):
    for number in range(3):
        if number + 1 == missing_number:
            continue
        path = tmp_path / f"model-{number + 1:05d}-of-00003.gguf"
        path.write_bytes(
            gguf_bytes(
                architecture="qwen4",
                extra={
                    "split.no": number,
                    "split.count": 3,
                    "split.tensors.count": 3,
                },
            )
        )
    first = tmp_path / "model-00001-of-00003.gguf"
    if missing_number == 1:
        first = tmp_path / "model-00002-of-00003.gguf"
    with pytest.raises((FileNotFoundError, ValueError)):
        inspect_asset(first)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"GGUF",
        b"nope" * 20,
        gguf_bytes(architecture="clip"),
        gguf_bytes(extra={"general.type": "adapter"}),
        gguf_bytes(extra={"split.count": 2}),
        gguf_bytes(payload=b""),
        gguf_bytes(offset=32),
        gguf_bytes(kind=4),
        gguf_bytes(shape=0),
        gguf_bytes(kind=2, shape=32, payload=b"\0" * 18),
        gguf_bytes(extra={"general.alignment": 7}),
        gguf_bytes(extra={"general.name": 3}),
    ],
)
def test_reject_invalid_projector_shard_and_incomplete(tmp_path, data):
    path = tmp_path / "innocent.gguf"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        inspect_asset(path)


def test_quantized_block_byte_size(tmp_path):
    path = tmp_path / "misleading-f32.gguf"
    data = gguf_bytes(
        kind=2,
        shape=32,
        payload=b"\0" * 18,
        extra={"general.quantization_version": 2, "general.file_type": 2},
    )
    path.write_bytes(data)
    assert inspect_asset(path).metadata.quantization == 2
    path.write_bytes(data[:-1])
    with pytest.raises(ValueError, match="incomplete"):
        inspect_asset(path)


def test_explicit_owner_receipt_and_synthetic_provenance(asset_path):
    asset = inspect_asset(asset_path)
    progress = []

    class Owner:
        owner_id = "injected-synthetic-owner"

        def verify(self, selected, report):
            report("Synthetic verification complete")
            return LoadReceipt(self.owner_id, selected.sha256, "fixture", True)

    receipt = verify_with_owner(asset, Owner(), progress.append)
    assert receipt.synthetic
    assert "Waiting for processing owner receipt" in progress
    assert not asset.load_verified

    class BadOwner(Owner):
        def verify(self, selected, report):
            return replace(receipt, asset_sha256="0" * 64)

    with pytest.raises(ValueError, match="receipt"):
        verify_with_owner(asset, BadOwner(), progress.append)


def test_changed_asset_during_owner_verification(asset_path):
    asset = inspect_asset(asset_path)

    class Owner:
        owner_id = "fixture"

        def verify(self, selected, report):
            asset_path.write_bytes(gguf_bytes(payload=b"1234"))
            return LoadReceipt(self.owner_id, selected.sha256, "fixture", True)

    with pytest.raises(ValueError, match="changed"):
        verify_with_owner(asset, Owner(), lambda _: None)


def test_changed_during_inspection(asset_path):
    changed = False

    def progress(message):
        nonlocal changed
        if message == "Verifying asset content" and not changed:
            changed = True
            asset_path.write_bytes(gguf_bytes(payload=b"abcd"))

    with pytest.raises(ValueError, match="changed"):
        inspect_asset(asset_path, progress=progress)


def test_no_scan_and_candidate_source():
    import scarecrow.components.assets as assets

    root = Path(__file__).resolve().parents[1]
    assert Path(assets.__file__).resolve().is_relative_to(root)
    manifest = suite_test_files()
    assert len(manifest) == len(set(manifest))
    assert manifest.count("tests/test_component_assets.py") == 1
    assert manifest.count("tests/test_component_settings.py") == 1


def test_native_selection_regressions_execute(tmp_path):
    """Execute production Swift types/client/viewmodel and the native regressions."""
    import shutil
    import subprocess
    import sys

    if sys.platform != "darwin" or not shutil.which("swiftc"):
        pytest.skip("Swift compiler unavailable")
    root = Path(__file__).resolve().parents[1]
    paths = [
        "native/ScarecrowMac/Models/ScarecrowComponentTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowParticipantMetadata.swift",
        "native/ScarecrowMac/Models/ScarecrowParticipantRows.swift",
        "native/ScarecrowMac/Models/ScarecrowMacAnnotations.swift",
        "native/ScarecrowMac/Models/ScarecrowRecordingDocumentTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowRecordingEffectiveSpeaker.swift",
        "native/ScarecrowMac/Models/ScarecrowRecoveredIntervals.swift",
        "native/ScarecrowMac/Models/ScarecrowBridgeAudioControls.swift",
        "native/ScarecrowMac/Models/ScarecrowLiveRecordingTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowLiveSpeakerTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowTranscriptTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowLiveSummary.swift",
        "native/ScarecrowMac/Models/ScarecrowLiveSummaryAttribution.swift",
        "native/ScarecrowMac/Models/ScarecrowLiveSummaryAssembly.swift",
        "native/ScarecrowMac/Models/ScarecrowAgenda.swift",
        "native/ScarecrowMac/Models/ScarecrowSpeakerTurn.swift",
        "native/ScarecrowMac/Models/ScarecrowTranscriptFormat.swift",
        "native/ScarecrowMac/Models/ScarecrowSpeakerDecisionEvidence.swift",
        "native/ScarecrowMac/Models/ScarecrowBridgeFeatureDecode.swift",
        "native/ScarecrowMac/Models/ScarecrowBridgeEventTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowBridgeWireTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowEnrichmentTypes.swift",
        "native/ScarecrowShared/ScarecrowHex.swift",
        "native/ScarecrowMac/Models/ScarecrowRichTranscriptTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowReviewTypes.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeDocumentTransport.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeEnrichmentTransport.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeGGUFSelectionClient.swift",
        "native/ScarecrowMac/Services/ScarecrowComponentClient.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeSummaryTemplateClient.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeConnectionClient.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeTranscriptionModelClient.swift",
        "native/ScarecrowMac/ViewModels/ScarecrowSummaryTemplateViewModel.swift",
        "native/ScarecrowMac/ViewModels/ScarecrowModelConnectionViewModel.swift",
        "native/ScarecrowMac/ViewModels/ScarecrowTranscriptionModelViewModel.swift",
        "native/ScarecrowMac/ViewModels/ScarecrowModelsViewModel.swift",
        "native/ScarecrowMacTests/ScarecrowComponentSelectionTests.swift",
    ]
    parts = []
    for model_path in paths:
        part = (root / model_path).read_text()
        if model_path.endswith("ScarecrowMacAnnotations.swift"):
            # These annotation value types depend only on Foundation; include
            # them for the participant identity model used by speaker choices.
            part = "\n".join(
                line
                for line in part.splitlines()
                if not line.startswith("import ") or line == "import Foundation"
            )
        if model_path.endswith("ScarecrowTranscriptTypes.swift"):
            # Summary delegates to the canonical Foundation elapsed formatter.
            # Telemetry below it belongs to the full AppKit/SwiftUI app graph.
            boundary = "\n@MainActor\npublic final class ScarecrowMacCaptureTelemetry"
            assert part.count(boundary) == 1
            part = part.split(boundary, 1)[0]
            part = "\n".join(
                line
                for line in part.splitlines()
                if not line.startswith("import ") or line == "import Foundation"
            )
        if model_path.endswith("ScarecrowTranscriptFormat.swift"):
            # Include the production Foundation value/validator/display model;
            # its separate recorder extension requires the full AppKit VM graph.
            boundary = "\nextension ScarecrowLocalRecorderViewModel {"
            assert part.count(boundary) == 1
            part = part.split(boundary, 1)[0]
        parts.append(part)
    source = "\n".join(parts)
    source = source.replace("@testable import ScarecrowMac", "")
    # This Foundation-only source closure does not reference shared-module symbols.
    source = source.replace("import ScarecrowShared", "")
    source += """
let suite = XCTestSuite(forTestCaseClass: ScarecrowComponentSelectionTests.self)
suite.run()
precondition(suite.testRun?.executionCount == 5)
precondition(suite.testRun?.hasSucceeded == true)
print("Synthetic Swift selection regressions executed")
"""
    path = tmp_path / "main.swift"
    path.write_text(source)
    binary = tmp_path / "selection-tests"
    platform = subprocess.run(
        ["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-platform-path"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout.strip()
    frameworks = str(Path(platform) / "Developer/Library/Frameworks")
    built = subprocess.run(
        [
            "/usr/bin/swiftc",
            "-I",
            str(Path(platform) / "Developer/usr/lib"),
            "-L",
            str(Path(platform) / "Developer/usr/lib"),
            "-lXCTestSwiftSupport",
            "-Xlinker",
            "-rpath",
            "-Xlinker",
            str(Path(platform) / "Developer/usr/lib"),
            "-F",
            frameworks,
            "-Xlinker",
            "-rpath",
            "-Xlinker",
            frameworks,
            "-module-cache-path",
            str(tmp_path / "module-cache"),
            str(path),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        # A cold module cache on a loaded host (parallel lanes, the Mac gate)
        # has taken over 60 s; the file's 240 s budget still bounds it.
        timeout=180,
    )
    assert built.returncode == 0, built.stderr
    executed = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
    assert executed.returncode == 0, executed.stderr
    assert "Synthetic Swift selection regressions executed" in executed.stdout
