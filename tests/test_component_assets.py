"""Synthetic GGUF fixtures: no model runtime, network, or private input."""

import struct
from dataclasses import replace
from pathlib import Path

import pytest

from scarecrow.components.assets import (
    LoadReceipt,
    inspect_asset,
    verify_with_owner,
)


def gguf_bytes(
    *, architecture="gemma4", extra=None, kind=0, shape=1, offset=0, payload=b"\0\0\0\0"
):
    """Encode GGUF v3 with one real descriptor and synthetic tensor payload."""

    def text(value):
        raw = value.encode()
        return struct.pack("<Q", len(raw)) + raw

    metadata = {"general.architecture": architecture, **(extra or {})}
    result = b"GGUF" + struct.pack("<IQQ", 3, 1, len(metadata))
    for key, value in metadata.items():
        result += text(key)
        if isinstance(value, str):
            result += struct.pack("<I", 8) + text(value)
        else:
            result += struct.pack("<II", 4, value)
    result += text("token_embd.weight") + struct.pack("<IQIQ", 1, shape, kind, offset)
    result += b"\0" * (-len(result) % 32)
    return result + payload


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
    manifest = (
        (root / "scripts/run_test_suite.sh")
        .read_text()
        .split("TEST_FILES=(", 1)[1]
        .split(")", 1)[0]
        .split()
    )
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
        "native/ScarecrowMac/Models/ScarecrowRecordingDocumentTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowBridgeAudioControls.swift",
        "native/ScarecrowMac/Models/ScarecrowLiveRecordingTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowLiveSummary.swift",
        "native/ScarecrowMac/Models/ScarecrowBridgeEventTypes.swift",
        "native/ScarecrowMac/Models/ScarecrowBridgeWireTypes.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeDocumentTransport.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeGGUFSelectionClient.swift",
        "native/ScarecrowMac/Services/ScarecrowComponentClient.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeSummaryTemplateClient.swift",
        "native/ScarecrowMac/Services/ScarecrowBridgeConnectionClient.swift",
        "native/ScarecrowMac/ViewModels/ScarecrowSummaryTemplateViewModel.swift",
        "native/ScarecrowMac/ViewModels/ScarecrowModelConnectionViewModel.swift",
        "native/ScarecrowMac/ViewModels/ScarecrowModelsViewModel.swift",
        "native/ScarecrowMacTests/ScarecrowComponentSelectionTests.swift",
    ]
    source = "\n".join((root / path).read_text() for path in paths)
    source = source.replace("@testable import ScarecrowMac", "")
    # This Foundation-only source closure does not reference shared-module symbols.
    source = source.replace("import ScarecrowShared", "")
    source += """
let suite = XCTestSuite(forTestCaseClass: ScarecrowComponentSelectionTests.self)
suite.run()
precondition(suite.testRun?.executionCount == 3)
precondition(suite.testRun?.hasSucceeded == true)
print("Synthetic Swift selection regressions executed")
"""
    path = tmp_path / "main.swift"
    path.write_text(source)
    binary = tmp_path / "selection-tests"
    platform = subprocess.run(
        ["/usr/bin/xcrun", "--show-sdk-platform-path"],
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
        timeout=60,
    )
    assert built.returncode == 0, built.stderr
    executed = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
    assert executed.returncode == 0, executed.stderr
    assert "Synthetic Swift selection regressions executed" in executed.stdout
