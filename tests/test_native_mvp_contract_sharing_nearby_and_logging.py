"""
Nearby pairing/Bonjour, public device-name redaction, settings-card visual hierarchy,
and device-retrievable shared logging.
"""

import plistlib

from tests._native_mvp_contract_support import (
    DESIGN,
    IOS_NEARBY_SENDER,
    PROJECT,
    ROOT,
    SHARED_DIR,
    configuration_settings,
    ios_app_source,
)
from tests.mac_source import mac_source
from tests.swift_source import shared_nearby_source

MAC_NEARBY_RECEIVER = ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyReceiver.swift"
MAC_NEARBY_PAIRING = (
    ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyPairingServer.swift"
)


SHARED_LOG = SHARED_DIR / "ScarecrowLog.swift"


def test_nearby_pairing_ui_and_bonjour_contract() -> None:
    ios = ios_app_source()
    mac = mac_source()
    project = PROJECT.read_text()
    mac_plist = (ROOT / "native" / "ScarecrowMac-Info.plist").read_text()
    phone_plist = plistlib.loads(
        (ROOT / "native" / "ScarecrowiOS-Info.plist").read_bytes()
    )
    nearby = shared_nearby_source()
    ios_sender_path = ROOT / "native" / "ScarecrowiOS" / "ScarecrowNearbySender.swift"
    ios_sender = ios_sender_path.read_text()
    mac_pairing = MAC_NEARBY_PAIRING.read_text()

    for identifier in (
        "scarecrow.pairing.start",
        "scarecrow.pairingCode",
        "scarecrow.pairing.confirm",
        "scarecrow.pairing.status",
    ):
        assert identifier in ios
        assert identifier in mac
    for service in ("_scarecrow-pair._tcp", "_scarecrow-xfer._tcp"):
        assert service in nearby
        assert service in project
        assert service in mac_plist
        assert service in phone_plist["NSBonjourServices"]
    assert "INFOPLIST_KEY_NSLocalNetworkUsageDescription" in project
    assert phone_plist["NSLocalNetworkUsageDescription"]
    assert phone_plist["NSMicrophoneUsageDescription"]
    assert 'String(format: "%08u", value)' in nearby
    assert "HMAC<SHA256>" in nearby
    assert 'deleteAccounts(prefix: "pair.\\(currentGeneration()).")' in nearby
    assert "public func selectedPair()" in nearby
    assert "ScarecrowBonjourTransferDiscovery()" not in ios
    assert "ScarecrowNearbyPairingClient" in ios_sender
    assert "browser.start(queue: queue)" in ios_sender
    assert ios_sender.count("ScarecrowNearbyParameters.pairing()") == 2
    # One shared framed transport; no per-caller copy of the frame IO.
    shared_framed = (SHARED_DIR / "ScarecrowFramedConnection.swift").read_text()
    assert "ScarecrowNearbyFrameCodec.encode(frame)" in shared_framed
    for caller in (
        ios_sender,
        mac_pairing,
        MAC_NEARBY_RECEIVER.read_text(),
    ):
        assert "ScarecrowFramedConnection(" in caller
        assert "receiveExact" not in caller
    assert "NWListener(using: ScarecrowNearbyParameters.pairing())" in mac_pairing
    assert "private var slot = ScarecrowNearbyPairingSlot()" in mac_pairing
    assert "armLeaseTimer(identifier, connection: connection)" in mac_pairing
    assert "activeConnections" in mac_pairing
    assert "requireOpenWindow()" in mac_pairing
    assert "scenePhase == .active" not in mac
    assert "nearby.setForegroundEligible(phase == .active)" in mac
    assert "nearby.forget(); nearby.startPairing()" in ios
    assert "nearby.forget(); nearby.startPairing()" in mac
    # CLEAR-2: both platforms remove a saved pairing only after a confirmation dialog.
    for source in (ios, mac):
        assert "ScarecrowPairingRemoval.resolve(" in source
        assert "Remove and Re-pair" in source
    assert 'Button("Re-pair") { pendingPairingRemoval = .rePair }' in ios
    assert (
        'Button("Forget Mac", role: .destructive) { pendingPairingRemoval = .forget }'
        in ios
    )
    assert "Declare iOS Bonjour Services" in project
    bonjour_phase = next(
        line for line in project.splitlines() if "Declare iOS Bonjour Services" in line
    )
    assert "TARGET_BUILD_DIR}/${INFOPLIST_PATH}" in bonjour_phase
    assert "plutil -insert NSBonjourServices" in bonjour_phase
    nearby_card = mac[
        mac.index("private var deviceAndTransferCard") : mac.index(
            "private var deviceDetails"
        )
    ]
    assert "if let error = model.errorMessage" not in nearby_card, (
        "A degraded bridge condition must not render a second error card."
    )


