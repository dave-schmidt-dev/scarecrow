#!/usr/bin/env bash
# Identity-safe helpers for installing the Scarecrow Mac application.

SCARECROW_TEMP_FILES=()
SCARECROW_QUARANTINE_SEQUENCE=0

scarecrow_track_temp_file() {
  SCARECROW_TEMP_FILES+=("$1")
}

scarecrow_untrack_temp_file() {
  local path="$1" existing
  local -a remaining=()
  ((${#SCARECROW_TEMP_FILES[@]} > 0)) || return 0
  for existing in "${SCARECROW_TEMP_FILES[@]}"; do
    [[ "$existing" == "$path" ]] || remaining+=("$existing")
  done
  if ((${#remaining[@]} > 0)); then
    SCARECROW_TEMP_FILES=("${remaining[@]}")
  else
    SCARECROW_TEMP_FILES=()
  fi
}

scarecrow_cleanup_temp_files() {
  local path
  ((${#SCARECROW_TEMP_FILES[@]} > 0)) || return 0
  for path in "${SCARECROW_TEMP_FILES[@]}"; do
    [[ -z "$path" ]] || rm -f -- "$path" || printf 'install.warning temp cleanup failed: %s\n' "$path" >&2
  done
  SCARECROW_TEMP_FILES=()
}

scarecrow_bundle_identifier() {
  local app="$1"
  /usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' \
    "$app/Contents/Info.plist" 2>/dev/null || true
}

scarecrow_same_path() {
  local left="$1" right="$2" left_dir right_dir
  [[ "$left" == "$right" ]] && return 0
  [[ -e "$left" && -e "$right" ]] || return 1
  left_dir="$(cd "$(dirname "$left")" 2>/dev/null && pwd -P)/$(basename "$left")" || return 1
  right_dir="$(cd "$(dirname "$right")" 2>/dev/null && pwd -P)/$(basename "$right")" || return 1
  [[ "$left_dir" == "$right_dir" ]]
}

# Print top-level app bundles under a destination that claim identifier, except keep.
scarecrow_conflicting_bundles() {
  local dir="$1" identifier="$2" keep="${3:-}" app
  [[ -d "$dir" ]] || return 0
  while IFS= read -r app; do
    [[ -n "$app" ]] || continue
    if [[ -n "$keep" ]] && scarecrow_same_path "$app" "$keep"; then
      continue
    fi
    if [[ "$(scarecrow_bundle_identifier "$app")" == "$identifier" ]]; then
      printf '%s\n' "$app"
    fi
  done < <(find "$dir" -maxdepth 3 -type d -name '*.app' -prune -print 2>/dev/null | sort)
}

scarecrow_lsregister() {
  if [[ -n "${SCARECROW_LSREGISTER:-}" ]]; then
    printf '%s\n' "$SCARECROW_LSREGISTER"
  else
    printf '%s\n' \
      '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister'
  fi
}

# Print the unique LaunchServices paths registered for identifier.
scarecrow_registered_bundle_paths() {
  local identifier="$1" lsregister
  lsregister="$(scarecrow_lsregister)"
  [[ -x "$lsregister" ]] || return 1
  "$lsregister" -dump 2>/dev/null | awk '
    /^-{20,}$/ { if (id != "" && path != "") print id "\t" path; id=""; path=""; next }
    /^identifier:[[:space:]]+/ { if (id == "") { sub(/^identifier:[[:space:]]+/, ""); id=$0 } next }
    /^path:[[:space:]]+/ {
      if (path == "") { sub(/^path:[[:space:]]+/, ""); sub(/ \(0x[0-9a-fA-F]+\)$/, ""); path=$0 }
      next
    }
    END { if (id != "" && path != "") print id "\t" path }
  ' | awk -F '\t' -v want="$identifier" '$1 == want { print $2 }' | sort -u
}

# Print PIDs whose executable is inside an app bundle with identifier.
scarecrow_running_bundle_pids() {
  local identifier="$1" pid path app
  while read -r pid path; do
    [[ -n "$pid" && "$path" == *.app/Contents/MacOS/* ]] || continue
    app="${path%%.app/Contents/MacOS/*}.app"
    if [[ "$(scarecrow_bundle_identifier "$app")" == "$identifier" ]]; then
      printf '%s\n' "$pid"
    fi
  done < <(ps -axo pid=,comm= 2>/dev/null || true)
}

scarecrow_wait_for_bundle_exit() {
  local identifier="$1" seconds="${2:-5}" polls
  polls=$((seconds * 2))
  ((polls > 0)) || polls=1
  while ((polls > 0)); do
    [[ -n "$(scarecrow_running_bundle_pids "$identifier")" ]] || return 0
    sleep 0.5
    polls=$((polls - 1))
  done
  [[ -z "$(scarecrow_running_bundle_pids "$identifier")" ]]
}

# Hide a quarantined bundle's identity while retaining all of its contents for recovery.
scarecrow_disable_bundle_metadata() {
  local plist="$1/Contents/Info.plist"
  local disabled="$1/Contents/Info.plist.scarecrow-disabled"
  if [[ -f "$plist" ]]; then
    mv "$plist" "$disabled"
  else
    [[ -f "$disabled" ]]
  fi
}

scarecrow_restore_bundle_metadata() {
  local plist="$1/Contents/Info.plist"
  local disabled="$1/Contents/Info.plist.scarecrow-disabled"
  if [[ -f "$disabled" ]]; then
    mv "$disabled" "$plist"
  else
    [[ -f "$plist" ]]
  fi
}

# Move one bundle to the repository-local quarantine without overwriting an
# existing quarantine item. The non-.app name and disabled metadata keep the
# recoverable directory from being launchable or identified by LaunchServices.
scarecrow_move_bundle_to_quarantine() {
  local app="$1" quarantine_dir="$2" destination basename stem suffix=0 timestamp
  SCARECROW_QUARANTINED_PATH=''
  mkdir -p "$quarantine_dir" || return 1
  basename="$(basename "$app")"
  stem="${basename//.app/}"
  timestamp="$(date '+%Y%m%dT%H%M%S')" || return 1
  [[ "$timestamp" =~ ^[0-9]{8}T[0-9]{6}$ ]] || return 1
  SCARECROW_QUARANTINE_SEQUENCE=$((SCARECROW_QUARANTINE_SEQUENCE + 1))
  destination="$quarantine_dir/$timestamp-$$-$SCARECROW_QUARANTINE_SEQUENCE-$stem.scarecrow-bundle"
  while [[ -e "$destination" ]]; do
    suffix=$((suffix + 1))
    destination="$quarantine_dir/$timestamp-$$-$SCARECROW_QUARANTINE_SEQUENCE-$stem.scarecrow-bundle.$suffix"
  done
  touch "$app" || return 1
  mv "$app" "$destination" || return 1
  scarecrow_disable_bundle_metadata "$destination" || return 1
  SCARECROW_QUARANTINED_PATH="$destination"
}

# Keep two recent full app copies for recovery, leaving receipt/evidence files.
scarecrow_prune_quarantine_bundles() {
  local quarantine_dir="$1" maximum="${2:-2}" bundle basename mtime excess
  local -a entries=() ordered=()
  [[ -d "$quarantine_dir" ]] || return 0
  [[ "$maximum" =~ ^[0-9]+$ ]] || return 2

  for bundle in "$quarantine_dir"/*.scarecrow-bundle*; do
    [[ -d "$bundle" && -f "$bundle/Contents/Info.plist.scarecrow-disabled" ]] || continue
    mtime="$(stat -f '%m' "$bundle")" || {
      printf 'install.error quarantine-retention stat-failed=%s\n' "$bundle" >&2
      return 1
    }
    [[ "$mtime" =~ ^[0-9]+$ ]] || return 1
    entries+=("$mtime"$'\t'"$bundle")
  done
  if ((${#entries[@]} > 0)); then
    while IFS=$'\t' read -r mtime bundle; do
      [[ -z "$bundle" ]] || ordered+=("$bundle")
    done < <(printf '%s\n' "${entries[@]}" | LC_ALL=C sort -t $'\t' -k1,1n -k2,2)
  fi

  excess=$((${#ordered[@]} - maximum))
  ((excess > 0)) || return 0
  for bundle in "${ordered[@]:0:excess}"; do
    printf 'install.quarantine-retention remove=%s\n' "$bundle" >&2
    rm -rf -- "$bundle" || {
      printf 'install.error quarantine-retention remove-failed=%s\n' "$bundle" >&2
      return 1
    }
  done
}

# Move exact-identifier bundles under the supplied roots to quarantine, preserving keep.
scarecrow_prune_duplicate_bundles() {
  local identifier="$1" keep="$2" quarantine_dir="$3" root app raw listing failed scan_partial
  shift 3
  for root in "$@"; do
    printf 'install.prune scan=%s\n' "$root" >&2
    [[ -d "$root" ]] || continue
    raw="$(mktemp "${TMPDIR:-/tmp}/scarecrow-app-bundles-raw.XXXXXX")" || {
      printf 'install.error prune scan-failed root=%s reason=temporary-list\n' "$root" >&2
      return 1
    }
    scarecrow_track_temp_file "$raw"
    listing="$(mktemp "${TMPDIR:-/tmp}/scarecrow-app-bundles.XXXXXX")" || {
      rm -f "$raw" || true
      scarecrow_untrack_temp_file "$raw"
      printf 'install.error prune scan-failed root=%s reason=temporary-list\n' "$root" >&2
      return 1
    }
    scarecrow_track_temp_file "$listing"
    scan_partial=0
    if ! find "$root" -type d -name '*.app' -prune -print >"$raw" 2>/dev/null; then
      scan_partial=1
    fi
    if ! sort "$raw" >"$listing"; then
      rm -f "$raw" "$listing" || true
      scarecrow_untrack_temp_file "$raw"
      scarecrow_untrack_temp_file "$listing"
      printf 'install.error prune scan-failed root=%s reason=list-storage\n' "$root" >&2
      return 1
    fi
    rm -f "$raw"
    scarecrow_untrack_temp_file "$raw"
    failed=0
    while IFS= read -r app; do
      [[ -n "$app" && -d "$app" ]] || continue
      if scarecrow_same_path "$app" "$keep"; then
        continue
      fi
      if [[ "$(scarecrow_bundle_identifier "$app")" != "$identifier" ]]; then
        continue
      fi
      if ! scarecrow_move_bundle_to_quarantine "$app" "$quarantine_dir"; then
        printf 'install.error prune move-failed root=%s bundle=%s quarantine=%s\n' \
          "$root" "$app" "$quarantine_dir" >&2
        failed=1
        break
      fi
      printf 'install.prune moved=%s quarantine=%s\n' \
        "$app" "$SCARECROW_QUARANTINED_PATH" >&2
    done <"$listing"
    rm -f "$listing"
    scarecrow_untrack_temp_file "$listing"
    ((failed == 0)) || return 1
    if ((scan_partial == 1)); then
      printf 'install.warning prune scan-partial root=%s\n' "$root" >&2
    fi
  done
}

# Unregister every other record, then force-register keep.
scarecrow_sweep_registrations() {
  local identifier="$1" keep="$2" lsregister path
  lsregister="$(scarecrow_lsregister)"
  [[ -x "$lsregister" ]] || return 1
  while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    if scarecrow_same_path "$path" "$keep"; then
      continue
    fi
    "$lsregister" -u "$path" >/dev/null 2>&1 || true
  done < <(scarecrow_registered_bundle_paths "$identifier")
  "$lsregister" -gc >/dev/null 2>&1 || true
  "$lsregister" -f "$keep" >/dev/null 2>&1
}

# The app's Info.plist names this per-user launcher rather than a checkout
# path, so the signed app survives the checkout moving: the installer rewrites
# the shim to point at the checkout it runs from, without a rebuild.
scarecrow_bridge_shim_path() {
  printf '%s\n' "${SCARECROW_BRIDGE_SHIM_PATH:-${HOME:?HOME is required}/Library/Application Support/Scarecrow/Launcher/native-bridge-launch}"
}

# Atomically write an owner-only shim that execs launcher. A wrapper, not a
# symlink: native_bridge_launch.sh derives its checkout from BASH_SOURCE, and
# exec keeps the pid and stdin the app's owner-token handshake relies on.
scarecrow_write_bridge_shim() {
  local shim="$1" launcher="$2" directory temporary
  [[ -x "$launcher" ]] || return 1
  directory="$(dirname "$shim")"
  mkdir -p "$directory" || return 1
  chmod 700 "$directory" || return 1
  temporary="$(mktemp "$directory/.native-bridge-launch.XXXXXX")" || return 1
  if ! {
    printf '#!/bin/bash\n'
    printf '# Written by scripts/install_mac_app.sh; rerun it after moving the checkout.\n'
    printf 'exec %q "$@"\n' "$launcher"
  } >"$temporary" || ! chmod 700 "$temporary" || ! mv -f "$temporary" "$shim"; then
    rm -f -- "$temporary"
    return 1
  fi
}
