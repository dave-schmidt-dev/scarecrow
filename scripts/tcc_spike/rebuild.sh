#!/usr/bin/env bash
# rebuild.sh — convenience wrapper for the TCC spike's build/re-sign loop.
#
# Rebuilds the companion app and ad-hoc-re-signs it via build.sh in one
# command, so the operator can iterate quickly while a real Apple Developer
# ID is still being sorted out. Defaults to SIGN_IDENTITY=- (ad-hoc); export
# SIGN_IDENTITY (and optionally ENTITLEMENT_VARIANT) before invoking to sign
# with a real Developer ID instead.
#
# This script does NOT bootstrap launch agents, call launchctl/tccutil, or
# otherwise touch TCC. It only builds and (optionally, with --relaunch)
# restarts the already-built app.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export SIGN_IDENTITY="${SIGN_IDENTITY:--}"
export ENTITLEMENT_VARIANT="${ENTITLEMENT_VARIANT:-default}"

RELAUNCH=0
for arg in "$@"; do
  case "$arg" in
    --relaunch) RELAUNCH=1 ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

bash "$ROOT/scripts/tcc_spike/build.sh"

APP="$ROOT/companion/build/Scarecrow Companion.app"
echo "Signing identity: $SIGN_IDENTITY"
echo "Reminder: an ad-hoc (-) identity is cdhash-tied, so macOS re-prompts for consent after every rebuild (expected — spike case C11)."
echo "Built app: $APP"

if [[ "$RELAUNCH" -eq 1 ]]; then
  pkill -f 'Scarecrow Companion.app/Contents/MacOS/ScarecrowCompanion' || true
  open "$APP"
fi
