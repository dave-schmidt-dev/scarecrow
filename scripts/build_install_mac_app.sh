#!/usr/bin/env bash
set -Eeuo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
xcodebuild_command="${SCARECROW_XCODEBUILD:-xcodebuild}"
installer="${SCARECROW_MAC_INSTALLER:-$repo_root/scripts/install_mac_app.sh}"
open_command="${SCARECROW_OPEN:-open}"
temp_parent="${SCARECROW_MAC_TEMP_PARENT:-/private/tmp}"

status() { printf 'mac-deploy.%s\n' "$*" >&2; }

if (($# > 0)); then
  status 'error this command takes no arguments'
  exit 2
fi

for dependency in "$xcodebuild_command" "$installer" "$open_command"; do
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

candidate_root="$(mktemp -d "$temp_parent/scarecrow-mac-install.XXXXXX")"
cleanup() {
  case "$candidate_root" in
    "$temp_parent"/scarecrow-mac-install.*)
      rm -rf -- "$candidate_root"
      ;;
  esac
}
trap cleanup EXIT INT TERM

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
status 'build start'
# OBJROOT, SYMROOT and SHARED_PRECOMPS_DIR keep the build directories inside the
# candidate root, which the EXIT trap removes.  Left at their defaults they land
# under the shared ~/Library/Developer/Xcode/DerivedData, which xcodebuild keys
# on the project's absolute path -- so every copy of this tree a harness ever
# builds from leaves a permanent ~130 MB entry naming a directory that no longer
# exists.  Redirected, a copied tree leaves a 24 KB log stub instead.
#
# -derivedDataPath would say the same thing in one flag, but xcodebuild rejects
# it unless -scheme, -testProductsPath or -xctestrun is also given, and this is
# a -target build: there is no ScarecrowMac scheme, only test schemes.  The gate
# uses the flag because it does pass -scheme.
"$xcodebuild_command" build -quiet \
  -project "$repo_root/native/ScarecrowMVP.xcodeproj" \
  -target ScarecrowMac \
  -configuration Debug \
  "OBJROOT=$candidate_root/BuildRoot/Intermediates" \
  "SYMROOT=$candidate_root/BuildRoot/Products" \
  "SHARED_PRECOMPS_DIR=$candidate_root/BuildRoot/PrecompiledHeaders" \
  "CONFIGURATION_BUILD_DIR=$candidate_root" \
  "SCARECROW_BUILD_STAMP=$build_stamp"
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