def test_public_app_and_paired_device_names_hide_internal_identifiers() -> None:
    """User-facing labels stay stable while pairing identifiers stay internal."""
    mac = mac_source()
    ios = ios_app_source()
    project = PROJECT.read_text()
    mac_plist = (ROOT / "native" / "ScarecrowMac-Info.plist").read_text()

    for key in ("CFBundleName", "CFBundleDisplayName"):
        assert f"<key>{key}</key>\n\t<string>Scarecrow</string>" in mac_plist
    for key in ("NSMicrophoneUsageDescription", "NSAudioCaptureUsageDescription"):
        assert f"<key>{key}</key>\n\t<string>" in mac_plist
    assert (
        "<key>CFBundleExecutable</key>\n\t<string>$(EXECUTABLE_NAME)</string>"
        in mac_plist
    )

    for identifier in ("A00000000000000000000095", "A00000000000000000000096"):
        settings = configuration_settings(project, identifier)
        assert "INFOPLIST_KEY_CFBundleDisplayName = Scarecrow;" in settings
        assert 'PRODUCT_NAME = "$(TARGET_NAME)";' in settings
        assert "PRODUCT_MODULE_NAME = ScarecrowiOS;" in settings
        assert "PRODUCT_BUNDLE_IDENTIFIER = com.zerodelta.scarecrow.ios;" in settings
    assert (
        'TEST_HOST = "$(BUILT_PRODUCTS_DIR)/ScarecrowiOS.app/ScarecrowiOS";' in project
    )
    assert (
        'TEST_HOST = "$(BUILT_PRODUCTS_DIR)/ScarecrowMac.app/Contents/MacOS/'
        'ScarecrowMac";' in project
    )

    mac_card = mac[
        mac.index("private var deviceDetails") : mac.index(
            "private var modelsSettingsCard"
        )
    ]
    ios_card = ios[ios.index("private var deviceAndTransferCard") : ios.index("@main")]
    for label, peer_name, card in (
        ("Paired iPhone", "nearby.peerDisplayName", mac_card),
        ("Paired Mac", "nearby.peerDisplayName", ios_card),
    ):
        assert f'LabeledContent("{label}", value: {peer_name} ?? "Not paired")' in card
        assert "peerInstallID" not in card
        assert ".prefix(" not in card

    shared = shared_nearby_source()
    assert "public static let protocolVersion = 1" in shared
    assert "public static let pairingProtocolVersion = 3" in shared
    assert ".pairingProtocolMismatch" in shared
    assert "peerDisplayName: peer.displayName" in shared
    assert "String(normalized.prefix(80))" in shared
    assert "UIDevice.current.name" not in IOS_NEARBY_SENDER.read_text()
    assert "UIDevice.current.name" in ios
    assert 'Text("This iPhone name")' in ios
    assert 'Text("Shown on your Mac")' in ios
    assert 'Text("Re-pair updates the name on your Mac.")' in ios
    mac_pairing = MAC_NEARBY_PAIRING.read_text()
    assert "Host.current().localizedName" in mac_pairing
    assert "ProcessInfo.processInfo.hostName" in mac_pairing


