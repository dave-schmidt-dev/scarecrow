// Rendezvous probe: can a Swift Mac client reach the speech-stack daemon?
//
// The hybrid architecture (Swift UI + capture, Python speech/summarization
// daemon) rests on ONE assumption: a Swift process can dial speech-stack's
// Unix-domain socket and speak its frozen frame protocol. That assumption has
// two halves, and only the first is obvious:
//
//   1. The wire format. Documented and wire-stable in
//      speech_stack/daemon/protocol.py: [u32 BE length][u8 type][payload],
//      where `length` counts the type byte plus payload. Control frames carry
//      UTF-8 JSON; AUDIO frames carry raw little-endian float32 PCM. Trivial.
//
//   2. The RENDEZVOUS. socket_path() = state_dir() / "speechd.sock", and
//      state_dir() resolves through Python's Path(__file__) — which is why
//      scarecrow pins speech-stack as an EDITABLE install (S-INV-3: the
//      cross-process GPU lock must resolve to one shared location). A Swift
//      client cannot call that function, so it must learn the path some other
//      way. Worse, on this machine the path lands inside ~/Documents, which is
//      a TCC-protected location for a GUI app.
//
// Whether TCC gates an AF_UNIX connect() into a protected directory is NOT
// something to reason about from the armchair — POSIX permits it (the socket is
// mode 0600, owner dave), TCC is the open question. So this probe measures it,
// and measures it from BOTH identities that matter:
//
//   - a bare swiftc CLI run from Terminal, which INHERITS Terminal's TCC grants
//   - the same code inside a signed .app launched from Finder, which has its own
//
// Testing only the CLI would produce a false green. The difference between the
// two runs is the actual finding.
//
// Each stage is reported separately (stat the dir, stat the socket, connect,
// status request, stt_pcm round trip) so a failure localizes instead of
// collapsing into "it didn't work".

import Foundation

// MARK: - Frozen protocol constants
//
// These are COPIED, not imported, and that is a cross-language skew footgun
// worth naming: speech_stack/daemon/protocol.py is the authority. FrameType
// values are documented as never-renumbered and PROTOCOL_VERSION is echoed in
// every REQUEST, so a bumped daemon rejects a stale client with a typed error
// naming both versions rather than misparsing it. A real client should assert
// this at build time against the Python source.
let PROTOCOL_VERSION = 2          // protocol.py:47
let MAX_FRAME_BYTES = 64 * 1024 * 1024  // protocol.py:54

enum FrameType: UInt8 {
    case request = 1
    case result = 2
    case error = 3
    case audioMeta = 4
    case audio = 5
    case end = 6
    case status = 7
}

// MARK: - Stage reporting

struct Stage: Encodable {
    let name: String
    let ok: Bool
    let detail: String
    let errnoValue: Int32?
    let millis: Double

    enum CodingKeys: String, CodingKey {
        case name, ok, detail, millis
        case errnoValue = "errno"
    }
}

var stages: [Stage] = []

@discardableResult
func stage(_ name: String, _ body: () throws -> String) -> Bool {
    let t0 = Date()
    do {
        let detail = try body()
        stages.append(Stage(name: name, ok: true, detail: detail, errnoValue: nil,
                            millis: Date().timeIntervalSince(t0) * 1000))
        return true
    } catch let e as ProbeError {
        stages.append(Stage(name: name, ok: false, detail: e.message, errnoValue: e.code,
                            millis: Date().timeIntervalSince(t0) * 1000))
        return false
    } catch {
        stages.append(Stage(name: name, ok: false, detail: "\(error)", errnoValue: nil,
                            millis: Date().timeIntervalSince(t0) * 1000))
        return false
    }
}

/// Write the JSON report and exit. Declared as a func (not inline tail code)
/// so an early failure — an unresolvable endpoint — still produces a report
/// instead of a silent non-zero exit with nothing on disk to read.
func emitReport(context: String, socketPath: String = "<unresolved>") -> Never {
    let report = Report(
        context: context,
        socketPath: socketPath,
        executable: CommandLine.arguments.first ?? "?",
        bundleIdentifier: Bundle.main.bundleIdentifier,
        stages: stages,
        allOK: stages.allSatisfy(\.ok)
    )
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    let json = (try? encoder.encode(report)).flatMap { String(data: $0, encoding: .utf8) } ?? "{}"
    try? json.write(toFile: "/tmp/scarecrow-swift-probe-\(context).json",
                    atomically: true, encoding: .utf8)
    print(json)
    exit(report.allOK ? 0 : 1)
}

