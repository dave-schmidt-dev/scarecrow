#!/usr/bin/env python3
"""Every iOS source is compiled into the iOS test target, or is listed here.

The gate already refuses a *test* file that is on disk but absent from a
target's Compile Sources phase: the declared count outruns the ran count and
`native_declared_vs_ran.py` names the class.  Both of those instruments count
tests, so neither can see the other half of the same mistake -- a **subject**
absent from the test target.  Nothing declares fewer cases, nothing runs fewer
cases, and the totals agree, because a type no test file can name produces no
test files that name it.  "Not compiled in" and "nobody has written tests yet"
are spelled the same, and the second reading is the comfortable one.

That is how `AVAudioCaptureEngine.swift` and `CaptureViewModel.swift` sat
outside `ScarecrowiOSTests` indefinitely.  The engine's own class comment
explained the silence -- "the only part of the iOS client that a simulator
cannot honestly exercise" -- which read as a design decision and was in fact a
build-configuration fact wearing one.  A comment that accounts for an absence is
the last thing that will make anyone check whether the absence is what they
think it is, so the check has to be mechanical.

The allowlist is the point of this script as much as the check is.  A file that
genuinely cannot be compiled into a test bundle goes in it *with a reason*, and
that is a line someone can disagree with in review.  The alternative it replaces
is not a shorter list, it is no list.

    native_subject_in_test_target.py <sources-dir> <pbxproj> <sources-phase-id>

Exits non-zero and names the files on failure.
"""

import pathlib
import re
import sys

# Keyed by file name, valued by the reason it cannot be in the test bundle.
# A reason of the form "not yet" is a debt, not an exemption -- it belongs in
# TASKS.md as well as here.
ALLOWED_OUT = {
    "ScarecrowiOSApp.swift": (
        "declares @main; a second entry point in the test bundle does not link."
    ),
    "CaptureViews.swift": (
        "not yet: SwiftUI view bodies, which need a UI test target (M8) before "
        "compiling them in would prove anything."
    ),
    "CaptureViewModel.swift": (
        "not yet: constructs AVAudioCaptureEngine and CaptureSessionController "
        "concretely, so nothing can be driven without a device until they are "
        "injected."
    ),
}

# Floors, not exact counts.  Every failure mode of this script -- a renamed
# phase id, a glob that matches nothing, a regex that stopped matching after a
# project-format change -- produces an empty set, and an empty set satisfies
# "every source is in the target" perfectly.  A checker whose broken state is
# indistinguishable from a clean tree is the defect it exists to catch.
MIN_SOURCES = 15
MIN_IN_PHASE = 20


def main() -> int:
    sources_dir, pbxproj_path, phase_id = sys.argv[1:4]

    project = pathlib.Path(pbxproj_path).read_text()
    phase = re.search(
        re.escape(phase_id)
        + r" /\* Sources \*/ = \{isa = PBXSourcesBuildPhase; "
        + r"buildActionMask = \d+; files = \(([^)]*)\);",
        project,
    )
    if not phase:
        print(
            f"native_subject_in_test_target: no Sources phase {phase_id} in "
            f"{pbxproj_path}.\n"
            "  The checker cannot see the target, which is not the same as the\n"
            "  target being complete.",
            file=sys.stderr,
        )
        return 2

    build_ids = set(re.findall(r"[A-F0-9]{24}", phase.group(1)))
    names = dict(
        re.findall(
            r"([A-F0-9]{24}) /\* (\S+\.swift) in Sources \*/ = \{isa = PBXBuildFile",
            project,
        )
    )
    in_target = {names[i] for i in build_ids if i in names}
    on_disk = {p.name for p in pathlib.Path(sources_dir).glob("*.swift")}

    if len(on_disk) < MIN_SOURCES or len(in_target) < MIN_IN_PHASE:
        print(
            f"native_subject_in_test_target: read {len(on_disk)} sources and "
            f"{len(in_target)} compiled files;\n"
            "  below the floor, so this is the checker failing rather than a\n"
            "  verdict about the target.",
            file=sys.stderr,
        )
        return 2

    # A stale entry is not harmless: it is a standing exemption for a file that
    # no longer exists, and the next file to take that name inherits it.
    stale = sorted(name for name in ALLOWED_OUT if name not in on_disk)
    if stale:
        print(
            "native_subject_in_test_target: allowlisted but not on disk: "
            f"{', '.join(stale)}.\n"
            "  Remove the entry; an exemption outliving its file is one the next\n"
            "  file with that name gets for free.",
            file=sys.stderr,
        )
        return 1

    missing = sorted(on_disk - in_target - set(ALLOWED_OUT))
    if missing:
        print(
            "native_subject_in_test_target: not compiled into the test target:\n"
            + "".join(f"    {m}\n" for m in missing)
            + "  No test can name these types, so no test declares a case about\n"
            "  them, so every count in this gate agrees. Add them to the Sources\n"
            "  phase, or add them to ALLOWED_OUT in this script with a reason.",
            file=sys.stderr,
        )
        return 1

    print(
        f"  subjects in the iOS test target: {len(on_disk) - len(ALLOWED_OUT)} "
        f"of {len(on_disk)} ({len(ALLOWED_OUT)} allowlisted out)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
