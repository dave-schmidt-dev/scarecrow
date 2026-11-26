"""Static contract: Voices is a Mac-only Settings sibling; shared/iOS stay unchanged."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
NATIVE = ROOT / "native"


def test_shared_settings_cards_unchanged_and_no_voices_there():
    shared = (NATIVE / "ScarecrowShared/ScarecrowDesign.swift").read_text()
    enum = shared[shared.index("enum SettingsCard") : shared.index("settingsCards =")]
    assert re.findall(r"case (\w+)", enum) == [
        "deviceAndTransfer",
        "recordings",
        "access",
    ]
    assert "voices" not in enum.lower()


def test_ios_sources_do_not_reference_voices_settings():
    for path in (NATIVE / "ScarecrowiOS").rglob("*.swift"):
        text = path.read_text()
        assert "ScarecrowMacSettings" not in text and "ScarecrowVoicesView" not in text


def test_sibling_lives_in_new_mac_settings_types_and_screen_composes_it():
    types = (NATIVE / "ScarecrowMac/Models/ScarecrowMacSettingsTypes.swift").read_text()
    assert "enum ScarecrowMacSettingsSibling" in types and "case voices" in types
    screens = (
        NATIVE / "ScarecrowMac/Views/ScarecrowMacContentView+Screens.swift"
    ).read_text()
    assert screens.count("ScarecrowVoicesSettingsHost(") == 1


def test_library_actions_match_python_runtime_actions():
    from scarecrow.native_runtime.people_management import PEOPLE_ACTIONS
    from scarecrow.native_runtime.voice_management import MANAGE_ACTIONS

    types = (NATIVE / "ScarecrowMac/Models/ScarecrowMacSettingsTypes.swift").read_text()
    block = types[types.index("libraryActions") :]
    declared = set(re.findall(r'"(\w+)"', block[: block.index("]")]))
    assert declared == MANAGE_ACTIONS | PEOPLE_ACTIONS


def test_no_parallel_settings_store_and_destructive_actions_send_confirmed_flag():
    view_model = (
        NATIVE / "ScarecrowMac/ViewModels/ScarecrowVoicesViewModel.swift"
    ).read_text()
    assert "UserDefaults" not in view_model and "AppStorage" not in view_model
    assert view_model.count("confirmed: true") >= 4  # remove, reassign, import, confirm
    client = (
        NATIVE / "ScarecrowMac/Services/ScarecrowVoiceLibraryClient.swift"
    ).read_text()
    assert "UserDefaults" not in client


def test_playback_and_confirm_gates_are_wired():
    view_model = (
        NATIVE / "ScarecrowMac/ViewModels/ScarecrowVoicesViewModel.swift"
    ).read_text()
    assert "isRealWireReceipt" in view_model and "incompleteReason" in view_model