struct ProbeError: Error {
    let message: String
    let code: Int32?
    init(_ message: String, code: Int32? = nil) {
        // errno is captured by the CALLER at the failure site; by the time a
        // message is formatted another libc call may already have clobbered it.
        self.message = message
        self.code = code
    }
}

func errnoName(_ code: Int32) -> String {
    "\(code) \(String(cString: strerror(code)))"
}

// MARK: - Unix-domain socket

func connectUDS(path: String, timeout: TimeInterval) throws -> Int32 {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    if fd < 0 { throw ProbeError("socket() failed: \(errnoName(errno))", code: errno) }

    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let pathBytes = Array(path.utf8)
    let capacity = MemoryLayout.size(ofValue: addr.sun_path)
    guard pathBytes.count < capacity else {
        close(fd)
        // sun_path is 104 bytes on Darwin. A deep checkout path can genuinely
        // overflow it, which is its own argument for relocating the socket.
        throw ProbeError("socket path \(pathBytes.count) B exceeds sun_path \(capacity) B")
    }
    withUnsafeMutablePointer(to: &addr.sun_path) { raw in
        raw.withMemoryRebound(to: CChar.self, capacity: capacity) { dst in
            for (i, b) in pathBytes.enumerated() { dst[i] = CChar(bitPattern: b) }
            dst[pathBytes.count] = 0
        }
    }

    let rc = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    if rc != 0 {
        let e = errno
        close(fd)
        throw ProbeError("connect() failed: \(errnoName(e))", code: e)
    }

    var tv = timeval(tv_sec: Int(timeout), tv_usec: 0)
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
    return fd
}

func writeAll(_ fd: Int32, _ data: Data) throws {
    try data.withUnsafeBytes { (buf: UnsafeRawBufferPointer) in
        var sent = 0
        while sent < buf.count {
            let n = Darwin.write(fd, buf.baseAddress!.advanced(by: sent), buf.count - sent)
            if n <= 0 { throw ProbeError("write() failed: \(errnoName(errno))", code: errno) }
            sent += n
        }
    }
}

func readExact(_ fd: Int32, _ count: Int) throws -> Data {
    var out = [UInt8](repeating: 0, count: count)
    var got = 0
    try out.withUnsafeMutableBytes { (buf: UnsafeMutableRawBufferPointer) in
        while got < count {
            let n = Darwin.read(fd, buf.baseAddress!.advanced(by: got), count - got)
            if n == 0 {
                throw ProbeError("stream closed after \(got)/\(count) B (no RESULT frame)")
            }
            if n < 0 { throw ProbeError("read() failed: \(errnoName(errno))", code: errno) }
            got += n
        }
    }
    return Data(out)
}

// MARK: - Frames

func encodeFrame(_ type: FrameType, _ payload: Data) -> Data {
    // length counts the type byte + payload — NOT itself. protocol.py:103.
    var out = Data(capacity: 5 + payload.count)
    var beLen = UInt32(1 + payload.count).bigEndian
    withUnsafeBytes(of: &beLen) { out.append(contentsOf: $0) }
    out.append(type.rawValue)
    out.append(payload)
    return out
}

func encodeJSON(_ type: FrameType, _ obj: [String: Any]) throws -> Data {
    let payload = try JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
    return encodeFrame(type, payload)
}

func readFrame(_ fd: Int32) throws -> (FrameType, Data) {
    let header = try readExact(fd, 4)
    let bodyLen = header.withUnsafeBytes { $0.load(as: UInt32.self).bigEndian }
    // Bound the allocation BEFORE touching the body — the same ceiling the
    // Python reader enforces (protocol.py: a length above MAX_FRAME_BYTES is a
    // protocol error, rejected without reading the oversized body).
    guard bodyLen >= 1, Int(bodyLen) <= MAX_FRAME_BYTES else {
        throw ProbeError("frame length \(bodyLen) B outside [1, \(MAX_FRAME_BYTES)]")
    }
    let body = try readExact(fd, Int(bodyLen))
    guard let type = FrameType(rawValue: body[body.startIndex]) else {
        throw ProbeError("unknown frame type tag \(body[body.startIndex])")
    }
    return (type, body.dropFirst().withUnsafeBytes { Data($0) })
}

