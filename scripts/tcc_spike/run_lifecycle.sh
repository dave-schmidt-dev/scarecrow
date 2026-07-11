#!/usr/bin/env bash
# run_lifecycle.sh — guided, cert-free Phase 0 TCC lifecycle driver.
#
# Walks the operator through every TCC spike case that can be evaluated WITHOUT
# an Apple Developer ID (ad-hoc signing):
#   C1       mic grant
#   C2       system-audio grant (non-silent tap frames)
#   C10      silent-denial trap (synthetic control)
#   C4-attr  cert-free F4 attribution probe for T-a and T-b
#   C11      ad-hoc rebuild re-prompt control
#
# It is interactive by design: it pauses for you to click consent prompts, and
# it DOES bootstrap/bootout throwaway LaunchAgents for the attribution probe
# (cleaned up on exit via trap). It does NOT reset your existing TCC grants:
# C3 (deny+recovery) and C8 (tccutil double-reset) use `tccutil reset` and are
# left as explicit manual steps in README.md so this script never silently wipes
# permissions you rely on.
#
# Cert-gated cases (C4 persistence, C5, C6, C7, C8) still require the Developer
# ID Team-ID and are NOT run here — they are the binding verdict.
#
# Usage:
#   bash scripts/tcc_spike/run_lifecycle.sh            # full guided run
#   SKIP_BUILD=1 bash scripts/tcc_spike/run_lifecycle.sh   # reuse existing build
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PY="$ROOT/.venv/bin/python"
HARNESS="$ROOT/scripts/tcc_spike/harness.py"
COMPANION="$ROOT/companion/build/Scarecrow Companion.app"
RESULT="${RESULT:-$ROOT/tcc_spike_result.json}"
LA_DIR="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"

# Throwaway LaunchAgents this script may bootstrap; clean them up on any exit.
AGENTS=(
  "dev.zdelta.scarecrow.capture-stub.raw"
  "dev.zdelta.scarecrow.companion.python"
)
cleanup() {
  for label in "${AGENTS[@]}"; do
    launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
    rm -f "$LA_DIR/$label.plist"
  done
}
trap cleanup EXIT

step()  { printf '\n========== %s ==========\n' "$1"; }
pause() { printf '\n>>> %s\n' "$1"; read -r -p "    Press Enter when done… " _ || true; }
harness() { "$PY" "$HARNESS" --output "$RESULT" "$@"; }

step "0. Build + ad-hoc sign"
if [[ "${SKIP_BUILD:-0}" == "1" ]]; then
  echo "SKIP_BUILD=1 — reusing existing $COMPANION"
else
  bash "$ROOT/scripts/tcc_spike/rebuild.sh"
fi
[[ -d "$COMPANION" ]] || { echo "Companion app not found: $COMPANION" >&2; exit 1; }

step "1. Launch the companion"
open "$COMPANION"
pause "Companion window should be open."

step "2. C1 — microphone grant"
pause "Click 'Request Microphone' in the companion, then click Allow."
harness --case C1 --topology T-a --confirm --operator-confirmed

step "3. C2 — system-audio grant"
pause "Click 'Probe System Audio', click Allow, and play some audio so frames are non-silent."
harness --case C2 --topology T-a --confirm --operator-confirmed

step "4. C10 — silent-denial trap (synthetic control)"
harness --case C10 --topology T-a --confirm --operator-confirmed

step "5. C4-attr — F4 attribution probe (T-a: bare Python under launchd)"
harness --render-t-a "$LA_DIR/dev.zdelta.scarecrow.capture-stub.raw.plist"
pause "About to bootstrap a bare-Python LaunchAgent (no responsible app). A hard denial / silence here is the T-a signal — that is EXPECTED and informative."
harness --case C4-attr --topology T-a --confirm --operator-confirmed

step "6. C4-attr — F4 attribution probe (T-b: LaunchAgent associated with the companion)"
harness --render-t-b "$LA_DIR/dev.zdelta.scarecrow.companion.python.plist"
pause "About to bootstrap the AssociatedBundleIdentifiers LaunchAgent (T-b). If its chain forms where T-a's did not, Python-under-launchd stays viable pending the signed run."
harness --case C4-attr --topology T-b --confirm --operator-confirmed

step "7. C11 — ad-hoc rebuild re-prompt control"
pause "In another terminal, run 'bash scripts/tcc_spike/rebuild.sh' TWICE and note whether the companion re-prompts for consent each time (it should)."
harness --case C11 --reprompt-observed 2 --confirm --operator-confirmed

step "Done — cert-free evidence recorded"
echo "Result: $RESULT"
"$PY" - "$RESULT" <<'PYEOF'
import json, sys
r = json.load(open(sys.argv[1]))
print("verdict:", r["verdict"], "  winning_topology:", r["winning_topology"])
print("(verdict stays 'pending' until the cert-gated C4-C8 run — expected)")
for rec in r["records"]:
    obs = rec.get("observed")
    if rec.get("case") == "C4-attr" and isinstance(obs, dict):
        print(f"  attribution[{rec['topology']}]:", obs.get("attribution"))
PYEOF
echo ""
echo "Next: fix the Apple Developer ID enrollment, then run the cert-gated"
echo "cases (C4 persistence, C5-C8, C7) for the binding topology verdict."
