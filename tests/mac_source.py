"""The ScarecrowMac app source that contract tests scan, as one text.

The app code once lived in ``native/ScarecrowMac/ScarecrowMac.swift``. It is now
split across ``App/``, ``Models/``, ``Services/``, ``ViewModels/`` and ``Views/``
under ``native/ScarecrowMac``. ``ORDER`` lists those files in the order their code
appeared in the original file, so a test that slices the text between two
declarations still gets the same code. A listed file that is missing raises
``FileNotFoundError``. Any other Swift file under the five folders is appended in
path order, so new code stays visible to absence checks. Top-level files such as
``ScarecrowBridgeClient.swift`` were never part of this text and are not included.
"""

from __future__ import annotations

from pathlib import Path

MAC_DIR = Path(__file__).resolve().parents[1] / "native" / "ScarecrowMac"
FOLDERS = ("App", "Models", "Services", "ViewModels", "Views")
ORDER = (
    "Models/ScarecrowMacCoreTypes.swift",
    "Services/ScarecrowMicrophonePermission.swift",
    "Models/ScarecrowTranscriptTypes.swift",
    "Models/ScarecrowBridgeFeatureDecode.swift",
    "ViewModels/ScarecrowLocalRecorderViewModel.swift",
    "ViewModels/ScarecrowLocalRecorderViewModel+Controls.swift",
    "ViewModels/ScarecrowLocalRecorderViewModel+Annotations.swift",
    "ViewModels/ScarecrowLocalRecorderViewModel+Transcript.swift",
    "ViewModels/ScarecrowLocalRecorderViewModel+FeatureResync.swift",
    "Models/ScarecrowMacRecordingTypes.swift",
    "Services/ScarecrowMacArtifactLoader.swift",
    "Services/ScarecrowMacRecordingCatalog.swift",
    "ViewModels/ScarecrowMacRecordingsViewModel.swift",
    "Models/ScarecrowMacAnnotations.swift",
    "ViewModels/ScarecrowMacNearbyViewModel.swift",
    "Views/ScarecrowMacComponents.swift",
    "Views/ScarecrowMacContentView.swift",
    "Views/ScarecrowMacContentView+Capture.swift",
    "Views/ScarecrowMacContentView+Screens.swift",
    "Views/ScarecrowMacContentView+Settings.swift",
    "Views/ScarecrowMacContentView+Layout.swift",
    "Views/ScarecrowMacContentView+Transcript.swift",
    "Views/ScarecrowMacContentView+Review.swift",
    "Views/ScarecrowMacLevelGauge.swift",
    "Views/ScarecrowMacContentView+Annotations.swift",
    "Views/ScarecrowParticipantRowsEditor.swift",
    "Views/ScarecrowProcessStepsView.swift",
    "App/ScarecrowMacApp.swift",
    "Views/ScarecrowMacContentView+TranscriptNotices.swift",
    "Views/ScarecrowReviewPage.swift",
)


def mac_source_files() -> list[Path]:
    """Every file that makes up the Mac app source, in scan order."""
    listed = [MAC_DIR / name for name in ORDER]
    missing = [str(path) for path in listed if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"Mac source files missing: {missing}")
    known = set(listed)
    extra = sorted(
        path
        for folder in FOLDERS
        for path in (MAC_DIR / folder).rglob("*.swift")
        if path not in known
    )
    return listed + extra


def mac_source() -> str:
    """The Mac app source as one text, files joined in scan order."""
    return "\n".join(path.read_text(encoding="utf-8") for path in mac_source_files())


def capture_section(source: str) -> str:
    """Return the Capture implementation without unrelated screen code."""
    start = source.index("    var captureScreen: some View {")
    end = source.index("    var recordingsScreen: some View {")
    return source[start:end]
