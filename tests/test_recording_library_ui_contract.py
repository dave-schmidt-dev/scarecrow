"""Archive UI composition contracts supporting causal native state/render tests."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAC = ROOT / "native" / "ScarecrowMac"


def test_library_composes_archive_client_without_capture_subscription_mutation():
    screens = (MAC / "Views/ScarecrowMacContentView+Screens.swift").read_text()
    library = (MAC / "Views/ScarecrowRecordingLibraryView.swift").read_text()
    assert "ScarecrowRecordingDocumentClient(bridge: model.bridge" in screens
    assert "ScarecrowRecordingLibraryView(" in screens
    assert "Search title or transcript" in library
    assert "library.search(value)" in library
    assert "searchIncomplete" in library
    assert "row.canonicalDirectoryName" in library
    assert "onEvent =" not in screens + library


def test_detail_mutation_receipts_drafts_and_snapshot_rendering_are_connected():
    model = (MAC / "ViewModels/ScarecrowRecordingDetailViewModel.swift").read_text()
    view = (MAC / "Views/ScarecrowRecordingDetailView.swift").read_text()
    assert "await detail.save()" in view
    assert "await detail.undo()" in view
    assert "detail.cancel()" in view
    assert "detail.exportText(to: url)" in view
    assert "loaded.receipts.contains" in model
    assert "generation == token" in model
    assert "draft.mutationID == nil" in model
    assert "ScarecrowSummaryMarkdownView(markdown: summary)" in view
    assert "Notes & Tasks" in view
    assert "Original-source snapshot" in view
    assert "retainedCorrections" in view


def test_offscreen_native_fixtures_and_python_contract_are_registered():
    render = (
        ROOT / "native/ScarecrowMacTests/ScarecrowRecordingRenderTests.swift"
    ).read_text()
    runner = (ROOT / "scripts/run_test_suite.sh").read_text()
    assert "SCARECROW_RECORDINGS_RENDER_DIR" in render
    assert "NSHostingView" in render
    assert "bitmapImageRepForCachingDisplay" in render
    assert "[900, 380]" in render
    assert "colors.count" in render
    assert "tests/test_recording_library_ui_contract.py" in runner
