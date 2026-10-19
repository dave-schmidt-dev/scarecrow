/// A Re-pair or Forget Mac request waiting for its confirmation dialog.
public enum ScarecrowPairingRemoval: Equatable, Sendable {
    case rePair, forget

    /// Consumes the pending action before invoking its owner, so Cancel has no effect and a
    /// repeated confirmation cannot remove the pairing twice. Same contract as the Mac.
    public static func resolve(_ pending: inout Self?, confirmed: Bool,
                               rePair: () -> Void, forget: () -> Void) {
        let action = pending
        pending = nil
        guard confirmed, let action else { return }
        switch action {
        case .rePair: rePair()
        case .forget: forget()
        }
    }
}
