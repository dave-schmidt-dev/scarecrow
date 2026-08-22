#!/usr/bin/env bash
# Compile and run the endpoint-resolution checks. Not part of the push gate --
# see checks/main.swift for why, and for what is owed at port time.
set -euo pipefail
cd "$(dirname "$0")"
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT
xcrun swiftc -o "$OUT/checks" SpeechStackEndpoint.swift checks/main.swift

# A decoy plist, exported as LAUNCHD_PLIST *before* the binary starts.
#
# It has to be in the environment at exec time, not setenv'd from inside the
# test: a process that sets its own variable and then reads it back proves
# nothing about a variable it inherited, and inheritance is the case that
# differs between a terminal launch and a Finder launch. The checks assert the
# resolver's no-argument default ignores this.
cat > "$OUT/decoy.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Sockets</key><dict>
    <key>Listener</key><dict>
      <key>SockPathName</key><string>/tmp/decoy-from-the-environment.sock</string>
    </dict>
  </dict>
</dict></plist>
PLIST

LAUNCHD_PLIST="$OUT/decoy.plist" DECOY_PLIST="$OUT/decoy.plist" "$OUT/checks"
