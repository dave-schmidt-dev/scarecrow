"""Structural contracts for the native annotation editor and acknowledged saves."""

from pathlib import Path

from tests.mac_source import mac_source


def annotation_section(source: str) -> str:
    """Return annotation pane behavior and durable annotation model."""
    start = source.index("public enum ScarecrowMacAnnotationCategory")
    end = source.index("    private func formatElapsed")
    return source[start:end]


def test_annotation_pane_is_persistent_and_has_the_required_controls() -> None:
    """Capture keeps inline annotation editor controls in its reachable layout."""
    source = mac_source()
    annotation = annotation_section(source)

    assert "annotationEditorSheet" not in source
    assert ".sheet(item: $annotation" not in source
    assert "annotationEditor" in source
    for identifier in (
        "scarecrow.annotation-pane",
        "scarecrow.annotation-pane.detail",
        "scarecrow.annotation-pane.add",
        "scarecrow.annotation-pane.editor",
        "scarecrow.annotation-pane.save",
        "scarecrow.annotation-pane.delete",
        "scarecrow.annotation-pane.close",
        "scarecrow.annotation-pane.error",
    ):
        assert identifier in annotation
    assert "scarecrow.annotation-pane.category" not in annotation
    assert "categoryBinding" not in annotation
    assert "Text(category.title)" in annotation
    assert "annotationDetail(category)" in annotation
    assert "annotationPane.open(category)" in annotation
    assert "ScarecrowAnnotationTextEditor(" in annotation
    assert "text: $annotationDraft" in annotation
    assert "saveAnnotation(category, selected: selected)" in annotation
    assert "markedText: textView.hasMarkedText()" in source
    assert "if markedText || shift { return .nativeEditing }" in source
    assert "case .submit:" in source
    assert "parent.onSubmit()" in source
    save = annotation[
        annotation.index("    func saveAnnotation(") : annotation.index(
            "    func deleteSelectedAnnotation"
        )
    ]
    assert "model.updateAnnotation(target, text: annotationDraft) { _ in" in save
    assert "model.createAnnotation(category, text: annotationDraft) { _ in" in save
    assert save.count("annotationPane.close()") == 2
    model = (
        Path(__file__).resolve().parents[1]
        / "native/ScarecrowMac/ViewModels"
        / "ScarecrowLocalRecorderViewModel+Annotations.swift"
    ).read_text()
    for start, end, callback in (
        (
            "    public func createAnnotation(",
            "    /// Shows a success notice",
            "onSuccess(annotation)",
        ),
        (
            "    public func updateAnnotation(",
            "    public func deleteAnnotation(",
            "onSuccess(updated)",
        ),
    ):
        operation = model[model.index(start) : model.index(end)]
        assert (
            operation.index("try await bridge.send")
            < operation.index("guard requestEpoch == annotationEpoch")
            < operation.index(callback)
            < operation.index("} catch {")
        )
        assert "onSuccess(" not in operation.split("} catch {", 1)[1]
    assert "confirmsAnnotationDelete" in annotation
    assert "ScarecrowMacTimelineItem.merge" in source
    assert "annotationRowCell" in source
    row = source[
        source.index("    private func annotationRowCell") : source.index(
            "    /// One column of one timestamp row"
        )
    ]
    assert ".overlay(alignment: .top)" in row
    assert ".overlay(alignment: .bottom)" in row
