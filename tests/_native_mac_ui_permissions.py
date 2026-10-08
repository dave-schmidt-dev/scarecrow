"""Headless fixtures for signed-product relocation and finite milestone gating."""

import plistlib
from pathlib import Path


def seed_products(root, ui):
    """Create the observed Xcode descriptor shape with synthetic owned products."""
    cache = root / ".build/native-ui-derived-data"
    products = cache / "Build/Products"
    dependencies = [
        "Debug/ScarecrowMacUIFixture.app",
        "Debug/ScarecrowMacUITests-Runner.app",
        "Debug/ScarecrowMacUITests-Runner.app/Contents/PlugIns/ScarecrowMacUITests.xctest",
        "Debug/ScarecrowShared.framework",
    ]
    for name, identity in zip(
        dependencies[:2],
        [ui.FIXTURE_ID, "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner"],
        strict=True,
    ):
        info = products / name / "Contents/Info.plist"
        info.parent.mkdir(parents=True, exist_ok=True)
        info.write_bytes(plistlib.dumps({"CFBundleIdentifier": identity}))
    (products / dependencies[2]).mkdir(parents=True, exist_ok=True)
    framework = products / dependencies[3]
    (framework / "Versions/A").mkdir(parents=True, exist_ok=True)
    (framework / "Versions/A/ScarecrowShared").write_bytes(b"signed-copy-probe")
    (framework / "Versions/Current").symlink_to("A")
    (framework / "ScarecrowShared").symlink_to("Versions/Current/ScarecrowShared")
    target = {
        "BlueprintName": ui.SCHEME,
        "IsUITestBundle": True,
        "TestBundlePath": "__TESTHOST__/Contents/PlugIns/ScarecrowMacUITests.xctest",
        "TestHostPath": "__TESTROOT__/" + dependencies[1],
        "UITargetAppPath": "__TESTROOT__/" + dependencies[0],
        "DependentProductPaths": ["__TESTROOT__/" + name for name in dependencies],
        "EnvironmentVariables": {},
    }
    descriptor = products / (ui.SCHEME + "_macosx27.0-arm64.xctestrun")
    descriptor.write_bytes(plistlib.dumps({ui.SCHEME: target}))
    return cache, descriptor


def assert_relocatable_products(ui, tmp_path, monkeypatch):
    """Exercise copies, internal symlink retention, and fail-closed ownership."""
    import pytest

    cache, descriptor = seed_products(tmp_path / "Documents/project", ui)
    original = descriptor.read_bytes()
    copied = ui.stage_test_products(cache, tmp_path / "staging")
    assert copied.read_bytes() == original
    products = copied.parent
    assert "Documents" not in str(products)
    framework = products / "Debug/ScarecrowShared.framework"
    assert (framework / "Versions/Current").is_symlink()
    assert (framework / "ScarecrowShared").read_bytes() == b"signed-copy-probe"
    assert ui.fixture_product(tmp_path / "staging", tmp_path / "staging").is_dir()
    assert descriptor.read_bytes() == original
    data = plistlib.loads(original)
    data[ui.SCHEME]["TestHostPath"] = str(tmp_path / "Documents/foreign.app")
    descriptor.write_bytes(plistlib.dumps(data))
    with pytest.raises(SystemExit, match="Documents-bound"):
        ui.stage_test_products(cache, tmp_path / "rejected-documents")
    data[ui.SCHEME]["TestHostPath"] = "__TESTROOT__/Debug/foreign.app"
    descriptor.write_bytes(plistlib.dumps(data))
    with pytest.raises(SystemExit, match="foreign or nonrelocatable"):
        ui.stage_test_products(cache, tmp_path / "rejected-foreign")
    descriptor.write_bytes(original)
    source = cache / "Build/Products/Debug/ScarecrowShared.framework"
    (source / "escape").symlink_to(tmp_path)
    with pytest.raises(SystemExit, match="escaping bundle symlink"):
        ui.stage_test_products(cache, tmp_path / "rejected-symlink")
    (source / "escape").unlink()
    descriptor.with_name("ScarecrowMacUITests_macosx27.0-x86_64.xctestrun").write_bytes(
        original
    )
    with pytest.raises(SystemExit, match="exactly one"):
        ui.stage_test_products(cache, tmp_path / "rejected-ambiguous")

    from types import SimpleNamespace

    account = tmp_path / "account"
    documents = account / "Documents"
    documents.mkdir(parents=True)
    monkeypatch.setattr(
        ui.pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(account))
    )
    with pytest.raises(SystemExit, match="outside the account Documents"):
        ui.stage_test_products(cache, documents / "staging")
    redirect = tmp_path / "redirected-temp"
    redirect.symlink_to(documents, target_is_directory=True)
    with pytest.raises(SystemExit, match="outside the account Documents"):
        ui.stage_test_products(cache, redirect / "staging")
    monkeypatch.setenv("TMPDIR", str(documents))
    monkeypatch.setattr(ui.tempfile, "tempdir", None)
    commands = []
    with pytest.raises(SystemExit, match="outside the account Documents"):
        ui.run_mac_ui_tests(
            tmp_path / "Documents/project",
            run=lambda command, **_: commands.append(command),
            progress=lambda _: None,
            xcode_timeout=17,
        )
    assert not any("test-without-building" in call for call in commands)
    assert not list(documents.glob("scarecrow-ui-products-*"))


def observe_staged_launch(command, ui, cache):
    """Inspect the actual constructed launch command while replacing UI execution."""
    assert command[:2] == ["xcodebuild", "test-without-building"]
    assert "-project" not in command
    assert Path(command[command.index("-derivedDataPath") + 1]) == cache
    assert not any(flag in command for flag in ("-debugger", "-disable-debugger"))
    descriptor = Path(command[command.index("-xctestrun") + 1])
    data = plistlib.loads(descriptor.read_bytes())[ui.SCHEME]
    assert "IsTestHostDebuggable" not in data
    environment = data["EnvironmentVariables"]
    staging = Path(environment["SCARECROW_UI_DERIVED_DATA"])
    product = Path(environment["SCARECROW_UI_FIXTURE_APP"])
    assert product.is_relative_to(staging) and "Documents" not in str(product)
    assert staging.name.startswith("scarecrow-ui-products-")
    assert product == ui.fixture_product(staging, staging)
    assert len([x for x in command if x.startswith("-only-testing:")]) == len(ui.CASES)
    return staging
