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

print(fails == 0 ? "\nALL PASS" : "\n\(fails) FAILED")
exit(fails == 0 ? 0 : 1)
