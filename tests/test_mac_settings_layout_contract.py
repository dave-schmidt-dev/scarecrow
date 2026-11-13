"""Structural contracts for the native-Mac Settings screen layout."""

from tests.mac_source import mac_source


def test_settings_use_independent_desktop_columns() -> None:
    """Settings fill desktop width in gap-free columns and collapse when needed."""
    source = mac_source()
    start = source.index("    var settingsScreen: some View")
    end = source.index("    @ViewBuilder", start)
    settings = source[start:end]

    # A grid row takes its tallest card's height and leaves gaps under short cards.
    assert "LazyVGrid(" not in settings
    assert "ScarecrowSettingsColumnsLayout(" in settings
    assert "minimumColumnWidth: 380" in settings
    assert "maximumColumnWidth: Self.settingsContentMaxWidth" in settings
    assert "maximumColumns: 3" in settings
    assert "Self.settingsContentMaxWidth * 3" in settings
    assert ".frame(maxWidth: .infinity, alignment: .leading)" in settings
    assert "VStack(alignment: .leading, spacing: 18)" not in settings
