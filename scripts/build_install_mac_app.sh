#!/usr/bin/env bash
set -Eeuo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib/app_identity.sh
source "$repo_root/scripts/lib/app_identity.sh"
xcodebuild_command="${SCARECROW_XCODEBUILD:-xcodebuild}"
installer="${SCARECROW_MAC_INSTALLER:-$repo_root/scripts/install_mac_app.sh}"
open_command="${SCARECROW_OPEN:-open}"
python_command="${SCARECROW_PYTHON:-python3}"
runtime_python="${SCARECROW_INSTALL_PYTHON:-$repo_root/.venv/bin/python}"
temp_parent="${SCARECROW_MAC_TEMP_PARENT:-${TMPDIR:-/tmp}}"
temp_parent="${temp_parent%/}"

status() { printf 'mac-deploy.%s\n' "$*" >&2; }

if (($# > 0)); then
  status 'error this command takes no arguments'
  exit 2
fi

for dependency in "$xcodebuild_command" "$installer" "$open_command" "$python_command" "$runtime_python"; do
  if [[ "$dependency" == */* ]]; then
    [[ -x "$dependency" ]] || {
      status "error dependency is not executable: $dependency"
      exit 1
    }
  else
    command -v "$dependency" >/dev/null 2>&1 || {
      status "error dependency is unavailable: $dependency"
      exit 1
    }
  fi
done

[[ -d "$temp_parent" && -w "$temp_parent" ]] || {
  status "error temporary parent is unavailable: $temp_parent"
  exit 1
}

# Fail before a multi-minute build rather than at install time. The installer
# repeats both checks, because it can also run on its own.
versions="$("$python_command" "$repo_root/scripts/check_versions.py" --repo-root "$repo_root")" || {
  status 'error version metadata disagrees (see versions.error above)'
  exit 1
}
package_version="${versions#package=}"
package_version="${package_version%% *}"
status "versions $versions"
active_rc=0
active="$("$runtime_python" "$repo_root/scripts/active_recordings.py")" || active_rc=$?
if ((active_rc != 0)); then
  if ((active_rc == 3)); then
    status 'error a recording is active; stop it in Scarecrow, then rerun'
    while IFS=$'\t' read -r session state; do
      [[ -z "$session" ]] || printf 'mac-deploy.error active=%s state=%s\n' "$session" "$state" >&2
    done <<<"$active"
  else
    status "error cannot confirm that no recording is active (status $active_rc)"
  fi
  exit 1
fi
# The app names a per-user shim, not this checkout, so moving the checkout
# needs only a reinstall (which rewrites the shim), not a rebuild.
bridge_shim="$(scarecrow_bridge_shim_path)"
status "bridge launcher=$bridge_shim"

candidate_root=''
cleanup() {
  case "$candidate_root" in
    "$temp_parent"/scarecrow-mac-install.*)
      rm -rf -- "$candidate_root" || status "warning candidate cleanup failed: $candidate_root"
      ;;
  esac
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
candidate_root="$(mktemp -d "$temp_parent/scarecrow-mac-install.XXXXXX")"

candidate="$candidate_root/ScarecrowMac.app"
# The stamp is sealed by the signature because Xcode substitutes it into
# Info.plist before signing. Writing it afterwards would invalidate the
# signature, and this app's microphone grant is keyed to that signature.
build_stamp="$(git -C "$repo_root" describe --always --long --dirty 2>/dev/null || printf unknown)"
# --long so an exact tag still carries its commit: a bare "v1.1" cannot answer
# "which commit is installed" if that tag is ever moved.
#
# --dirty only considers tracked files, but ScarecrowMac and ScarecrowShared are
# PBXFileSystemSynchronizedRootGroups: a new untracked .swift under either is
# compiled into the app while git still calls the tree clean. Say so in the
# stamp rather than shipping a provenance claim that is quietly false.
if [[ "$build_stamp" != unknown ]] &&
   [[ -n "$(git -C "$repo_root" ls-files --others --exclude-standard \
            -- native/ScarecrowMac native/ScarecrowShared)" ]]; then
  build_stamp="$build_stamp+untracked"
fi
status "build stamp=$build_stamp"
build_number_script="$repo_root/scripts/mac_build_number.py"
build_number="$("$python_command" "$build_number_script" --repo-root "$repo_root")"
[[ "$build_number" =~ ^[1-9][0-9]*$ ]] || {
  status "error invalid reserved build number"
  exit 1
}
status "build number=$build_number"
status 'build start'
# Reuse the existing worktree build cache; only the signed candidate is temporary.
# CONFIGURATION_BUILD_DIR places it at the path consumed by the installer.
"$xcodebuild_command" build -quiet \
  -project "$repo_root/native/ScarecrowMVP.xcodeproj" \
  -scheme ScarecrowMac \
  -configuration Debug \
  -derivedDataPath "$repo_root/.build/native-ui-derived-data" \
  "CONFIGURATION_BUILD_DIR=$candidate_root" \
  "SCARECROW_BUILD_STAMP=$build_stamp" \
  "SCARECROW_BRIDGE_LAUNCHER=$bridge_shim" \
  "SCARECROW_RUNTIME_VERSION=$package_version" \
  "CURRENT_PROJECT_VERSION=$build_number"
[[ -d "$candidate" ]] || {
  status 'error build completed without ScarecrowMac.app'
  exit 1
}
status 'build complete'

status 'install start'
SCARECROW_DERIVED_DATA_ROOT="$candidate_root/.skip-derived-data" \
SCARECROW_PRIVATE_TMP_ROOT="$candidate_root/.skip-private-tmp" \
SCARECROW_USER_TEMP_ROOT="$candidate_root/.skip-user-temp" \
  "$installer" --candidate "$candidate" --replace
status 'install complete'

status 'launch canonical'
# A GUI launch has no command line of its own, so the environment variable is
# the only way to ask the bridge for debug logging. Forward it when set rather
# than making an attended --debug session launch the binary by path, which
# would prove nothing about what a Dock click resolves to.
if [[ -n "${SCARECROW_DEBUG:-}" ]]; then
  status 'launch debug'
  "$open_command" -b com.zerodelta.scarecrow.mac --env "SCARECROW_DEBUG=$SCARECROW_DEBUG"
else
  "$open_command" -b com.zerodelta.scarecrow.mac
fi
status 'complete'
