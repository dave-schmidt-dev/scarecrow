#!/usr/bin/env bash
# Pull ScarecrowLog's file sink off a physical iPhone.
#
# The unified log cannot be retrieved from a device without a sysdiagnose, so
# ScarecrowLog also writes Library/Application Support/Scarecrow/Logs inside
# the app container. Only a Development-signed build with get-task-allow
# exposes that container to devicectl.
#
# Usage: scripts/pull_device_log.sh [device-udid] [destination-dir]
#   With no device, the single connected device is used.

set -euo pipefail

BUNDLE_ID="com.zerodelta.scarecrow.ios"
CONTAINER_PATH="Library/Application Support/Scarecrow/Logs"
DEVICE="${1:-}"
DEST="${2:-.logs/device}"

if [ -z "$DEVICE" ]; then
    DEVICE=$(xcrun devicectl list devices --quiet --json-output /dev/stdout \
        | python3 -c 'import json,sys; d=json.load(sys.stdin)["result"]["devices"]; print(d[0]["identifier"] if len(d)==1 else "")')
    if [ -z "$DEVICE" ]; then
        echo "Pass a device UDID: zero or several devices are connected." >&2
        echo "  xcrun devicectl list devices" >&2
        exit 2
    fi
fi

mkdir -p "$DEST"

# Listing first turns "the app never wrote a log" into a distinct, readable
# failure instead of an opaque copy error.
echo "listing $CONTAINER_PATH on $DEVICE" >&2
if ! xcrun devicectl device info files \
    --device "$DEVICE" \
    --domain-type appDataContainer \
    --domain-identifier "$BUNDLE_ID" \
    --username mobile \
    "$CONTAINER_PATH" 2>&1 | tee "$DEST/listing.txt"; then
    echo "No log directory in the container. Launch the app once: it writes" >&2
    echo "the banner at startup, before any recording." >&2
    exit 1
fi

echo "copying to $DEST" >&2
xcrun devicectl device copy from \
    --device "$DEVICE" \
    --domain-type appDataContainer \
    --domain-identifier "$BUNDLE_ID" \
    -u mobile \
    --source "$CONTAINER_PATH" \
    --destination "$DEST"

echo >&2
echo "warnings and errors:" >&2
grep -hE ' (WARN |ERROR) ' "$DEST"/Logs/scarecrow.log* 2>/dev/null || echo "  (none)" >&2
