"""Structural contracts for the inline native Processing panel."""

from pathlib import Path

from tests.mac_source import capture_section, mac_source


def test_process_step_list_replaces_the_single_caption() -> None:
    """The Process steps sit inline above the review branches; nothing floats.

    The status is a DisclosureGroup, open while work runs, in the workspace
    VStack, after
    the control card and before every decision/transcript branch, so it
    reserves space instead of covering the transcript or review controls.
    No floating overlay or GeometryReader sizing path remains; the expanded
    detail stays bounded, a new pending decision collapses it, and speaker
    review scrolls in the Review view owner. Reduce Motion reaches the list
    from the root view's environment so the spinner, pulse and scarecrow sway
    all stop with it. The header shows the approved threshing scarecrow
    (owner approved 2026-11-13).
    """
    capture = capture_section(mac_source())
    card_end = capture.index(
        ".background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 12))"
    )
    card = capture[:card_end]
    # Neither surface is part of the card's layout.
    assert "ScarecrowProcessStepsView(" not in card
    assert "scarecrow.processing.progress" not in card
    assert "ScarecrowProcessStepsOverlay(" not in card

    # The status reserves inline space above the decision/transcript branches.
    region = capture[card_end:]
    status = region.index("ScarecrowProcessStepsOverlay(")
    for branch in (
        "expiredReviewPage",
        "summaryReviewPage(request)",
        "speakerReviewPage(request)",
        "transcript",
    ):
        assert status < region.index(branch)
    # No floating overlay or GeometryReader sizing path remains.
    assert ".overlay(alignment: .topTrailing)" not in capture
    assert "GeometryReader" not in capture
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
    assert (
        "ScarecrowThreshingView(size: 24, reduceMotionOverride: reduceMotion)" in panel
    )
    assert '"scarecrow.processing.activity"' in panel
    assert "isDecorative: false, reduceMotionOverride" not in panel
    assert 'accessibilityIdentifier("scarecrow.processing.progress")' in panel
    assert 'accessibilityIdentifier("scarecrow.processing.panel")' in panel
    assert 'accessibilityIdentifier("scarecrow.processing.panel.close")' in panel
    assert 'Image(systemName: "xmark")' in panel
    assert '.accessibilityLabel("Hide processing steps")' in panel
    assert ".buttonStyle(.plain)" in panel
    assert "Color.scarecrowSurface" in panel
    assert "Color.scarecrowBorder" in panel
    assert "ScarecrowDesign.Metrics.cardCornerRadius" in panel
    assert "ScarecrowFont.label" in panel
    assert "Color.scarecrowTextSecondary" in panel
    assert '"Processing"' in panel
    # The panel is shown while processing and retained only for a failure.
    assert "model.runtimeState == .processing" in panel
    assert "$0.state == .failed" in panel
    # The disclosure is open while work runs, bounded by its height cap, and
    # collapses while a decision is pending (owner request 2026-11-12).
    assert "@State private var expanded = false" in panel
    assert "DisclosureGroup(isExpanded: $expanded)" in panel
    assert ".frame(maxHeight: 160)" in panel
    assert (
        ".onAppear { expanded = model.pendingDecision == nil || hasFailure }" in panel
    )
    assert (
        ".onChange(of: model.pendingDecision?.id) { _, id in "
        "expanded = id == nil || hasFailure }" in panel
    )
    # Speaker review scrolls in its Review view owner, not the capture layout.
    review = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowMacContentView+Review.swift"
    ).read_text(encoding="utf-8")
    speaker = review.split("func speakerReviewPage", 1)[1]
    assert "ScrollView { decisionCard(request) }" in speaker
