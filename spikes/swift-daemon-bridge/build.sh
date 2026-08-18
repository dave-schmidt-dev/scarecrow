#!/usr/bin/env bash
# Build the rendezvous probe in BOTH identities that matter and run each.
#
# A bare CLI inherits the invoking terminal's TCC grants; a signed .app has its
# own identity. Proving only the CLI path would be a false green, so this builds
# and runs both, and the report compares them.
set -euo pipefail
cd "$(dirname "$0")"

IDENTITY="${SIGN_IDENTITY:-Developer ID Application: Zero Delta LLC (US) (4CJ49V6QHW)}"
BUNDLE_ID="dev.zdelta.scarecrow.daemon-probe"
OUT=build
APP="$OUT/ScarecrowProbe.app"

rm -rf "$OUT"; mkdir -p "$OUT" "$APP/Contents/MacOS"

echo "==> building CLI"
xcrun swiftc -O -o "$OUT/probe-cli" SpeechStackProbe.swift

echo "==> building .app bundle"
xcrun swiftc -O -o "$APP/Contents/MacOS/ScarecrowProbe" SpeechStackProbe.swift
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleExecutable</key><string>ScarecrowProbe</string>
  <key>CFBundleIdentifier</key><string>${BUNDLE_ID}</string>
  <key>CFBundleName</key><string>ScarecrowProbe</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>26.0</string>
  <!-- Agent app: no Dock icon, no menu bar. It runs the probe and exits. -->
  <key>LSUIElement</key><true/>
</dict></plist>
PLIST

# Hardened Runtime (--options runtime), NOT App Sandbox. Developer ID +
# notarization requires the former and imposes no container, so a UDS outside
# the app's own directory stays reachable. Sandbox is a Mac App Store
# requirement and is deliberately declined here.
echo "==> signing with: ${IDENTITY}"
codesign --force --options runtime --timestamp=none \
  --sign "$IDENTITY" "$APP" 2>&1 | sed 's/^/    /'
codesign -dv "$APP" 2>&1 | grep -E "Identifier|TeamIdentifier|flags" | sed 's/^/    /'

rm -f /tmp/scarecrow-swift-probe-cli.json /tmp/scarecrow-swift-probe-app.json

echo
echo "==> RUN 1/2: bare CLI (inherits this terminal's TCC grants)"
"$OUT/probe-cli" cli && echo "    CLI: all stages OK" || echo "    CLI: some stage FAILED (see report)"

echo
echo "==> RUN 2/2: signed .app via LaunchServices (its own TCC identity)"
open -W "$APP" 2>&1 | sed 's/^/    /' || true
for _ in $(seq 1 50); do
  [ -f /tmp/scarecrow-swift-probe-app.json ] && break
  /bin/sleep 0.2
done
if [ -f /tmp/scarecrow-swift-probe-app.json ]; then
  cat /tmp/scarecrow-swift-probe-app.json
else
  echo "    NO REPORT: the .app produced no result file within 10s."
  echo "    That is itself a finding — check Console.app for a TCC or Gatekeeper denial."
fi