func request(socketPath: String, kind: String, params: [String: Any],
             audio: Data? = nil, timeout: Double) throws -> [String: Any] {
    let fd = try connectUDS(path: socketPath, timeout: timeout + 15.0)  // client.py _READ_MARGIN
    defer { close(fd) }

    let req: [String: Any] = [
        "protocol_version": PROTOCOL_VERSION,
        "request_id": UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased(),
        "kind": kind,
        "params": params,
        "lane": "interactive",
        "timeout": timeout,
    ]
    try writeAll(fd, try encodeJSON(.request, req))
    if let audio { try writeAll(fd, encodeFrame(.audio, audio)) }

    let (type, payload) = try readFrame(fd)
    let obj = (try? JSONSerialization.jsonObject(with: payload)) as? [String: Any] ?? [:]
    switch type {
    case .result, .status:
        // The frame body is an ENVELOPE: {"request_id": ..., "result": {...}}.
        // client.py:196 returns `decode_json(body).get("result", {})`, so the
        // payload a caller wants is one level down. Reading the envelope as the
        // result is a silent-wrong-answer bug, not a crash — it just looks like
        // a missing key.
        return obj["result"] as? [String: Any] ?? [:]
    case .error:
        // PM-3: `Busy` is BACKPRESSURE ("skip this tick"), not a transcription
        // failure. INV-6 requires it stay visible rather than vanish as a
        // silent tick — but a real client must not count it as an error.
        let cls = obj["error"] as? String ?? obj["type"] as? String ?? "unknown"
        throw ProbeError("daemon ERROR frame [\(cls)]: \(obj["message"] as? String ?? "\(obj)")")
    default:
        throw ProbeError("unexpected frame type \(type) (expected RESULT)")
    }
}

// MARK: - Probe

// Derive the context from the bundle, not just argv: a Finder double-click
// passes no arguments, and that launch is precisely the one whose TCC identity
// differs from Terminal's.
let context = CommandLine.arguments.count > 1
    ? CommandLine.arguments[1]
    : (Bundle.main.bundleIdentifier != nil ? "app" : "cli")
// The rendezvous is resolved, not derived. See SpeechStackEndpoint.swift for
// why guessing the path from $HOME is the wrong answer even though it happens
// to be correct on this machine today.
// Resolution is itself a reported stage: under the .app identity it exercises
// a bundle read, and a stage that fails here must be distinguishable from a
// daemon that is merely down.
// LAUNCHD_PLIST is read HERE, not inside the resolver. The resolver ships; a
// hidden env default in it would resolve one way under a terminal and another
// under Finder, which is the asymmetry this spike exists to catch rather than
// commit. Pointing the probe elsewhere is the probe operator's choice, so it
// is made explicitly, at the call.
let probePlistOverride = ProcessInfo.processInfo.environment["LAUNCHD_PLIST"]

var resolved = ""
guard stage("resolve_endpoint", {
    // Resolved ONCE: `resolve()` plus a separate `provenance()` would read the
    // plist twice and could describe a different path than the one dialed.
    let resolution = try SpeechStackEndpoint.resolveFully(plistPath: probePlistOverride)
    resolved = resolution.path
    return "\(resolved) via \(resolution.summary)"
}) else {
    emitReport(context: context)
}
let socketPath = resolved
let stateDir = (socketPath as NSString).deletingLastPathComponent

// Stage 1/2 separate "can this identity SEE the protected path" from "can it
// connect", so a TCC denial on ~/Documents is distinguishable from a daemon
// that simply isn't listening.
stage("stat_state_dir") {
    var st = stat()
    if stat(stateDir, &st) != 0 {
        throw ProbeError("stat(\(stateDir)) failed: \(errnoName(errno))", code: errno)
    }
    return "mode \(String(st.st_mode & 0o7777, radix: 8)) uid \(st.st_uid)"
}

