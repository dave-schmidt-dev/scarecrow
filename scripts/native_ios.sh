#!/usr/bin/env bash
# The iOS leg's two host-specific questions.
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
