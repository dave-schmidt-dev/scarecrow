// Behavioural checks for SpeechStackEndpoint.choose.
//
// WHY THIS IS A SCRIPT AND NOT XCTest. `choose` lives in a spike, and the
// spike has no test target; the gate's native legs are xcodebuild schemes in
// native/ScarecrowMac.xcodeproj, which cannot see this file. Adding a third
// kind of gate leg is a structural change to a script all three agents depend
// on, and is not worth making to cover spike code.
//
// So this is deliberately the weaker thing, said out loud: runnable and
// committed (`./run_checks.sh`) but NOT in the push gate, so it cannot fail a
// push and nothing forces anyone to run it. Treat it as the seed for real
// XCTest cases when the resolver ports into native/ScarecrowCore -- the cases
// below transfer one-for-one, and `choose` is pure precisely so that they can.
//
// The port is tracked in TASKS.md; do not let the resolver land in native/
// without bringing these across.

import Foundation
var fails = 0
func check(_ label: String, _ cond: Bool, _ detail: String = "") {
    print("\(cond ? "ok  " : "FAIL") \(label)\(detail.isEmpty ? "" : "  [\(detail)]")")
    if !cond { fails += 1 }
}
typealias E = SpeechStackEndpoint

// 1. override alone wins, quietly
var r = try! E.choose(override: "/a/sock", runtime: nil, stamp: nil)
check("override alone wins", r.path == "/a/sock" && r.divergence == nil, r.source)

// 2. override disagreeing with launchd is reported (it will not connect)
r = try! E.choose(override: "/a/sock", runtime: "/b/sock", stamp: "/a/sock")
check("override vs launchd reported", r.path == "/a/sock" && (r.divergence?.contains("launchd binds /b/sock") ?? false), r.divergence ?? "nil")

// 3. override disagreeing with the STAMP alone is silent -- that is its job
r = try! E.choose(override: "/a/sock", runtime: "/a/sock", stamp: "/old/sock")
check("override vs stamp stays quiet", r.divergence == nil, r.divergence ?? "nil")

// 4. runtime beats stamp and says the daemon moved
r = try! E.choose(override: nil, runtime: "/new/sock", stamp: "/old/sock")
check("runtime wins over stamp", r.path == "/new/sock" && (r.divergence?.contains("built against /old/sock") ?? false), r.divergence ?? "nil")

// 5. agreement is silent
r = try! E.choose(override: nil, runtime: "/same", stamp: "/same")
check("agreement is silent", r.path == "/same" && r.divergence == nil)

// 6. unreadable plist falls back to the stamp and says so
r = try! E.choose(override: nil, runtime: nil, stamp: "/stamped")
check("stamp fallback", r.path == "/stamped" && r.source.contains("unreadable"), r.source)

// 7. empty strings are not values
r = try! E.choose(override: "", runtime: "", stamp: "/stamped")
check("empty treated as absent", r.path == "/stamped")

// 8. nothing configured throws
do { _ = try E.choose(override: nil, runtime: nil, stamp: nil); check("notConfigured throws", false) }
catch { check("notConfigured throws", "\(error)".contains("No speech-stack socket path")) }

// 9. the sun_path ceiling is enforced on the WINNER, not just the stamp
let long = "/" + String(repeating: "x", count: 110)
do { _ = try E.choose(override: nil, runtime: long, stamp: "/short"); check("sun_path enforced on winner", false) }
catch { check("sun_path enforced on winner", "\(error)".contains("104 B sun_path ceiling")) }

// ---------------------------------------------------------------------------
// Cases 1-9 all enter at `choose`, which takes the runtime path as a plain
// argument. That made the plist READ itself unobservable here: an earlier
// draft of `readLaunchdSockPath` defaulted to $LAUNCHD_PLIST, walking into the
// exact terminal-vs-Finder asymmetry this spike exists to catch, and every one
// of the nine cases above passed the whole time. These four cover the read.

let decoy = ProcessInfo.processInfo.environment["DECOY_PLIST"] ?? ""

// 10. the fixture is actually readable -- without this the next case passes
//     for the boring reason that nothing parsed at all.
check(
    "decoy plist parses",
    E.readLaunchdSockPath(at: decoy) == "/tmp/decoy-from-the-environment.sock",
    E.readLaunchdSockPath(at: decoy) ?? "nil")

// 11. THE POINT. run_checks.sh exports LAUNCHD_PLIST=<decoy>; the no-argument
//     read must still read the default location.
//
//     Asserted as an equality against the explicit default read, not as
//     `!= decoyValue`. An inequality here is satisfied by any difference at
//     all -- including nil from a resolver broken in some unrelated way -- so
//     it would go green for reasons that have nothing to do with the
//     environment. The equality has one way to pass.
//
//     ON STRENGTH, because this case's is machine-dependent and saying so is
//     cheaper than pretending otherwise. Where the daemon is installed both
//     sides parse a real plist and the case exercises the whole read. Where it
//     is not, both sides are nil and the comparison is nil-vs-nil.
//
//     It still discriminates in that weak mode, and not by luck: case 10 pins
//     the decoy read as NON-nil, so a resolver that consulted the environment
//     would return the decoy from the left-hand side and fail this equality
//     against a nil right-hand side. Cases 10 and 12 are what make 11 sound
//     without an installed daemon -- they are not padding.
//
//     Not asserted as non-nil, which was the other option: that converts "no
//     daemon on this machine" into a red check, and a check that fails for a
//     reason that isn't real gets ignored, then deleted.
//
//     Making it machine-INdependent was tried and abandoned: pointing the
//     default at a fixture would need $HOME honoured, and NSHomeDirectory()
//     reads getpwuid, so `HOME=/tmp/x` leaves it answering /Users/dave.
//     Measured, not assumed -- a fixture "home" that is silently the real home
//     is the same false-green this file exists to avoid.
let defaultRead = E.readLaunchdSockPath(at: E.defaultLaunchdPlistPath)
check(
    "no-arg read ignores $LAUNCHD_PLIST",
    E.readLaunchdSockPath() == defaultRead,
    "default=\(E.defaultLaunchdPlistPath)")
if defaultRead == nil {
    print(
        "     note: no daemon installed here, so case 11 compared nil to nil. "
            + "It still fails if the env is consulted (see case 10), but no "
            + "plist was parsed on the default path.")
}

// 12. ...and case 11 is only meaningful if the decoy differs from the default,
//     which on a machine with no daemon installed it does (nil vs the decoy).
check(
    "decoy is distinguishable from the default",
    E.readLaunchdSockPath(at: decoy) != E.readLaunchdSockPath(at: E.defaultLaunchdPlistPath))

// 13. a missing plist is nil, never a throw: the runtime read is additive to
//     the stamp, so it must not invent a failure the app did not have before.
check("missing plist reads as nil", E.readLaunchdSockPath(at: "/nonexistent/x.plist") == nil)

print(fails == 0 ? "\nALL PASS" : "\n\(fails) FAILED")
exit(fails == 0 ? 0 : 1)