def test_settings_cards_share_visual_hierarchy_and_keep_platform_content() -> None:
    design = DESIGN.read_text()
    mac = mac_source()
    ios = ios_app_source()

    assert "public enum SettingsCard: CaseIterable, Identifiable, Sendable" in design
    assert "public static let settingsCards = SettingsCard.allCases" in design
    ordered_titles = [
        'case .deviceAndTransfer: return "Device & transfer"',
        'case .recordings: return "Recordings"',
        'case .access: return "Access"',
    ]
    assert all(title in design for title in ordered_titles)

    for source, peer, details_end in (
        (mac, "iPhone", "private var modelsSettingsCard"),
        (ios, "Mac", "func settingsCardTitle"),
    ):
        settings = source[
            source.index("var settingsScreen") : source.index(
                "private func settingsCard(for"
            )
        ]
        if peer == "iPhone":
            # Mac Settings keeps one persistent task selector above one pane.
            assert "ScarecrowSettingsSectionNavigation(" in settings
        else:
            assert "ForEach(Self.settingsCards)" in settings

        card = source[
            source.index("private var deviceAndTransferCard") : source.index(
                "private var deviceDetails"
            )
        ]
        assert "settingsCardTitle(.deviceAndTransfer)" in card
        assert (
            "ScarecrowFont.body"
            if peer == "iPhone"
            else "ScarecrowDesign.Typography.body"
        ) in card
        assert "deviceDetails" in card
        assert "Text(nearby.status)" not in card
        assert 'Button("Confirm")' in card
        assert 'Button("Doesn\u2019t Match", role: .destructive)' in card
        assert 'Button("Re-pair")' in card
        assert f'Button("Forget {peer}", role: .destructive)' in card
        assert card.index('Button("Re-pair")') < card.index(f'Button("Forget {peer}"')
        if peer == "iPhone":
            # Mac only: a system button style paints the OS accent into the
            # warm palette, so this card uses the tokenized style. The
            # destructive pair keeps its role and now reads as destructive too.
            assert ".buttonStyle(.bordered" not in card
            assert "ScarecrowMacActionButtonStyle(emphasis: .prominent)" in card
            assert "ScarecrowMacActionButtonStyle(emphasis: .destructive)" in card
            assert "ScarecrowMacActionButtonStyle()" in card
        else:
            assert ".buttonStyle(.borderedProminent)" in card
            assert ".buttonStyle(.bordered)" in card

        details = source[
            source.index("private var deviceDetails") : source.index(details_end)
        ]
        for label in (f"Paired {peer}", "Connection", "Paired", "Last direct contact"):
            assert f'"{label}"' in details
        assert details.count("LabeledContent") >= 4

        title_helper = source[source.index("func settingsCardTitle") :]
        assert "Image(systemName: card.symbolName)" in title_helper
        assert ".foregroundStyle(Color.scarecrowAccent)" in title_helper
        assert (
            "ScarecrowFont.section"
            if peer == "iPhone"
            else "ScarecrowDesign.Typography.section"
        ) in title_helper
        assert ".foregroundStyle(Color.scarecrowTextPrimary)" in title_helper

    access_card = ios[ios.index("var accessCard") : ios.index("var captureCard")]
    assert "settingsCardTitle(.access)" in access_card
    assert "ScarecrowAccessRow(" in access_card
    assert 'Button("Allow Microphone")' in access_card
    assert 'Text("This iPhone name")' in ios

    library_card = mac[
        mac.index("private var recordingsSettingsCard") : mac.index(
            "private var accessCard"
        )
    ]
    assert "settingsCardTitle(.recordings)" in library_card
    assert 'LabeledContent("Local recordings"' in library_card
    assert 'LabeledContent("Local audio"' in library_card
    assert 'LabeledContent("Folder")' in library_card
    assert 'Button("Choose Folder…")' in library_card
    assert "settingsContentMaxWidth: CGFloat = 660" in mac
    assert ".frame(maxWidth: Self.settingsContentMaxWidth" in mac

    mac_access = mac[
        mac.index("private var accessCard") : mac.index(
            "private var retryRecorderButton"
        )
    ]
    assert "settingsCardTitle(.access)" in mac_access
    assert "ScarecrowMacAccessRow(" in mac_access
    assert 'Button("Retry Recorder")' in mac


