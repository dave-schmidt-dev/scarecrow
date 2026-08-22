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
    static let launchdPlistRelative = "Library/LaunchAgents/local.speechd.plist"

    struct Resolution {
        let path: String
        /// Where the winning value came from, for the status line.
        let source: String
        /// Set when two sources that should agree do not. Never fatal: a
        /// divergence means the app is about to dial the fresher of two real
        /// answers, which is the right move -- but silently preferring one
        /// would hide a daemon reinstall or a stale operator override, and
        /// those are exactly the states that produce a baffling ENOENT later.
        let divergence: String?
    }

    /// DECIDED 2026-08-22: additive, not a replacement.
    ///
    /// The measurement that unblocked this is in this spike's README: under the
    /// signed `.app`, reading `~/Library/LaunchAgents/local.speechd.plist` takes
    /// 0.47 ms with zero TCC prompts and zero grants, and it is real evidence
    /// rather than an unfalsifiable pass because the paired negative control
    /// (a TCC.db read that must fail) was denied EPERM under the same identity.
    /// Compare 4352 ms for the directory enumeration that does prompt. So a
    /// runtime read is affordable on the launch path.
    ///
    /// It still does not REPLACE the build-time stamp, and the reason is not
    /// belt-and-braces. Once a runtime read exists, the stamp stops being a
    /// fallback and becomes the *baseline that makes divergence observable*: it
    /// is the only record of where the daemon was when this binary was built. A
    /// pure runtime read cannot tell "the daemon moved since the build" from
    /// "it has always been here", because it has nothing to compare against.
    /// Dropping the stamp would trade a loud build failure for a silent runtime
    /// one -- `build.sh` fails the BUILD when SockPathName is missing, which is
    /// a developer seeing it immediately instead of a user hitting it at launch.
    ///
    /// Order: operator override, then launchd (authoritative and current), then
    /// the stamp. Still no derived fallback -- guessing a path would reintroduce
    /// the silent divergence this whole mechanism exists to close.
    ///
    /// Pure on purpose: no Bundle, no filesystem, no UserDefaults. The three
    /// candidates are gathered by the caller, so the part that can be wrong --
    /// which value wins and what gets reported -- is testable without a host
    /// app. Lift this function as-is when porting into `native/`.
    static func choose(override: String?, runtime: String?, stamp: String?) throws
        -> Resolution
    {
        // Empty is not a value. A plist key present but blank, or a `defaults
        // write` of "", would otherwise win and dial "" -- the stamp-an-empty-
        // string failure `build.sh` refuses to ship.
        func present(_ v: String?) -> String? {
            guard let v, !v.isEmpty else { return nil }
            return v
        }
        let ovr = present(override), run = present(runtime), stamp = present(stamp)

        let path: String
        let source: String
        var divergence: String?

        if let ovr {
            path = ovr
            source = "UserDefaults[\(defaultsKey)]"
            // Checked against launchd, not against the stamp: the override
            // exists to relocate without a rebuild, so disagreeing with the
            // stamp is its whole job and warning about that would cry wolf on
            // every correct use. Disagreeing with what launchd is binding
            // right now is the case that actually fails to connect.
            if let run, run != ovr {
                divergence =
                    "override dials \(ovr) but launchd binds \(run); "
                    + "the override is stale or points at a dev-mode socket"
            }
        } else if let run {
            path = run
            source = "launchd plist Sockets.Listener.SockPathName (read at launch)"
            if let stamp, stamp != run {
                divergence =
                    "built against \(stamp) but launchd now binds \(run); "
                    + "dialing the current value -- the daemon was reinstalled "
                    + "or relocated since this build"
            }
        } else if let stamp {
            path = stamp
            // Not an error: the daemon may simply not be installed on this
            // machine yet, and the stamp is still the best answer available.
            source = "Info.plist[\(infoPlistKey)] (build-time stamp; launchd plist unreadable)"
        } else {
            throw EndpointError.notConfigured
        }

        // sun_path holds a NUL terminator too, so the usable budget is 103.
        let bytes = path.utf8.count
        guard bytes < sunPathMax else {
            throw EndpointError.tooLongForSunPath(path: path, bytes: bytes)
        }
        return Resolution(path: path, source: source, divergence: divergence)
    }

    /// Where the launchd plist lives. Deliberately NOT influenced by the
    /// environment.
    ///
    /// An earlier draft of this defaulted to `getenv("LAUNCHD_PLIST")`, which
    /// walks straight into the trap this file's own header warns about:
    /// LaunchServices does not pass the shell environment to a Finder-launched
    /// `.app`, so an env knob works from a terminal and silently vanishes in
    /// the shipping form -- the endpoint would resolve one way under `swift
    /// run` and another way when double-clicked, with nothing reporting the
    /// difference. A probe that wants to point somewhere else passes `at:`
    /// explicitly; that is the caller's choice to make, not a hidden default
    /// of the resolver that ships.
    static var defaultLaunchdPlistPath: String {
        (NSHomeDirectory() as NSString).appendingPathComponent(launchdPlistRelative)
    }

    /// Read `Sockets.Listener.SockPathName` out of the launchd plist.
    ///
    /// Returns nil on every failure rather than throwing. A runtime read is an
    /// enhancement over the stamp, so it must never introduce a way to fail
    /// that did not exist before it was added -- an uninstalled daemon or an
    /// unreadable plist has to leave the app exactly as capable as it was.
    static func readLaunchdSockPath(at path: String? = nil) -> String? {
        let plistPath = path ?? defaultLaunchdPlistPath
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: plistPath)),
            let obj = try? PropertyListSerialization.propertyList(
                from: data, options: [], format: nil),
            let dict = obj as? [String: Any],
            let sockets = dict["Sockets"] as? [String: Any],
            let listener = sockets["Listener"] as? [String: Any],
            let sock = listener["SockPathName"] as? String
        else { return nil }
        return sock
    }

    /// Gather the three candidates and decide. See `choose` for the rationale.
    ///
    /// `plistPath` exists for probes and tests. Production passes nothing.
    static func resolveFully(plistPath: String? = nil) throws -> Resolution {
        try choose(
            override: UserDefaults.standard.string(forKey: defaultsKey),
            runtime: readLaunchdSockPath(at: plistPath),
            stamp: Bundle.main.object(forInfoDictionaryKey: infoPlistKey) as? String
        )
    }

    /// Resolve the daemon socket path, or throw with an actionable message.
    ///
    /// Callers that also want to report provenance should use `resolveFully`
    /// and read `summary` off the one `Resolution`. There is deliberately no
    /// no-argument `provenance()` companion to this: it would have to resolve
    /// a second time, and two reads of a file that can change between them can
    /// disagree -- printing a provenance line describing a path other than the
    /// one actually dialed. Rare, and precisely the sort of thing nobody would
    /// think to doubt when reading the log afterwards.
    static func resolve() throws -> String {
        try resolveFully().path
    }
}

extension SpeechStackEndpoint.Resolution {
    /// Human-readable note on where the value came from, and what disagreed.
    var summary: String {
        guard let divergence else { return source }
        return "\(source) -- DIVERGENCE: \(divergence)"
    }
}