stage("stat_socket") {
    var st = stat()
    if stat(socketPath, &st) != 0 {
        throw ProbeError("stat(socket) failed: \(errnoName(errno))", code: errno)
    }
    let isSock = (st.st_mode & S_IFMT) == S_IFSOCK
    return "mode \(String(st.st_mode & 0o7777, radix: 8)) uid \(st.st_uid) socket=\(isSock)"
}

// ---------------------------------------------------------------------------
// Is a FILE-CONTENT read under this identity TCC-free?
//
// `stat` and `connect` were already measured and are not gated; enumeration
// is. A content read sits between them and was never measured, so
// "~/Library/LaunchAgents is unprotected" has been an assumption. It matters
// because a runtime read of the launchd plist would let the app self-heal
// after a daemon reinstall instead of needing a rebuild to re-stamp.
//
// ANSWERED, and the answer is now wired in. Under the signed .app this read
// costs 0.47 ms with zero prompts and zero grants, and it is evidence rather
// than an unfalsifiable pass because the negative control below was denied
// EPERM under the same identity. Resolution now goes UserDefaults -> launchd
// plist -> build-time stamp; see SpeechStackEndpoint.choose for why the stamp
// is kept rather than replaced.
//
// That rewiring changes what this stage can prove, which is the point of this
// note. It used to compare the plist against `resolved`, and `resolved` was
// the stamp -- an informative comparison. Now `resolved` IS this plist value
// whenever no override is set, so that comparison would be the plist against
// itself: permanently true, and unable to fail. The baseline moved, so the
// comparison moves with it, to the stamp.
// ---------------------------------------------------------------------------
let launchdPlist = probePlistOverride ?? SpeechStackEndpoint.defaultLaunchdPlistPath

stage("read_launchd_plist") {
    let data = try Data(contentsOf: URL(fileURLWithPath: launchdPlist))
    let obj = try PropertyListSerialization.propertyList(
        from: data, options: [], format: nil)
    guard let dict = obj as? [String: Any],
          let sockets = dict["Sockets"] as? [String: Any],
          let listener = sockets["Listener"] as? [String: Any],
          let sockPath = listener["SockPathName"] as? String
    else {
        throw ProbeError("read \(data.count) B but Sockets.Listener.SockPathName is absent")
    }
    // Compared against the STAMP, not against `resolved`. `resolved` now
    // prefers this same value, so comparing to it would be comparing this
    // read to itself. The stamp is the only independent record of where the
    // daemon was when this binary was built, which makes "has it moved since"
    // answerable at all.
    let stamp = Bundle.main.object(forInfoDictionaryKey: SpeechStackEndpoint.infoPlistKey)
        as? String
    let verdict: String
    switch stamp {
    case .none, .some(""):
        // The bare CLI has no bundle, so there is nothing to compare against.
        // Saying so beats reporting agreement that was never tested.
        verdict = "no build-time stamp in this identity (bare CLI) -- drift undetectable here"
    case .some(let stamped) where stamped == sockPath:
        verdict = "agrees_with_stamp=true"
    case .some(let stamped):
        verdict = "agrees_with_stamp=false -- built against \(stamped), launchd now binds \(sockPath)"
    }
    return "\(data.count) B read; SockPathName=\(sockPath); \(verdict)"
}

// NEGATIVE CONTROL, and the reason this measurement means anything.
//
// A successful read above is consistent with two very different worlds: the
// path is genuinely ungated, OR this identity can read anything and the probe
// cannot detect a denial at all. Without a read that MUST fail, the stage
// above is an instrument with no demonstrated ability to report the thing it
// is looking for.
//
// TCC.db is gated behind Full Disk Access, which is not user-promptable from
// a process — it is granted only in System Settings. So this is expected to
// fail with EPERM, silently, leaving no grant behind and the machine as
// found. `ok: true` here does NOT mean success: it means this identity holds
// FDA and every other TCC result in this report is uninformative.
//
// Its verdict is INVERTED against every other stage here, so it is reported
// inverted too: `ok: true` means the read was correctly denied and the
// instrument works. Reporting a denial as `ok: false` would drag `allOK` to
// false on a perfectly healthy run — a false red, and the same defect class
// this whole probe is written to avoid.
stage("read_protected_control_denied_as_expected") {
    let tccDB = (NSHomeDirectory() as NSString)
        .appendingPathComponent("Library/Application Support/com.apple.TCC/TCC.db")
    do {
        let data = try Data(contentsOf: URL(fileURLWithPath: tccDB))
        throw ProbeError(
            "READ \(data.count) B — CONTROL DID NOT FAIL. This identity holds "
            + "Full Disk Access, so read_launchd_plist proves nothing about TCC "
            + "under it. Treat this run's TCC verdict as uninformative.")
    } catch let e as ProbeError {
        throw e  // the unexpected-success case above, not a denial
    } catch {
        return "denied as expected (\(error)) — the instrument can see a TCC "
            + "refusal under this identity, so read_launchd_plist is evidence"
    }
}