def test_shared_logging_is_retrievable_from_a_device() -> None:
    """Both clients must log to a file a device can hand back.

    The unified log alone is not enough: it cannot be pulled from a locked-down
    iPhone without a sysdiagnose, and the empty-capture investigation cost a
    full build-install-record round trip precisely because the app wrote
    nothing durable. The file lives in Application Support because the system
    may purge Caches at exactly the memory pressure worth investigating.
    """
    log = SHARED_LOG.read_text()

    assert "public final class ScarecrowLog" in log
    assert "ScarecrowFileLogSink" in log
    assert "ScarecrowOSLogSink" in log
    assert ".applicationSupportDirectory" in log
    assert ".cachesDirectory" not in log, (
        "Caches is purgeable; a log that vanishes under pressure is not evidence."
    )
    assert 'appendingPathComponent("Logs"' in log
    assert "record.level >= flushLevel || pending.count >= flushThreshold" in log, (
        "Warnings must reach disk before the process can die on them."
    )
    assert "flushLevel: ScarecrowLogLevel = .warning" in log, (
        "The eager-flush floor defaults to warning, so iOS keeps its buffering."
    )

    for client, source, call in (
        ("ios", ios_app_source(), 'ScarecrowLog.bootstrapForApp("ios")'),
        # The Mac flushes INFO too: a stuck Start must leave its lifecycle lines.
        ("mac", mac_source(), 'ScarecrowLog.bootstrapForApp("mac", flushLevel: .info)'),
    ):
        assert call in source, f"The {client} app must install the log sinks at launch."

    # The launch banner is notice-level, below the threshold that flushes
    # eagerly, so it buffers. Observed on the device: the pulled file was zero
    # bytes after a clean launch. A build that crashes before 8 KB accumulates
    # would then be indistinguishable from one that never started -- the banner
    # names the version and build, so it has to be on disk when the app is.
    bootstrap_start = log.index("public static func bootstrapForApp(")
    bootstrap = log[bootstrap_start : log.index("\n    }\n", bootstrap_start)]
    assert "shared.flush()" in bootstrap, (
        "The launch banner must be forced to disk, or a crashing build pulls "
        "back an empty file that cannot even name itself."
    )
    assert "buildStamp(bundle)" in bootstrap, (
        "Version and build are static across a debugging session, so the "
        "banner also needs a per-build stamp to answer 'is this the binary "
        "I just installed?'."
    )

    for config in ("iOS Debug", "iOS Release", "Mac Debug", "Mac Release"):
        settings = PROJECT.read_text()
        start = settings.index(f"/* {config} */")
        block = settings[start : settings.index("}; name =", start)]
        for key in ("MARKETING_VERSION", "CURRENT_PROJECT_VERSION"):
            assert key in block, (
                f"{config} has no {key}, so the launch banner reports '?'."
            )


def test_models_mount_is_mac_only_and_uses_standalone_injected_client() -> None:
    mac = mac_source()
    ios = ios_app_source()
    design = DESIGN.read_text()
    settings = mac[
        mac.index("var settingsScreen") : mac.index(
            "private var appearanceSettingsCard"
        )
    ]
    assert "settingsSectionContent" in settings
    assert "modelsSettingsCard" in settings
    assert "case .models:" in mac
    forwarding = settings[
        settings.index("private var modelsSettingsCard") : settings.index(
            "static func modelsSettingsCard("
        )
    ]
    assert "Self.modelsSettingsCard(model: componentsModel)" in forwarding
    mounted = settings[settings.index("static func modelsSettingsCard(") :]
    assert "model: ScarecrowModelsViewModel" in mounted
    assert "scrollsReadiness: Bool = false" in mounted
    assert (
        "ScarecrowModelsView(model: model, scrollsReadiness: scrollsReadiness)"
        in mounted
    )
    assert 'accessibilityIdentifier("scarecrow.settings.models")' in mounted
    assert ".frame(height: 560)" not in mounted
    assert "componentClient: any ScarecrowComponentServing" in mac
    assert "client: componentClient, configured: configuredComponents" in mac
    assert "ScarecrowModelsView" not in ios
    assert "case models" not in design
    assert "ScarecrowMacActionButtonStyle" in mac


def test_mac_nearby_copy_describes_receiving_and_retained_phone_retry() -> None:
    mac = mac_source()
    receiver = MAC_NEARBY_RECEIVER.read_text()
    model = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "ViewModels"
        / "ScarecrowMacNearbyViewModel.swift"
    ).read_text()
    failure = (
        "Nearby transfer failed. The recording is still on your iPhone. "
        "Retry Nearby from your iPhone."
    )
    events = (
        ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyReceiverEvent.swift"
    ).read_text()
    assert failure in events
    assert "case .failed: return Self.transferFailureStatus" in events
    assert "onStatus(.failed(error: error.localizedDescription))" in receiver
    # Transfer activity follows typed events, never status-text matching.
    assert "event.transferActivity" in model
    assert 'case "Receiving direct recording"' not in model
    assert "Receives recordings from your paired iPhone over Nearby." in mac
    assert "Direct transfer goes to your paired iPhone first" not in mac
    assert "iCloud takes over" not in mac
    ios = ios_app_source()
    assert "iCloud takes over" not in ios
    assert (
        "Sent via iCloud"
        not in ios
        + (
            ROOT / "native" / "ScarecrowiOS" / "ScarecrowRecordingCatalogItem.swift"
        ).read_text()
    )
    project = PROJECT.read_text()
    assert "upload to your private iCloud database" not in project
    assert "iCloud retry remains available" not in receiver + model + events
