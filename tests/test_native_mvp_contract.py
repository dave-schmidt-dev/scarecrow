#!/usr/bin/env python3
"""Static contract checks for the native MVP foundation."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / "native" / "ScarecrowShared" / "ScarecrowShared.swift"
PROJECT = ROOT / "native" / "ScarecrowMVP.xcodeproj" / "project.pbxproj"
GATE = ROOT / "scripts" / "native_mvp_gate.py"
SHARED_TEST_SCHEME = (
    ROOT
    / "native"
    / "ScarecrowMVP.xcodeproj"
    / "xcshareddata"
    / "xcschemes"
    / "ScarecrowSharedTests.xcscheme"
)
IOS_TEST_SCHEME = SHARED_TEST_SCHEME.with_name("ScarecrowiOSTests.xcscheme")
MAC_TEST_SCHEME = SHARED_TEST_SCHEME.with_name("ScarecrowMacTests.xcscheme")


def test_shared_contract_symbols() -> None:
    source = SHARED.read_text()
    for symbol in (
        "SessionManifestDocument",
        "SessionManifestRecord",
        "SessionChunkRecord",
        "ScarecrowCloudDatabase",
        "ScarecrowCloudError",
        "ScarecrowProgress",
        "ScarecrowSessionUploader",
    ):
        kind = (
            "protocol"
            if symbol == "ScarecrowCloudDatabase"
            else ("enum" if symbol == "ScarecrowCloudError" else "struct")
        )
        assert f"public {kind} {symbol}" in source
    assert '"SessionManifest"' in source and '"SessionChunk"' in source
    assert '"wav-lpcm-16000-mono-int16-le"' in source
    assert '"manifest-\\(sessionID)"' in source
    chunk_name = (
        '"chunk-\\(sessionID)-'
        '\\(manifestDigest.prefix(manifestDigestPrefixLength))-\\(index)"'
    )
    assert chunk_name in source
    for field in (
        "session_id",
        "manifest_digest",
        "manifest",
        "chunk_count",
        "total_bytes",
        '"v"',
        '"n"',
        '"sha256"',
        '"bytes"',
    ):
        assert field in source
    assert "all fields except the derived `chunk_record_name`" in source
    assert "manifestDigestPrefixLength = 16" in source
    assert "sampleRate: Int64 = 16_000" in source
    assert "channelCount: Int64 = 1" in source
    assert "savingChunk" in source and "savingManifest" in source
    assert "database.save(record)" in source
    assert "database.record(for: recordID)" in source
    assert "Data(contentsOf: audioURL" in source
    assert ".write(to: manifestURL, options: .atomic)" in source


def test_project_is_signing_neutral_and_uses_synchronized_groups() -> None:
    project = PROJECT.read_text()
    assert "PBXFileSystemSynchronizedRootGroup" in project
    synchronized = {
        "A00000000000000000000020": "ScarecrowShared",
        "A00000000000000000000021": "ScarecrowSharedTests",
        "A00000000000000000000022": "ScarecrowiOS",
        "A00000000000000000000023": "ScarecrowMac",
        "A00000000000000000000027": "ScarecrowiOSTests",
        "A00000000000000000000028": "ScarecrowMacTests",
    }
    for identifier, target in synchronized.items():
        assert re.search(
            rf"{identifier} /\* {target} \*/ = \{{isa = "
            "PBXFileSystemSynchronizedRootGroup; "
            rf"path = {target};",
            project,
        )
        synchronized_target = (
            f"fileSystemSynchronizedGroups = ({identifier},); name = {target};"
        )
        assert synchronized_target in project

    declared_ids = set(
        re.findall(
            r"^\s*([A-F0-9]{24})(?: /\*.*?\*/)? = \{",
            project,
            re.MULTILINE,
        )
    )
    configuration_lists = re.findall(r"buildConfigurations = \((.*?)\);", project)
    referenced_configurations = {
        identifier
        for configuration_list in configuration_lists
        for identifier in re.findall(r"[A-F0-9]{24}", configuration_list)
    }
    assert referenced_configurations
    assert referenced_configurations <= declared_ids
    for module in (
        "ScarecrowShared",
        "ScarecrowiOS",
        "ScarecrowMac",
        "ScarecrowSharedTests",
        "ScarecrowiOSTests",
        "ScarecrowMacTests",
    ):
        assert f"PRODUCT_MODULE_NAME = {module};" in project
    for bundle_id in (
        "com.zerodelta.scarecrow.ios",
        "com.zerodelta.scarecrow.mac",
        "com.zerodelta.scarecrow.ios.tests",
        "com.zerodelta.scarecrow.mac.tests",
    ):
        assert f"PRODUCT_BUNDLE_IDENTIFIER = {bundle_id};" in project
    assert "IPHONEOS_DEPLOYMENT_TARGET = 17.0" in project
    assert "MACOSX_DEPLOYMENT_TARGET = 14.2" in project
    assert "CODE_SIGNING_ALLOWED = NO" in project
    assert "CODE_SIGNING_REQUIRED = NO" in project


def test_gate_has_finite_timeout_and_project_argument() -> None:
    source = GATE.read_text()
    assert "timeout=" in source and "TimeoutExpired" in source
    assert "DEFAULT_XCODE_TIMEOUT_SECONDS = 600.0" in source
    assert "SIMULATOR_DISCOVERY_TIMEOUT_SECONDS = 30.0" in source
    assert "SCARECROW_NATIVE_XCODE_TIMEOUT_SECONDS" in source
    assert "native gate TIMEOUT" in source
    assert "native gate COMMAND_FAILED" in source
    assert '"-project", str(PROJECT)' in source
    assert '"ScarecrowSharedTests"' in source
    assert '"ScarecrowiOSTests"' in source
    assert "first_available_simulator()" in source
    assert 'if ".SimRuntime.iOS-" not in runtime:' in source
    assert '"ScarecrowMacTests"' in source
    assert '"xcrun", "simctl"' in source
    assert source.count('TemporaryDirectory(prefix="scarecrow-native-mvp-")') == 1
    for scheme_path, target_id, target_name in (
        (SHARED_TEST_SCHEME, "A00000000000000000000063", "ScarecrowSharedTests"),
        (IOS_TEST_SCHEME, "A00000000000000000000064", "ScarecrowiOSTests"),
        (MAC_TEST_SCHEME, "A00000000000000000000065", "ScarecrowMacTests"),
    ):
        scheme = scheme_path.read_text()
        assert target_id in scheme
        assert target_name in scheme
    for mode in ("shared", "ios", "mac", "all"):
        result = subprocess.run(
            ["python3", str(GATE), mode, "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    test_shared_contract_symbols()
    test_project_is_signing_neutral_and_uses_synchronized_groups()
    test_gate_has_finite_timeout_and_project_argument()
    print("native MVP contract checks passed")
