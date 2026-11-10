import AppKit
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// Read-only completion surface: keep generated prose visible after expiry.
    var expiredReviewPage: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            ScarecrowReviewTimeoutNotice()
            if let address = model.finishedRecordingAddress {
                Button("Open in Recordings") {
                    recordings.requestOpen(address: address, tab: "Summary", reviewTimedOut: true)
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .accessibilityIdentifier("scarecrow.review.saved.open")
            }
            if let summary = model.reviewTimedOutSummary {
                ScrollView { ScarecrowSummaryMarkdownView(markdown: summary) }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    /// Renders a single line of markdown inline, falling back to the raw text.
    /// Used where a block renderer would impose paragraph spacing on one line.
    @ViewBuilder
    func inlineMarkdown(_ text: String) -> some View {
        if let attributed = ScarecrowSummaryMarkdown.inlineAttributedString(text) {
            Text(attributed)
        } else {
            Text(text)
        }
    }

    /// The one after-Stop review. A new request id is a new round, so the page's own
    /// state (rendered or editing) starts over; the owner's draft lives on the model.
    func summaryReviewPage(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowReviewPage(model: model, request: request)
            .id(request.id)
    }

    /// Review owns the available space, keeping evidence and actions reachable.
    func speakerReviewPage(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScrollView { decisionCard(request) }
    }

    func decisionCard(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                Text("\(request.kind.uppercased()) DECISION").scarecrowFont(ScarecrowFont.eyebrow).foregroundStyle(Color.scarecrowAccent)
                inlineMarkdown(request.prompt).foregroundStyle(Color.scarecrowTextPrimary)
                if request.kind.caseInsensitiveCompare("speaker") == .orderedSame {
                    if let evidence = request.speakerEvidence {
                        ScarecrowSpeakerDecisionEvidenceView(evidence: evidence, libraryRoot: recordingsDirectory, requestID: request.id)
                            .id(request.id)
                    }
                    if let suggestion = request.suggestion {
                        HStack {
                            Text(suggestion.displayLabel)
                                .scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .accessibilityIdentifier("scarecrow.speaker.suggestion")
                            Spacer()
                            Button("Accept Suggestion") {
                                model.acceptSpeakerSuggestion()
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .disabled(model.reviewSubmission != nil)
                            .accessibilityIdentifier("scarecrow.speaker.accept-suggestion")
                        }
                    }
                    ScarecrowSpeakerNameChoices(title: "Speaker name", choices: request.speakerNameChoices,
                        name: $model.decisionText, identifier: "scarecrow.speaker.name")
                        .disabled(model.reviewSubmission != nil)
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                            .accessibilityIdentifier("scarecrow.speaker.accept")
                        Button("Skip") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                        .disabled(model.reviewSubmission != nil)
                    ScarecrowTwoPeopleDecisionSection(model: model, request: request)
                } else {
                    if let notice = model.pendingDecisionNotice {
                        HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(Color.scarecrowWarning)
                            Text(notice)
                                .foregroundStyle(Color.scarecrowTextPrimary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .scarecrowFont(.callout)
                        .accessibilityElement(children: .ignore)
                        .accessibilityLabel(notice)
                        .accessibilityIdentifier("scarecrow.decision.correction-failed")
                    }
                    TextField("Decision", text: $model.decisionText).textFieldStyle(.roundedBorder)
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                        Button("Reject") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                }
            }
        }
    }
}

struct ScarecrowTwoPeopleDecisionSection: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    let request: ScarecrowBridgeDecisionRequest
    @State private var expanded: Bool
    @State private var firstName: String
    @State private var secondName = ""
    @State private var assignments: [ScarecrowTwoPeopleCandidateDraft]
    @State private var loadedBindingKey: String

    init(model: ScarecrowLocalRecorderViewModel, request: ScarecrowBridgeDecisionRequest) {
        self.model = model; self.request = request
        let evidence = request.speakerEvidence
        _expanded = State(initialValue: false)
        _firstName = State(initialValue: request.suggestion?.name ?? request.prefill ?? "")
        _assignments = State(initialValue: (evidence?.splitCandidates ?? []).map { .init(candidate: $0) })
        _loadedBindingKey = State(initialValue: Self.bindingKey(for: request))
    }

    private var evidence: ScarecrowSpeakerDecisionEvidence? { request.speakerEvidence }
    private var bindingKey: String { Self.bindingKey(for: request) }
    private var answer: ScarecrowSpeakerSplitDecision? {
        guard let evidence else { return nil }
        return .init(evidence: evidence, firstName: firstName, secondName: secondName, assignments: assignments)
    }

    var body: some View {
        if let evidence, evidence.supportsTwoPeople {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                Button(expanded ? "Hide two-person correction" : "Two people") { expanded.toggle() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(model.reviewSubmission != nil)
                    .accessibilityIdentifier("scarecrow.speaker.two-people")
                if request.hasFailedCorrection {
                    Label(ScarecrowLocalRecorderViewModel.speakerSplitCorrectionFailedCopy,
                          systemImage: "exclamationmark.triangle.fill")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowWarning)
                        .accessibilityIdentifier("scarecrow.speaker.correction-failed")
                }
                if expanded {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        ScarecrowSpeakerNameChoices(title: "First person", choices: request.speakerNameChoices,
                            name: $firstName, identifier: "scarecrow.speaker.first-person")
                        ScarecrowSpeakerNameChoices(title: "Second person", choices: request.speakerNameChoices,
                            name: $secondName, identifier: "scarecrow.speaker.second-person")
                        ScrollView(.vertical) {
                            LazyVStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                                ForEach($assignments) { $row in
                                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                        Toggle("Include entry", isOn: $row.included)
                                        Text(row.candidate.text)
                                            .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                                            .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                                            .accessibilityIdentifier("scarecrow.speaker.two-people.candidate.\(row.id)")
                                        Picker("Assignment", selection: $row.assignment) {
                                            Text("First person").tag(ScarecrowTwoPeopleAssignment.first)
                                            Text("Second person").tag(ScarecrowTwoPeopleAssignment.second)
                                            if row.candidate.words.count > 1 {
                                                Text("Split this entry").tag(ScarecrowTwoPeopleAssignment.split)
                                            }
                                        }
                                        if row.assignment == .split, row.candidate.words.count > 1 {
                                            Picker("Boundary", selection: $row.boundary) {
                                                ForEach(1..<row.candidate.words.count, id: \.self) { boundary in
                                                    Text("After “\(row.candidate.words[boundary - 1])”").tag(boundary)
                                                }
                                            }
                                            .accessibilityIdentifier("scarecrow.speaker.boundary.\(row.id)")
                                        }
                                    }
                                    .padding(ScarecrowDesign.Spacing.s)
                                    .background(Color.scarecrowBackground,
                                                in: RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius)))
                                }
                            }
                        }
                        .frame(height: min(CGFloat(max(assignments.count, 1)) * 120, 240))
                        .accessibilityIdentifier("scarecrow.speaker.two-people.candidates")
                        Button("Apply two-person correction") {
                            if let answer { model.submitSpeakerSplitDecision(answer) }
                        }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .disabled(answer == nil || model.reviewSubmission != nil)
                        .accessibilityIdentifier("scarecrow.speaker.two-people.apply")
                    }
                    .disabled(model.reviewSubmission != nil)
                }
            }
            .onChange(of: bindingKey) { _, value in
                guard value != loadedBindingKey else { return }
                loadedBindingKey = value
                firstName = request.suggestion?.name ?? request.prefill ?? ""
                secondName = ""
                assignments = evidence.splitCandidates.map { .init(candidate: $0) }
                expanded = false
            }
        }
    }

    static func bindingKey(for request: ScarecrowBridgeDecisionRequest) -> String {
        guard let evidence = request.speakerEvidence else { return "" }
        let entries = evidence.splitCandidates.map { "\($0.entryID):\($0.sourceDigest)" }.joined(separator: ",")
        return "\(evidence.expectedSourceSHA256 ?? ""):\(entries)"
    }
}

/// Informational completion feedback, using the same typography and colour on both destinations.
struct ScarecrowReviewTimeoutNotice: View {
    var body: some View {
        Label(ScarecrowLocalRecorderViewModel.reviewTimedOutCopy, systemImage: "clock")
            .scarecrowFont(.caption)
            .foregroundStyle(Color.scarecrowTextSecondary)
            .fixedSize(horizontal: false, vertical: true)
    }
}
