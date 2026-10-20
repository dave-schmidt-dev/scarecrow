"""Structural contracts for the floating native Processing panel."""

from pathlib import Path

from tests.mac_source import capture_section, mac_source


def test_process_step_list_replaces_the_single_caption() -> None:
    """The Process steps float over the workspace; the control card never grows.

    The list and its fallback caption no longer sit in the control card's
    VStack. An overlay on the transcript/review region renders them with the
    same conditions, so the card and the transcript below it never move when
    processing starts. Only the running step still moves, and Reduce Motion
    reaches the list from the root view's environment so the spinner, pulse
    and scarecrow sway all stop with it.
    """
    capture = capture_section(mac_source())
    card_end = capture.index(
        ".background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 12))"
    )
    card = capture[:card_end]
    # Neither surface is part of the card's layout anymore.
    assert "ScarecrowProcessStepsView(" not in card
    assert "scarecrow.processing.progress" not in card
    assert "ScarecrowProcessStepsOverlay(" not in card

    # The overlay rides the transcript/review region below the card.
    region = capture[card_end:]
    overlay = region.index(".overlay(alignment: .topTrailing)")
    assert "ScarecrowProcessStepsOverlay(" in region[overlay : overlay + 300]
    # The caption keeps its original gated condition beside the capture view.
    assert (
        "model.processingSteps.isEmpty || model.pendingProcessingControl != nil"
        in capture
    )

    view = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowProcessStepsView.swift"
    ).read_text(encoding="utf-8")
    assert view.count("PhaseAnimator(") == 1
    assert view.count("ScarecrowMark(size: Self.size)") == 2
    assert ".accessibilityHidden(true)" in view
    assert ".symbolEffect(.pulse, isActive: pulses)" in view
    assert "ProgressView()" in view
    assert "LinearGradient" not in view
    assert "repeatForever" not in view

    # The panel carries the list and caption conditions, identifiers and
    # treatment the card used to own.
    panel = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowProcessStepsPanel.swift"
    ).read_text(encoding="utf-8")
    assert "!model.processingSteps.isEmpty" in panel
    assert "if !steps.isEmpty {" in panel
    assert (
        "ScarecrowProcessStepsView(steps: steps, reduceMotion: reduceMotion)" in panel
    )
    # The approved decorative loading motif leaves the actual progress text
    # exposed to accessibility instead of substituting an icon-only caption.
    progress = panel.split("if let progress {", 1)[1].split("if showsFailureAction", 1)[
        0
    ]
    assert "ScarecrowMotifView(motif: .loadingWheatGrowth," in progress
    assert "isDecorative: true" in progress
    assert "Text(progress)" in progress
    assert ".accessibilityHidden(true)" not in progress
    motif = (
        Path(__file__).resolve().parents[1]
        / "native/ScarecrowMac/Views/ScarecrowMotifView.swift"
    ).read_text()
    assert ".accessibilityHidden(isDecorative)" in motif
    assert 'accessibilityIdentifier("scarecrow.processing.progress")' in panel
    assert 'accessibilityIdentifier("scarecrow.processing.panel")' in panel
    assert 'accessibilityIdentifier("scarecrow.processing.panel.close")' in panel
    assert 'Image(systemName: "xmark")' in panel
    assert '.accessibilityLabel("Hide processing steps")' in panel
    assert ".buttonStyle(.plain)" in panel
    assert "Color.scarecrowSurface" in panel
    assert "Color.scarecrowBorder" in panel
    assert "ScarecrowDesign.Metrics.cardCornerRadius" in panel
    assert "static let preferredWidth: CGFloat = 340" in panel
    assert "ScarecrowFont.label" in panel
    assert "Color.scarecrowTextSecondary" in panel
    assert '"Processing"' in panel
    # The panel is shown while processing and retained only for a failure.
    assert "model.runtimeState == .processing" in panel
    assert "$0.state == .failed" in panel
