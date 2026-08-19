// How a Swift client learns where the speech-stack daemon is listening.
//
// THREE MECHANISMS, THREE OWNERS. They are easy to conflate and the next
// session will re-derive this from scratch if it isn't written down:
//
//   1. SPEECH_STACK_STATE_DIR (env)  — Python-side only. Influences
//      isolated.py:state_dir(), which decides where DEV-mode bind happens
//      (activation.py:open_listening_socket) and where gpu.lock lives. It has
//      NO effect on the production bind. Setting it does not move the daemon.
//
//   2. SockPathName (launchd plist) — the PRODUCTION bind path. Under launchd
//      the broker takes a pre-bound fd via launch_activate_socket(3)
//      (broker.py:847 -> activation.bind_or_activate), so launchd — not
//      Python — decides the path. This is the authoritative value and the one
//      stamped into this app at build time.
//
//   3. UserDefaults (this app's domain) — the Swift-side DIAL override, for
//      relocating without a rebuild:
//          defaults write <bundle-id> SpeechStackSocketPath /path/to/sock
//
// LATENT TRAP worth knowing: dev mode and launchd mode bind through different
// code paths and NOTHING enforces that the plist's SockPathName agrees with
// Python's socket_path(). They agree today (both 63 B, byte-for-byte). A
// SPEECH_STACK_STATE_DIR set anywhere — including a test harness leaking into
// a real run — desyncs client from daemon with no error until connect() fails.
//
// Why an env var is NOT offered on the Swift side: LaunchServices does not
// pass the shell environment to a Finder-launched .app, so an env-var knob
// would work from a terminal and silently vanish in the shipping form. That
// asymmetry is exactly the kind of false green this spike exists to avoid.

import Foundation

enum EndpointError: Error, CustomStringConvertible {
    case notConfigured
    case tooLongForSunPath(path: String, bytes: Int)

    var description: String {
        switch self {
        case .notConfigured:
            return """
                No speech-stack socket path configured. The build should have stamped \
                SpeechStackSocketPath into Info.plist from the launchd plist's \
                Sockets.Listener.SockPathName. Override at runtime with: \
                defaults write \(Bundle.main.bundleIdentifier ?? "<bundle-id>") \
                SpeechStackSocketPath /path/to/speechd.sock
                """
        case let .tooLongForSunPath(path, bytes):
            // Mirrors activation.py's SUN_PATH_MAX = 104 (CV-9). The bind side
            // already enforces this; the dial side must agree or the failure
            // surfaces as a confusing connect error instead of a clear one.
            return "socket path is \(bytes) B, over the 104 B sun_path ceiling: \(path)"
        }
    }
}

enum SpeechStackEndpoint {
    static let defaultsKey = "SpeechStackSocketPath"
    static let infoPlistKey = "SpeechStackSocketPath"
    static let sunPathMax = 104

    /// Resolve the daemon socket path, or throw with an actionable message.
    ///
    /// Order: UserDefaults override, then the build-time stamp. There is no
    /// derived fallback on purpose — guessing `~/Documents/Projects/...` would
    /// reintroduce the silent divergence this whole mechanism exists to close.
    /// An unconfigured build should fail loudly, not dial a plausible path.
    static func resolve() throws -> String {
        let candidate =
            UserDefaults.standard.string(forKey: defaultsKey)
            ?? Bundle.main.object(forInfoDictionaryKey: infoPlistKey) as? String

        guard let path = candidate, !path.isEmpty else { throw EndpointError.notConfigured }

        // sun_path holds a NUL terminator too, so the usable budget is 103.
        let bytes = path.utf8.count
        guard bytes < sunPathMax else {
            throw EndpointError.tooLongForSunPath(path: path, bytes: bytes)
        }
        return path
    }

    /// Human-readable note on where the resolved value came from.
    static func provenance() -> String {
        if UserDefaults.standard.string(forKey: defaultsKey) != nil {
            return "UserDefaults[\(defaultsKey)]"
        }
        if Bundle.main.object(forInfoDictionaryKey: infoPlistKey) is String {
            return "Info.plist[\(infoPlistKey)] (stamped at build from launchd SockPathName)"
        }
        return "unconfigured"
    }
}
