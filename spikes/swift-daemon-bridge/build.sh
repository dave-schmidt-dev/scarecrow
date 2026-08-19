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
# main.swift, not SpeechStackProbe.swift: Swift permits top-level statements
# only in a file with that exact name, and this became a multi-file target when
# the endpoint resolver was split out for reuse by the real app.
SRC=(SpeechStackEndpoint.swift main.swift)

# ---------------------------------------------------------------------------
# Resolve the daemon endpoint from its ONE authoritative source.
#
# Under launchd the broker takes a pre-bound fd via launch_activate_socket(3)
# (broker.py:847 -> activation.bind_or_activate), so launchd — not Python —
# owns the production bind path, and the plist's SockPathName is that path.
# Deriving it from $HOME instead would be a guess that happens to be right
# today and diverges silently the moment the checkout moves.
#
# This must fail the BUILD, not the launch: a missing key that stamps an empty
# string turns into an ENOENT at runtime with no breadcrumb back to here.
# ---------------------------------------------------------------------------
LAUNCHD_PLIST="${LAUNCHD_PLIST:-$HOME/Library/LaunchAgents/local.speechd.plist}"

if [ ! -f "$LAUNCHD_PLIST" ]; then
  echo "FATAL: launchd plist not found: $LAUNCHD_PLIST" >&2
  echo "       Install the daemon first (speech-stack/bin/install-daemon.sh)," >&2
  echo "       or point LAUNCHD_PLIST at it." >&2
  exit 1
fi

SOCK_PATH="$(plutil -extract Sockets.Listener.SockPathName raw -o - "$LAUNCHD_PLIST" 2>/dev/null || true)"
if [ -z "$SOCK_PATH" ]; then
  echo "FATAL: Sockets.Listener.SockPathName is absent or empty in $LAUNCHD_PLIST" >&2
  exit 1
fi

# activation.py enforces SUN_PATH_MAX = 104 on the bind side (CV-9). Because
# the value is now installer-authored rather than derived, it can grow; catch
# that here rather than at bind time.
SOCK_BYTES=${#SOCK_PATH}
if [ "$SOCK_BYTES" -ge 104 ]; then
  echo "FATAL: socket path is ${SOCK_BYTES} B, at/over the 104 B sun_path ceiling" >&2
  echo "       $SOCK_PATH" >&2
  exit 1
fi
echo "==> endpoint: $SOCK_PATH (${SOCK_BYTES} B / 104)"

# Cross-check against what Python's socket_path() would independently resolve.
# Nothing in speech-stack enforces that these two agree — dev mode and launchd
# mode bind through different code paths — so a divergence is a real (and
# otherwise silent) desync between client and daemon. Warn, do not fail: dev
# mode legitimately differs, and this spike should still build against it.
PY_SOCK="$(/Users/dave/.venvs/speech/bin/python -c \
  'from speech_stack.daemon.activation import socket_path; print(socket_path())' 2>/dev/null || true)"
if [ -n "$PY_SOCK" ] && [ "$PY_SOCK" != "$SOCK_PATH" ]; then
  echo "WARNING: launchd binds   $SOCK_PATH" >&2
  echo "         Python dials    $PY_SOCK" >&2
  echo "         These disagree. The client will not reach the daemon." >&2
elif [ -n "$PY_SOCK" ]; then
  echo "==> cross-check: Python socket_path() agrees"
fi

rm -rf "$OUT"; mkdir -p "$OUT" "$APP/Contents/MacOS"

echo "==> building CLI"
xcrun swiftc -O -o "$OUT/probe-cli" "${SRC[@]}"

echo "==> building .app bundle"
xcrun swiftc -O -o "$APP/Contents/MacOS/ScarecrowProbe" "${SRC[@]}"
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
  <!-- Stamped from the launchd plist's Sockets.Listener.SockPathName. -->
  <key>SpeechStackSocketPath</key><string>${SOCK_PATH}</string>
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
# A bare CLI has no bundle, so there is no Info.plist to read the stamp from.
# Rather than add a Swift-side env knob that would silently vanish for the
# Finder-launched .app, feed it through NSArgumentDomain: UserDefaults parses
# "-Key value" pairs out of argv automatically, so this exercises the SAME
# UserDefaults branch the shipping override uses.
"$OUT/probe-cli" cli -SpeechStackSocketPath "$SOCK_PATH" \
  && echo "    CLI: all stages OK" || echo "    CLI: some stage FAILED (see report)"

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
