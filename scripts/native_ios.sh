#!/usr/bin/env bash
# The native legs' host-specific questions.
#
# The first two are genuinely iOS-only -- they are about simulators, which the
# Mac leg does not have.  `native_unreadable_project` is not: it is called from
# the shared leg loop and classifies the Mac leg's logs too.  The filename is
# kept because renaming it would churn a file another agent is editing, so the
# scope is written down here instead of implied by the name.
#
# Source, do not execute:  . scripts/native_ios.sh

# A destination string for the best available iOS simulator, or empty.
#
# Resolved rather than written down.  A literal `name=iPhone 17` is correct
# until the next Xcode drops that device, and then it is a hard push-blocker
# for every agent on this machine until someone edits a script -- a gate that
# fails over a device name says nothing about the code being pushed.  Resolving
# by UDID also sidesteps the case where two runtimes offer the same name.
native_ios_destination() {
  xcrun simctl list devices available --json 2> /dev/null | python3 -c '
import json, re, sys
try:
    devices = json.load(sys.stdin).get("devices", {})
except Exception:
    sys.exit(1)
best = None
for runtime, entries in devices.items():
    if "iOS" not in runtime:
        continue
    version = tuple(int(n) for n in re.findall(r"\d+", runtime.split("iOS")[-1])) or (0,)
    for device in entries:
        if not device.get("isAvailable"):
            continue
        name = device.get("name", "")
        # An iPhone ahead of an iPad: this is an iPhone app, and a destination
        # the scheme cannot run is a red leg that measured nothing.
        rank = (1 if name.startswith("iPhone") else 0, version, name)
        if best is None or rank > best[0]:
            best = (rank, device["udid"])
if best is None:
    sys.exit(1)
print("platform=iOS Simulator,id=" + best[1])
'
}

# 1 if log $1 failed for a reason about this machine rather than about the code.
#
# Three agents share one set of simulators, so two pushes landing together can
# leave one of them unable to boot a device.  That is contention, not a broken
# test, and reporting it as a broken test sends someone to debug a phantom in a
# commit that touched no native code.  The lock in scripts/exclusive.py is the
# fix; this is what says so when the lock was not enough.
native_ios_infrastructure_failure() {
  if grep -qE 'Unable to (boot|lookup|monitor)|in current state|Failed to (boot|open) the simulator|simulator device failed|CoreSimulator.*(timed out|not responding)|Timed out waiting.*simulator' \
      "$1" 2> /dev/null; then
    echo 1
  else
    echo 0
  fi
}

# 1 if log $1 shows xcodebuild could not read the project itself.
#
# A separate question from the simulator one, and a separate message, because
# "the simulator could not be started" is the wrong sentence to print at
# somebody whose project file was unreadable.
#
# Anchored on xcodebuild's own `error:` line rather than on the words alone: a
# test asserting a permission failure prints "Operation not permitted" in its
# own output, and misclassifying a real test failure as a machine problem is
# the worse of the two directions -- it tells the author their change is not
# the cause, which is the one thing this classifier must never say wrongly.
#
# Seen for real: macOS revoked this shell's Documents access mid-run, and the
# leg reported `'native/ScarecrowMac.xcodeproj' does not exist` as an ordinary
# test failure under sixty lines of log tail, on a change that touched no
# native code and a project that was sitting there the whole time.
native_unreadable_project() {
  if grep -qE '^[[:space:]]*xcodebuild: error: .*(does not exist|Operation not permitted|Permission denied|cannot be opened|Could not open)' \
      "$1" 2> /dev/null; then
    echo 1
  else
    echo 0
  fi
}
