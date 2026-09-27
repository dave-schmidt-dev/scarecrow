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
devices_json=''

cleanup() {
    [[ -z "$devices_json" ]] || rm -f -- "$devices_json"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

if [ -z "$DEVICE" ]; then
    # --json-output needs a real file: devicectl opens it for writing and
    # /dev/stdout fails with NSPOSIXErrorDomain 22 under command substitution.
    #
    # `list devices` also reports every *paired* device, not the connected
    # ones -- tunnelState reads "disconnected" even for a device that just
    # accepted a launch, because the tunnel is raised on demand. So auto-detect
    # only when the pairing list is unambiguous, and otherwise name the
    # candidates rather than telling the caller to go run another command.
    devices_json=$(mktemp -t scarecrow-devices)
    xcrun devicectl list devices --quiet --json-output "$devices_json" >/dev/null 2>&1 || true
    DEVICE=$(python3 "$(dirname "$0")/pick_device.py" "$devices_json") || exit 2
fi

mkdir -p "$DEST"

# Listing first turns "the app never wrote a log" into a distinct, readable
# failure instead of an opaque copy error.
echo "listing $CONTAINER_PATH on $DEVICE" >&2
# Not `devicectl ... | tee`: in a pipeline $? is tee's status, and tee always
# succeeds. pipefail happens to rescue that today, but the check should not
# depend on a shell option set thirty lines away -- capture, test, then write.
set +e
listing=$(xcrun devicectl device info files \
    --device "$DEVICE" \
    --domain-type appDataContainer \
    --domain-identifier "$BUNDLE_ID" \
    --username mobile \
    --subdirectory "$CONTAINER_PATH" 2>&1)
listing_status=$?
set -e
printf '%s\n' "$listing" | tee "$DEST/listing.txt"

if [ "$listing_status" -ne 0 ]; then
    echo >&2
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

# `copy from` flattens the source directory onto the destination, so the logs
# land in $DEST directly rather than under $DEST/Logs. Find them rather than
# guessing: a glob that misses prints "(none)" and reads as "no warnings",
# which is the opposite of what an unmatched path means.
pulled=()
while IFS= read -r -d '' f; do
    pulled+=("$f")
done < <(find "$DEST" -name 'scarecrow.log*' -type f -print0)

echo >&2
if [ ${#pulled[@]} -eq 0 ]; then
    echo "No scarecrow.log under $DEST -- the copy produced nothing." >&2
    exit 1
fi

echo "pulled ${#pulled[@]} file(s):" >&2
for f in "${pulled[@]}"; do
    echo "  $f ($(wc -c < "$f" | tr -d ' ') bytes)" >&2
done

echo >&2
echo "warnings and errors:" >&2
if ! grep -hE ' (WARN |ERROR) ' "${pulled[@]}"; then
    echo "  (none)" >&2
fi
