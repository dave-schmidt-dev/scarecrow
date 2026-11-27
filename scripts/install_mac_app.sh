#!/usr/bin/env bash
set -Eeuo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib/app_identity.sh
source "$repo_root/scripts/lib/app_identity.sh"

bundle_id='com.zerodelta.scarecrow.mac'
applications_dir="${SCARECROW_APPLICATIONS_DIR:-/Applications}"
repository_root="${SCARECROW_REPOSITORY_ROOT:-$repo_root}"
target="$applications_dir/ScarecrowMac.app"
quarantine_dir="${SCARECROW_MAC_APP_QUARANTINE_DIR:-$repository_root/.logs/mac-app-quarantine}"
derived_data_root="${SCARECROW_DERIVED_DATA_ROOT:-$HOME/Library/Developer/Xcode/DerivedData}"
private_tmp_root="${SCARECROW_PRIVATE_TMP_ROOT:-/private/tmp}"
user_tmp_root="${SCARECROW_USER_TEMP_ROOT:-$(getconf DARWIN_USER_TEMP_DIR 2>/dev/null || true)}"
kill_command="${SCARECROW_KILL_COMMAND:-/bin/kill}"
install_python="${SCARECROW_INSTALL_PYTHON:-$repo_root/.venv/bin/python}"
candidate=''
replace=0
force_stop=0

status() { printf '%s\n' "$*" >&2; }
plist_value() {
  /usr/libexec/PlistBuddy -c "Print :$2" "$1/Contents/Info.plist" 2>/dev/null || true
}
# Never stop a recording: refuse unless every recordings root is provably idle.
# scripts/active_recordings.py exits 0 idle, 3 active, anything else unknown.
recording_guard() {
  local stage="$1" output rc=0 session state
  status "install.guard recordings stage=$stage"
  output="$("$install_python" "$repo_root/scripts/active_recordings.py")" || rc=$?
  case "$rc" in
    0) return 0 ;;
    3)
      status 'install.error a recording is active; stop it in Scarecrow, then rerun the install'
      while IFS=$'\t' read -r session state; do
        if [[ -n "$session" ]]; then
          printf 'install.error active=%s state=%s\n' "$session" "$state" >&2
        fi
      done <<<"$output"
      ;;
    *) status "install.error cannot confirm that no recording is active (status $rc)" ;;
  esac
  status 'install.error nothing was stopped or replaced'
  return 1
}
usage() {
  status 'usage: scripts/install_mac_app.sh --candidate /path/to/ScarecrowMac.app [--replace] [--force-stop]'
}

