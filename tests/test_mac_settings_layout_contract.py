"""Structural contracts for the native-Mac Settings task navigation."""

from tests.mac_source import mac_source


def test_settings_use_one_persistent_task_selector_and_one_content_pane() -> None:
    """Settings keeps its task selection outside the single content scroll view."""
    source = mac_source()
    start = source.index("    var settingsScreen: some View")
    end = source.index(
        "    @ViewBuilder\n    private var settingsSectionContent", start
    )
    settings = source[start:end]

    # The retired masonry put every card on one scrolling page.
    assert "ScarecrowSettingsColumnsLayout(" not in source
    assert "LazyVGrid(" not in settings
    assert settings.count("ScrollView {") == 1
    assert "ScarecrowSettingsSectionNavigation(" in settings
    assert "ScarecrowDesign.Destination.settings.pageIdentifier" in settings
    assert "Self.settingsContentMaxWidth" in settings
    assert ".frame(maxWidth: .infinity, alignment: .leading)" in settings
    assert "vertical: sidebar" in settings
    assert "pendingPairingRemoval" in settings
    assert "resolvePairingRemoval(confirmed: true)" in settings

    content = source[end : source.index("    private var deviceAndTransferCard", end)]
    for case in (
        ".appearance",
        ".recordingDefaults",
        ".models",
        ".voicesAndPeople",
        ".deviceAndTransfer",
        ".recordings",
        ".access",
    ):
        assert f"case {case}:" in content
    assert "ScarecrowRecordingDefaultsSettingsCard(model: model)" in content
    assert "ScarecrowVoicesSettingsHost(" in content
    assert "settingsCard(for: .deviceAndTransfer)" in content
    assert "settingsCard(for: .recordings)" in content
    assert "settingsCard(for: .access)" in content


def test_task_catalog_is_complete_ordered_and_persistent() -> None:
    source = mac_source()
    section = source[
        source.index("public enum ScarecrowSettingsSection") : source.index(
            "/// Mac-only Settings cards composed"
        )
    ]
    assert [
        case
        for case in (
            "appearance",
            "recordingDefaults",
            "models",
            "voicesAndPeople",
            "deviceAndTransfer",
            "recordings",
            "access",
        )
        if f"    case {case}\n" in section
    ] == [
        "appearance",
        "recordingDefaults",
        "models",
        "voicesAndPeople",
        "deviceAndTransfer",
        "recordings",
        "access",
    ]
    assert 'public static let storageKey = "ScarecrowMacSettingsSection"' in section
    assert "public static let defaultSection: Self = .appearance" in section
    assert '"scarecrow.settings.section.\\(rawValue)"' in section
    assert "ScarecrowMacSettingsSibling.voices.pageIdentifier" in section


def test_navigation_wraps_without_masonry_and_keeps_compact_targets() -> None:
    source = mac_source()
    navigation = source[
        source.index("struct ScarecrowSettingsSectionFlowLayout") : source.index(
            "struct ScarecrowSettingsSectionNavigation"
        )
    ]
    buttons = source[source.index("struct ScarecrowSettingsSectionNavigation") :]

    assert "subview.sizeThatFits(.unspecified)" in navigation
    assert "ProposedViewSize(width: itemWidth, height: nil)" in navigation
    assert "finishRow()" in navigation
    assert "maxRowWidth" in navigation
    assert "spacing: CGFloat" in navigation
    assert "ScarecrowDesign.Spacing.s" in buttons
    assert "ForEach(ScarecrowSettingsSection.allCases)" in buttons
    assert ".accessibilityIdentifier(section.navigationIdentifier)" in buttons
    assert (
        ".accessibilityAddTraits(section == selection ? [.isSelected] : [])" in buttons
    )
    assert "ScarecrowMacActionButtonStyle(" in buttons
    # The selector is persistent because Settings composes it outside the page scroll.
    screens = source[
        source.index("    var settingsScreen: some View") : source.index(
            "    @ViewBuilder\n    private var settingsSectionContent"
        )
    ]
    assert screens.index("ScarecrowSettingsSectionNavigation") < screens.index(
        "ScrollView {"
    )


def test_models_readiness_does_not_add_a_nested_fixed_scroll() -> None:
    source = mac_source()
    card = source[
        source.index("    static func modelsSettingsCard(") : source.index(
            "    private var appearanceSettingsCard"
        )
    ]
    assert "scrollsReadiness: Bool = false" in card
    assert (
        "ScarecrowModelsView(model: model, scrollsReadiness: scrollsReadiness)" in card
    )
    assert ".frame(height: 560)" not in card
    assert "models.readiness.scroll" not in card
