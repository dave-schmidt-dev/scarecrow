import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    /// Default notifier: disabled under XCTest unless explicitly injected.
    public static func defaultAgendaNotifier(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> any ScarecrowAgendaNotifying {
        let underTest = environment["XCTestConfigurationFilePath"] != nil || NSClassFromString("XCTestCase") != nil
        return underTest ? NoOpScarecrowAgendaNotifier() : LiveScarecrowAgendaNotifier()
    }

    /// Resolves uncovered priority item IDs to item titles without touching transcript text.
    public static func uncoveredPriorityItemNames(in state: ScarecrowAgendaState) -> [String] {
        let itemNamesByID = Dictionary(uniqueKeysWithValues: state.items.map { ($0.id, $0.text) })
        var seenIDs = Set<String>()
        var names: [String] = []
        for itemID in state.wrapUp.uncovered where seenIDs.insert(itemID).inserted {
            if let text = itemNamesByID[itemID] {
                names.append(text)
            }
        }
        return names
    }

    /// Formats up to three uncovered priority item names, followed by "and N more".
    public static func formatAgendaUncoveredItemsSummary(_ names: [String]) -> String? {
        switch names.count {
        case 0:
            return nil
        case 1:
            return names[0]
        case 2:
            return "\(names[0]) and \(names[1])"
        case 3:
            return "\(names[0]), \(names[1]), and \(names[2])"
        default:
            return "\(names[0]), \(names[1]), \(names[2]), and \(names.count - 3) more"
        }
    }

    /// Builds the in-app warning copy for an active wrap-up state.
    public static func formatAgendaWrapUpWarning(for state: ScarecrowAgendaState) -> String? {
        guard let itemSummary = formatAgendaUncoveredItemsSummary(uncoveredPriorityItemNames(in: state)) else {
            return nil
        }
        let status = state.coverage == .on ? "not discussed" : "not checked off"
        if state.coverage == .on,
           state.wrapUp.horizonLagSeconds.isFinite,
           state.wrapUp.horizonLagSeconds > 90 {
            let horizon = ScarecrowAgendaPanel.formatTimestamp(state.horizonElapsed)
            return "\(itemSummary): \(status), checked through \(horizon)"
        }
        return "\(itemSummary): \(status)"
    }

    var hasPriorityAgendaItem: Bool {
        (agenda?.items ?? stagedAgenda?.items ?? []).contains(where: \.priority)
    }

    func recordingStartedForAgendaNotice() {
        guard !hasRequestedAgendaNotificationAuthorization, hasPriorityAgendaItem else { return }
        hasRequestedAgendaNotificationAuthorization = true
        agendaNotifier.requestAuthorizationIfNeeded()
    }

    public func setAgendaPaneVisible(_ visible: Bool) {
        isAgendaPaneVisible = visible
    }

    func agendaPaneVisibilityChanged() {
        if isAgendaPaneVisible {
            clearRecorderNotice(kind: .agendaWrapUp)
        }
    }

    func evaluateAgendaWrapUp() {
        guard let state = agenda, !state.sessionID.isEmpty else {
            clearAgendaWrapUpPresentation()
            return
        }

        var seenReasons = Set<String>()
        let reasons = state.wrapUp.reasonsFired.filter { seenReasons.insert($0).inserted }
        let names = Self.uncoveredPriorityItemNames(in: state)
        guard !reasons.isEmpty,
              let warning = Self.formatAgendaWrapUpWarning(for: state),
              let body = Self.formatAgendaUncoveredItemsSummary(names) else {
            clearAgendaWrapUpPresentation()
            return
        }

        let newReasons = reasons.filter {
            !notifiedAgendaReasons.contains(ScarecrowAgendaWrapUpKey(sessionID: state.sessionID, reason: $0))
        }
        let undismissedReasons = reasons.filter {
            !dismissedAgendaReasons.contains(ScarecrowAgendaWrapUpKey(sessionID: state.sessionID, reason: $0))
        }

        if !newReasons.isEmpty {
            for reason in newReasons {
                notifiedAgendaReasons.insert(ScarecrowAgendaWrapUpKey(sessionID: state.sessionID, reason: reason))
                agendaNotifier.notifyWrapUp(
                    ScarecrowAgendaNotification(sessionID: state.sessionID, reason: reason, body: body)
                )
            }
            agendaWrapUpWarning = warning
            if !isAgendaPaneVisible {
                setRecorderNotice(.agendaWrapUp(warning))
            }
            announce(warning)
        } else if undismissedReasons.isEmpty {
            clearAgendaWrapUpPresentation()
        } else {
            agendaWrapUpWarning = warning
            if recorderNotice?.kind == .agendaWrapUp, recorderNotice?.message != warning {
                setRecorderNotice(.agendaWrapUp(warning))
            }
        }
    }

    func reconcileAgendaWrapUpAfterLocalMutation() {
        guard agendaWrapUpWarning != nil || recorderNotice?.kind == .agendaWrapUp else { return }
        guard let state = agenda,
              !state.sessionID.isEmpty,
              !state.wrapUp.reasonsFired.isEmpty,
              let warning = Self.formatAgendaWrapUpWarning(for: state) else {
            clearAgendaWrapUpPresentation()
            return
        }
        let hasUndismissedReason = state.wrapUp.reasonsFired.contains {
            !dismissedAgendaReasons.contains(ScarecrowAgendaWrapUpKey(sessionID: state.sessionID, reason: $0))
        }
        guard hasUndismissedReason else {
            clearAgendaWrapUpPresentation()
            return
        }
        agendaWrapUpWarning = warning
        if recorderNotice?.kind == .agendaWrapUp, recorderNotice?.message != warning {
            setRecorderNotice(.agendaWrapUp(warning))
        }
    }

    /// Dismisses all currently fired wrap-up reasons for the active session.
    public func dismissAgendaWrapUpNotice() {
        if let state = agenda, !state.sessionID.isEmpty {
            for reason in state.wrapUp.reasonsFired {
                dismissedAgendaReasons.insert(ScarecrowAgendaWrapUpKey(sessionID: state.sessionID, reason: reason))
            }
        }
        clearAgendaWrapUpPresentation()
    }

    func resetAgendaWrapUpSessionState() {
        notifiedAgendaReasons.removeAll()
        dismissedAgendaReasons.removeAll()
        clearAgendaWrapUpPresentation()
    }

    func clearAgendaWrapUpPresentation() {
        agendaWrapUpWarning = nil
        clearRecorderNotice(kind: .agendaWrapUp)
    }
}
