#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SOURCE="$ROOT/companion"
OUT="$ROOT/companion/build/Scarecrow Companion.app"
SIGN_IDENTITY="${SIGN_IDENTITY:--}"
ENTITLEMENT_VARIANT="${ENTITLEMENT_VARIANT:-default}"
ENTITLEMENTS="$SOURCE/entitlements/$ENTITLEMENT_VARIANT.plist"

if [[ ! -f "$ENTITLEMENTS" ]]; then
  echo "Unknown ENTITLEMENT_VARIANT: $ENTITLEMENT_VARIANT" >&2
  exit 2
fi
if [[ ! -x "$ROOT/.venv/bin/python" || ! -f "$ROOT/scripts/tcc_spike/capture_stub.py" ]]; then
  echo "T-b requires this checkout's .venv/bin/python and scripts/tcc_spike/capture_stub.py" >&2
  exit 2
fi

rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources" "$OUT/Contents/Library/LaunchAgents" \
  "$OUT/Contents/Resources/CaptureHelper.app/Contents/MacOS"
cp "$SOURCE/Info.plist" "$OUT/Contents/Info.plist"
cp "$SOURCE/launchagents/dev.zdelta.scarecrow.companion."*.plist "$OUT/Contents/Library/LaunchAgents/"
cp "$SOURCE/CaptureHelper-Info.plist" "$OUT/Contents/Resources/CaptureHelper.app/Contents/Info.plist"
cat > "$OUT/Contents/Resources/PythonCaptureLauncher" <<EOF
#!/usr/bin/env bash
exec "$ROOT/.venv/bin/python" "$ROOT/scripts/tcc_spike/capture_stub.py" --output /tmp/scarecrow-tcc-T-b.health.json
EOF
chmod 0755 "$OUT/Contents/Resources/PythonCaptureLauncher"

compile() {
  local source="$1" output="$2"
  local bridge_object="$ROOT/companion/build/TapCapture.o"
  xcrun clang -fobjc-arc -isysroot "$(xcrun --show-sdk-path)" -target arm64-apple-macosx14.2 \
    -c "$SOURCE/Sources/TapCapture.m" -o "$bridge_object"
  xcrun swiftc -sdk "$(xcrun --show-sdk-path)" -target arm64-apple-macosx14.2 \
    -framework AppKit -framework AVFoundation -framework CoreAudio -framework ServiceManagement \
    "$bridge_object" "$source" -o "$output"
}

compile "$SOURCE/Sources/ScarecrowCompanion.swift" "$OUT/Contents/MacOS/ScarecrowCompanion"
compile "$SOURCE/Sources/CaptureHelper.swift" "$OUT/Contents/Resources/CaptureHelper.app/Contents/MacOS/CaptureHelper"

codesign --force --sign "$SIGN_IDENTITY" --identifier dev.zdelta.scarecrow.capture-helper \
  --options runtime --entitlements "$ENTITLEMENTS" \
  "$OUT/Contents/Resources/CaptureHelper.app"
codesign --force --sign "$SIGN_IDENTITY" --options runtime --entitlements "$ENTITLEMENTS" \
  "$OUT"
codesign --verify --deep --strict --verbose=2 "$OUT"
codesign -dv --verbose=4 "$OUT" 2>&1
echo "Designated requirement:"
codesign -d -r- "$OUT" 2>&1 | sed -n '/designated/,/requirements/p'
echo "Built: $OUT"
