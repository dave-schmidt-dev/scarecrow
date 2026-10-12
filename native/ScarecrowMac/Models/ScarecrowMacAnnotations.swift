import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

/// One annotation the owner saved during this session.
///
/// The recorder owns the durable copy in the session's JSONL; this is the
/// screen's short memory of it, so an editor can show what has already been
/// said instead of reopening as a blank box every time.
public struct ScarecrowMacSavedAnnotation: Identifiable, Equatable, Sendable {
    /// Stable client identity supplied to the recorder with the create command.
    public let id: UUID
    /// Bridge command name: `context`, `task`, `speaker`, `note` or `name`.
    public let command: String
    public let text: String
    public let elapsed: Double
    public let source: String

    public init(
        id: UUID = UUID(), command: String, text: String, elapsed: Double, source: String = "mac"
    ) {
        self.id = id
        self.command = command
        self.text = text
        self.elapsed = elapsed
        self.source = source
    }

    public var categoryTitle: String {
        ScarecrowMacAnnotationCategory(command: command)?.title ?? "Annotation"
    }

    public var categoryTag: String {
        ScarecrowMacAnnotationCategory(command: command)?.tag ?? "[\(command.uppercased())]"
    }

    public var isFlaggedMoment: Bool {
        text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && (ScarecrowMacAnnotationCategory(command: command)?.flagsMomentWhenEmpty == true)
    }

    public var displayBody: String {
        if isFlaggedMoment {
            return "Moment flagged"
        }
        return text
    }

    public var displayLine: String {
        let body = displayBody
        if body.isEmpty {
            return categoryTag
        }
        return "\(categoryTag) \(body)"
    }

    public func updating(text: String) -> ScarecrowMacSavedAnnotation {
        .init(id: id, command: command, text: text, elapsed: elapsed, source: source)
    }
}

public struct ScarecrowMacTimelineItem: Identifiable, Equatable {
    public enum Content: Equatable {
        case bucket(ScarecrowTranscriptBucket)
        case annotation(ScarecrowMacSavedAnnotation)
    }

    public let id: String
    public let elapsed: Double
    public let content: Content

    public init(bucket: ScarecrowTranscriptBucket) {
        self.id = "bucket-\(bucket.index)"
        self.elapsed = bucket.startElapsed
        self.content = .bucket(bucket)
    }

    public init(annotation: ScarecrowMacSavedAnnotation) {
        self.id = "annotation-\(annotation.id.uuidString)"
        self.elapsed = annotation.elapsed
        self.content = .annotation(annotation)
    }

    public var isAnnotation: Bool {
        if case .annotation = content { return true }
        return false
    }

    public var annotation: ScarecrowMacSavedAnnotation? {
        if case .annotation(let item) = content { return item }
        return nil
    }

    public var bucket: ScarecrowTranscriptBucket? {
        if case .bucket(let item) = content { return item }
        return nil
    }

    /// Pure, deterministic merge of transcript buckets and saved annotations into
    /// chronological timeline order.
    ///
    /// When a transcript bucket and an annotation share the exact same elapsed time,
    /// the annotation sorts first so context/task flags precede the speech of that slice.
    /// Multiple annotations at the same elapsed time maintain their relative saved order.
    public static func merge(
        buckets: [ScarecrowTranscriptBucket],
        annotations: [ScarecrowMacSavedAnnotation]
    ) -> [ScarecrowMacTimelineItem] {
        var items: [ScarecrowMacTimelineItem] = []
        items.reserveCapacity(buckets.count + annotations.count)

        for bucket in buckets {
            items.append(ScarecrowMacTimelineItem(bucket: bucket))
        }
        for annotation in annotations {
            items.append(ScarecrowMacTimelineItem(annotation: annotation))
        }

        return items.enumerated().sorted { first, second in
            if first.element.elapsed != second.element.elapsed {
                return first.element.elapsed < second.element.elapsed
            }
            let firstIsAnnotation = first.element.isAnnotation
            let secondIsAnnotation = second.element.isAnnotation
            if firstIsAnnotation != secondIsAnnotation {
                return firstIsAnnotation
            }
            return first.offset < second.offset
        }.map(\.element)
    }
}

public enum ScarecrowMacAnnotationCategory: String, CaseIterable, Identifiable, Sendable {
    case context
    case task
    case speakers
    case notes
    case name

    public var tag: String {
        switch self {
        case .context: return "[CONTEXT]"
        case .task: return "[TASK]"
        case .speakers: return "[SPEAKERS]"
        case .notes: return "[NOTE]"
        case .name: return "[NAME]"
        }
    }

    public init?(command: String) {
        guard let category = Self.allCases.first(where: { $0.command == command }) else {
            return nil
        }
        self = category
    }

    public var id: String { rawValue }
    public var title: String {
        switch self {
        case .context: return "Context"
        case .task: return "Task"
        case .speakers: return "Participants"
        case .notes: return "Notes"
        case .name: return "Name"
        }
    }
    public var symbolName: String {

        switch self {
        case .context: return "text.bubble"
        case .task: return "checkmark.circle"
        case .speakers: return "person.2"
        case .notes: return "note.text"
        case .name: return "tag"
        }
    }
    /// Bridge command name, and the key the saved-annotation store is grouped by.
    public var command: String {
        switch self {
        case .context: return "context"
        case .task: return "task"
        case .speakers: return "speaker"
        case .notes: return "note"
        case .name: return "name"
        }
    }
    /// What this annotation does to the finished recording. The editors used to
    /// open as unlabelled text boxes, which said nothing about which one to use.
    public var purpose: String {
        switch self {
        case .context:
            return "Background for the summary: what this meeting is, who called it, what matters."
        case .task:
            return "An action item to carry into the summary's task list."
        case .speakers:
            return "Who is in this meeting and on which side, so the transcript is attributed to them by name."
        case .notes:
            return "A timestamped note kept alongside the transcript."
        case .name:
            return "The name this recording is filed under."
        }
    }
    /// Concrete syntax, where the field has any. Nil means plain prose.
    public var formatHint: String? {
        switch self {
        case .speakers:
            return "Example: mic:Dave sys:Mike,Justin  —  bare names are treated as mic. Quote a name to keep its spaces: sys:\"Dr. Smith\""
        case .context, .task, .notes, .name:
            return nil
        }
    }
    /// Placeholder shown while the editor is empty.
    public var prompt: String {
        switch self {
        case .context: return "Add background for the summary…"
        case .task: return "Add an action item…"
        case .speakers: return "Add participants…"
        case .notes: return "Note…"
        case .name: return "Session name (optional)"
        }
    }
    /// Plural label for the saved-entry list.
    public var savedLabel: String {
        switch self {
        case .context: return "Context saved this session"
        case .task: return "Tasks flagged this session"
        case .speakers: return "Participants set this session"
        case .notes: return "Notes taken this session"
        case .name: return "Names set this session"
        }
    }
    /// Whether an empty save is meaningful (it flags the moment, no body text).
    public var flagsMomentWhenEmpty: Bool { self == .task || self == .context }
}

/// The pane's category selection is independent of visibility, so a close and
/// reopen keeps the current draft in the Capture view.
public struct ScarecrowMacAnnotationPaneState: Equatable, Sendable {
    public private(set) var selectedCategory: ScarecrowMacAnnotationCategory?

    public init(selectedCategory: ScarecrowMacAnnotationCategory? = nil) {
        self.selectedCategory = selectedCategory
    }

    public mutating func open(_ category: ScarecrowMacAnnotationCategory) {
        selectedCategory = category
    }

    public mutating func close() { selectedCategory = nil }
}
