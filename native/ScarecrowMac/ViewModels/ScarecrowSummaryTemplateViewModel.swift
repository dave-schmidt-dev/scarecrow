import Combine
import Foundation

/// Edits the one summary template. The recorder validates and revision-guards
/// every save; this model only reports its verdict inline and never guesses.
@MainActor
final class ScarecrowSummaryTemplateViewModel: ObservableObject {
    @Published var draft = ""
    @Published private(set) var savedTemplate: String?
    @Published private(set) var revision: Int?
    @Published private(set) var validationMessage: String?
    @Published private(set) var statusMessage = "Template not loaded"
    @Published private(set) var isBusy = false
    private let client: any ScarecrowSummaryTemplateServing

    init(client: any ScarecrowSummaryTemplateServing) { self.client = client }

    var hasChanges: Bool { draft != (savedTemplate ?? "") }
    var canSave: Bool { revision != nil && !isBusy && hasChanges }
    var canUseBuiltIn: Bool { revision != nil && !isBusy && savedTemplate != nil }

    func load() {
        guard !isBusy else { return }
        isBusy = true
        let sent = draft
        client.load { [weak self] result in self?.finish(result, adoptDraftIfUnchanged: sent) }
    }

    func save() {
        guard canSave, let revision else { return }
        isBusy = true
        validationMessage = nil
        let text = draft
        client.save(template: text, expectedRevision: revision) { [weak self] result in
            self?.finish(result, adoptDraftIfUnchanged: nil)
        }
    }

    func useBuiltIn() {
        guard canUseBuiltIn, let revision else { return }
        isBusy = true
        validationMessage = nil
        let sent = draft
        client.save(template: nil, expectedRevision: revision) { [weak self] result in
            self?.finish(result, adoptDraftIfUnchanged: sent)
        }
    }

    /// `adoptDraftIfUnchanged` is the draft when the request started; the
    /// loaded template replaces the draft only if the user has not edited it
    /// since, otherwise the edit is kept and the conflict is reported.
    private func finish(_ result: Result<ScarecrowSummaryTemplateState, Error>,
                        adoptDraftIfUnchanged sent: String?) {
        isBusy = false
        switch result {
        case .failure(let error):
            statusMessage = "Template could not be loaded or saved. \(error.localizedDescription)"
        case .success(let state):
            revision = state.revision
            savedTemplate = state.template
            switch state.status {
            case .saved:
                validationMessage = nil
                statusMessage = state.template == nil
                    ? "Using the built-in template for new summaries."
                    : "Template saved for new summaries."
                adopt(state, sent: sent)
            case .unchanged:
                validationMessage = nil
                statusMessage = state.template == nil ? "Using the built-in template." : "Template saved."
                adopt(state, sent: sent)
            case .stale:
                validationMessage = nil
                statusMessage = "The saved template changed elsewhere. Your edit was kept; review and save again."
            case .rejected(let code):
                validationMessage = Self.message(for: code)
                statusMessage = "Template not saved."
            }
        }
    }

    private func adopt(_ state: ScarecrowSummaryTemplateState, sent: String?) {
        guard let sent else { return }
        if draft == sent {
            draft = state.template ?? ""
        } else {
            statusMessage = "The template changed while you were editing. Your edit was kept; review and save again."
        }
    }

    static func message(for code: String) -> String {
        switch code {
        case "template_blank": return "The template is blank."
        case "template_unknown_variable":
            return "Unknown variable. Use only {summary_guidance} and {key_points_guidance}."
        case "template_stray_brace": return "Unmatched brace. Write {{ or }} for a literal brace."
        case "template_no_variables": return "Include at least one variable such as {summary_guidance}."
        case "template_capacity": return "The template is too long."
        default: return "The template is not valid."
        }
    }
}