// OPT-IN for the same reason the enumeration stage is: this one reads a file
// INSIDE the TCC-protected tree, and if content reads there are gated it
// prompts and leaves a real Documents grant behind. Unattended, it would also
// hang on a dialog nobody is awake to answer.
//
// It exists because `read_launchd_plist` does NOT settle the protected-tree
// case: ~/Library/LaunchAgents is very likely not protected at all, so a
// successful read there says nothing about ~/Documents. Set
// PROBE_PROTECTED_READ=1 at a keyboard to close that gap, and reset the grant
// afterwards with `tccutil reset SystemPolicyDocumentsFolder <bundle-id>`.
if ProcessInfo.processInfo.environment["PROBE_PROTECTED_READ"] != nil {
    stage("read_file_in_protected_dir") {
        // A known exact path -- never a name discovered by enumerating, which
        // is the call that actually costs a prompt.
        let probeFile = (stateDir as NSString).appendingPathComponent("gpu.lock")
        let data = try Data(contentsOf: URL(fileURLWithPath: probeFile))
        return "\(data.count) B read from \(probeFile) — a content read inside "
            + "the protected tree is NOT gated"
    }
}

// OPT-IN, not opt-out. This stage is the one that costs something: it is the
// only call here that TCC gates, so running it prompts the user and leaves a
// real Documents-folder grant behind on a machine that had none. The finding
// it produced is recorded in README.md and does not need re-deriving on every
// build. Set PROBE_ENUM=1 to reproduce it deliberately.
if ProcessInfo.processInfo.environment["PROBE_ENUM"] != nil {
    stage("list_state_dir") {
    // Directory ENUMERATION is what TCC classically blocks, and it can differ
    // from a direct stat of a known path. Probing both narrows the mechanism.
        let names = try FileManager.default.contentsOfDirectory(atPath: stateDir)
        return "\(names.count) entries: \(names.sorted().joined(separator: ","))"
    }
}

let connected = stage("connect") {
    let fd = try connectUDS(path: socketPath, timeout: 5.0)
    close(fd)
    return "AF_UNIX connect() succeeded"
}

if connected {
    stage("status_request") {
        let reply = try request(socketPath: socketPath, kind: "status", params: [:], timeout: 10.0)
        let keys = reply.keys.sorted().prefix(8).joined(separator: ",")
        return "RESULT keys: \(keys)"
    }

    stage("stt_pcm_roundtrip") {
        // 0.5 s of silence at 16 kHz — the same shape require_daemon_ready()
        // uses for its real-inference readiness probe. Silence transcribing to
        // empty text is a PASS: it proves the AUDIO frame reached the model,
        // which is the only thing this stage is asking.
        let samples = [Float](repeating: 0.0, count: 8000)
        let pcm = samples.withUnsafeBufferPointer { Data(buffer: $0) }
        let reply = try request(socketPath: socketPath, kind: "stt_pcm",
                                params: ["sample_rate": 16000], audio: pcm, timeout: 120.0)
        guard let text = reply["text"] as? String else {
            throw ProbeError("RESULT had no `text` key: \(reply)")
        }
        return "\(pcm.count) B float32 -> text=\"\(text)\""
    }
}

// MARK: - Report
//
// Written to /tmp (deliberately NOT a protected location) because the .app
// context has no attached terminal — if results went to stdout only, the run
// that matters most would report nothing.

struct Report: Encodable {
    let context: String
    let socketPath: String
    let executable: String
    let bundleIdentifier: String?
    let stages: [Stage]
    let allOK: Bool
}

emitReport(context: context, socketPath: socketPath)