while (($# > 0)); do
  case "$1" in
    --candidate)
      (($# >= 2)) || { usage; exit 2; }
      candidate="$2"
      shift 2
      ;;
    --replace)
      replace=1
      shift
      ;;
    --force-stop)
      force_stop=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      status "install.error unknown argument: $1"
      usage
      exit 2
      ;;
  esac
done

[[ -n "$candidate" && -d "$candidate" ]] || {
  status 'install.error --candidate must name an existing app bundle'
  exit 1
}
[[ -d "$applications_dir" && -w "$applications_dir" ]] || {
  status "install.error destination is not writable: $applications_dir"
  exit 1
}

status "install.verify candidate=$candidate"
candidate_id="$(scarecrow_bundle_identifier "$candidate")"
[[ "$candidate_id" == "$bundle_id" ]] || {
  status "install.error candidate identifier is '${candidate_id:-missing}', expected '$bundle_id'"
  exit 1
}
codesign --verify --deep --strict "$candidate" >/dev/null 2>&1 || {
  status 'install.error candidate failed strict signature verification'
  exit 1
}
# Privacy grants (Documents, microphone) are stored against the designated
# requirement. An ad-hoc build's requirement is its own cdhash, so every
# rebuild would lose them; only an identity-signed candidate keeps them.
requirement="$(codesign --display --requirements - "$candidate" 2>/dev/null || true)"
if [[ "$requirement" != *'designated => '*'anchor apple'* || "$requirement" == *cdhash* ]]; then
  status 'install.error candidate is not identity-signed; its privacy grants would not survive a rebuild'
  exit 1
fi

# Tie the app to the runtime it will launch: the candidate records the package
# version it was built against, and it must match this checkout's.
status 'install.verify versions'
versions="$("$install_python" "$repo_root/scripts/check_versions.py" --repo-root "$repo_root")" || {
  status 'install.error version metadata disagrees (see versions.error above)'
  exit 1
}
package_version="${versions#package=}"
package_version="${package_version%% *}"
candidate_runtime="$(plist_value "$candidate" ScarecrowRuntimeVersion)"
[[ "$candidate_runtime" == "$package_version" ]] || {
  status "install.error candidate was built for runtime '${candidate_runtime:-missing}', this checkout is $package_version"
  exit 1
}

# The candidate names the per-user shim (written below) or, for an Xcode build,
# a checkout launcher that must exist.
bridge_shim="$(scarecrow_bridge_shim_path)"
bridge_launcher="$repo_root/scripts/native_bridge_launch.sh"
candidate_launcher="$(plist_value "$candidate" ScarecrowBridgeLauncher)"
if [[ "$candidate_launcher" != "$bridge_shim" ]]; then
  [[ -n "$candidate_launcher" && -x "$candidate_launcher" ]] || {
    status "install.error candidate bridge launcher is not executable: ${candidate_launcher:-missing}"
    exit 1
  }
  status "install.warning candidate launcher is bound to a checkout path: $candidate_launcher"
fi

status "install.guard target=$target"
if [[ -e "$target" ]]; then
  target_id="$(scarecrow_bundle_identifier "$target")"
  [[ "$target_id" == "$bundle_id" ]] || {
    status "install.error $target is foreign (${target_id:-missing}); refusing to replace it"
    exit 1
  }
  ((replace == 1)) || {
    status 'install.error target already exists; pass --replace to authorize replacement'
    exit 1
  }
fi

destination_conflicts=()
while IFS= read -r conflict; do
  if [[ -n "$conflict" ]]; then
    destination_conflicts+=("$conflict")
  fi
done < <(scarecrow_conflicting_bundles "$applications_dir" "$bundle_id" "$target")
if ((${#destination_conflicts[@]} > 0)); then
  status "install.error another bundle in $applications_dir claims $bundle_id"
  printf 'install.error duplicate=%s\n' "${destination_conflicts[@]}" >&2
  exit 1
fi

recording_guard before-stop || exit 1

status 'install.stop scan-running-copies'
running=()
while IFS= read -r pid; do
  if [[ -n "$pid" ]]; then
    running+=("$pid")
  fi
done < <(scarecrow_running_bundle_pids "$bundle_id")
if ((${#running[@]} > 0)); then
  status "install.stop request-quit count=${#running[@]}"
  # Bounded: a quit confirmation sheet would otherwise hold the AppleEvent open.
  osascript -e 'with timeout of 5 seconds' \
    -e "tell application id \"$bundle_id\" to quit" -e 'end timeout' >/dev/null 2>&1 || true
  status 'install.stop wait-for-exit seconds=5'
  if ! scarecrow_wait_for_bundle_exit "$bundle_id" 5; then
    # An app that declines to quit is usually asking to confirm (recording,
    # paused or processing, possibly before its marker exists). Signal it only
    # when the owner says it is hung, and never while a recording is live.
    ((force_stop == 1)) || {
      status 'install.error the app did not quit (it may be asking to confirm); quit it and rerun, or pass --force-stop for a hung app'
      status 'install.error nothing was stopped or replaced'
      exit 1
    }
    recording_guard before-term || exit 1
    status 'install.stop request-term'
    while IFS= read -r pid; do
      if [[ -n "$pid" ]]; then "$kill_command" -TERM "$pid" 2>/dev/null || true; fi
    done \
      < <(scarecrow_running_bundle_pids "$bundle_id")
  fi
  if ! scarecrow_wait_for_bundle_exit "$bundle_id" 5; then
    recording_guard before-kill || exit 1
    status 'install.stop request-kill'
    while IFS= read -r pid; do
      if [[ -n "$pid" ]]; then "$kill_command" -KILL "$pid" 2>/dev/null || true; fi
    done \
      < <(scarecrow_running_bundle_pids "$bundle_id")
  fi
  scarecrow_wait_for_bundle_exit "$bundle_id" 3 || {
    status 'install.error a running copy would not exit'
    exit 1
  }
fi

if [[ "$candidate_launcher" == "$bridge_shim" ]]; then
  status "install.launcher shim=$bridge_shim checkout=$repo_root"
  scarecrow_write_bridge_shim "$bridge_shim" "$bridge_launcher" || {
    status "install.error could not write the bridge launcher shim: $bridge_shim"
    exit 1
  }
fi

staging="$applications_dir/.ScarecrowMac.app.install.$$"
backup="$applications_dir/.ScarecrowMac.app.backup.$$"
install_complete=0
target_installed=0
backup_metadata_disabled=0
cleanup() {
  scarecrow_cleanup_temp_files
  [[ ! -e "$staging" ]] || scarecrow_move_bundle_to_quarantine "$staging" "$quarantine_dir" >/dev/null 2>&1 || true
  if [[ -e "$backup" && "$install_complete" -eq 0 ]]; then
    if [[ "$backup_metadata_disabled" -eq 1 ]]; then
      scarecrow_restore_bundle_metadata "$backup" >/dev/null 2>&1 || true
    fi
    [[ ! -e "$target" ]] || scarecrow_move_bundle_to_quarantine "$target" "$quarantine_dir" >/dev/null 2>&1 || true
    if mv "$backup" "$target"; then
      "$(scarecrow_lsregister)" -f "$target" >/dev/null 2>&1 ||
        status 'install.warning could not re-register restored app'
    fi
  elif [[ "$target_installed" -eq 1 && "$install_complete" -eq 0 && -e "$target" ]]; then
    scarecrow_move_bundle_to_quarantine "$target" "$quarantine_dir" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

status 'install.copy stage-candidate'
ditto "$candidate" "$staging"
[[ "$(scarecrow_bundle_identifier "$staging")" == "$bundle_id" ]] || {
  status 'install.error staged bundle identity changed'
  exit 1
}
codesign --verify --deep --strict "$staging" >/dev/null 2>&1 || {
  status 'install.error staged app failed strict signature verification'
  exit 1
}

if [[ -e "$target" ]]; then
  # LaunchServices tracks a moved bundle. Unregister while its original
  # path and signed metadata still identify it, before creating the backup.
  "$(scarecrow_lsregister)" -u "$target" >/dev/null 2>&1 || true
  mv "$target" "$backup"
fi
mv "$staging" "$target"
target_installed=1
codesign --verify --deep --strict "$target" >/dev/null 2>&1 || {
  status 'install.error installed app failed strict signature verification'
  exit 1
}
prune_roots=(
  "$repository_root/build"
  "$repository_root/.build"
  "$repository_root/native/build"
  "$repository_root/native/native/build"
  "$derived_data_root"
  "$private_tmp_root"
)
[[ -z "$user_tmp_root" ]] || prune_roots+=("$user_tmp_root")
if ! scarecrow_prune_duplicate_bundles \
  "$bundle_id" "$target" "$quarantine_dir" "${prune_roots[@]}"; then
  status 'install.error could not quarantine every duplicate bundle'
  exit 1
fi

if [[ -e "$backup" ]]; then
  status 'install.neutralize previous-target'
  scarecrow_disable_bundle_metadata "$backup" || {
    status 'install.error could not neutralize previous target metadata'
    exit 1
  }
  backup_metadata_disabled=1
fi

status 'install.register sweep'
scarecrow_sweep_registrations "$bundle_id" "$target" || {
  status 'install.error LaunchServices registration sweep failed'
  exit 1
}
status 'install.register verify-exactly-one'
registered=()
while IFS= read -r path; do
  if [[ -n "$path" ]]; then
    registered+=("$path")
  fi
done < <(scarecrow_registered_bundle_paths "$bundle_id")
if ((${#registered[@]} != 1)) || ! scarecrow_same_path "${registered[0]:-}" "$target"; then
  status "install.error expected exactly one registration at $target; count=${#registered[@]}"
  if ((${#registered[@]} == 0)); then
    status 'install.error registered=(none)'
  else
    printf 'install.error registered=%s\n' "${registered[@]}" >&2
  fi
  exit 1
fi

if [[ -e "$backup" ]]; then
  status 'install.quarantine previous-target'
  scarecrow_move_bundle_to_quarantine "$backup" "$quarantine_dir" >/dev/null
fi
install_complete=1
if ! scarecrow_prune_quarantine_bundles "$quarantine_dir" 2; then
  status 'install.warning quarantine retention could not enforce the two-bundle limit'
fi
trap - EXIT
version="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$target/Contents/Info.plist" 2>/dev/null || printf unknown)"
# Read only. The plist is sealed by the code signature, so writing the stamp
# here would break it; the build passes SCARECROW_BUILD_STAMP to xcodebuild.
build_stamp="$(/usr/libexec/PlistBuddy -c 'Print :ScarecrowBuildStamp' "$target/Contents/Info.plist" 2>/dev/null || printf unknown)"
status "install.complete path=$target version=$version runtime=$package_version build_stamp=$build_stamp"
