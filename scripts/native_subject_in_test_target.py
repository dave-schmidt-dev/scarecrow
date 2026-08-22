#!/usr/bin/env python3
"""Every source is compiled into the target its tests can see, or is listed here.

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

Which target that is depends on how the test bundle is built, and the two in
this project are built differently.  `ScarecrowiOSTests` sets no `TEST_HOST`,
so it is a standalone bundle that has to compile each subject *into itself* --
23 sources are in both the app and the test target.  `ScarecrowMacTests` sets
`BUNDLE_LOADER`/`TEST_HOST` and reaches its subjects through
`@testable import ScarecrowMac`, so its Sources phase correctly holds test
files only.

The two checks therefore ask different questions, and the phase id each is
pointed at is not interchangeable:

* iOS  -- is the subject in the **test bundle**?
* Mac  -- is the subject in the **host app the tests link against**?

Pointing the iOS question at the Mac test target reports all three Mac subjects
as missing while they are correctly configured, and "fixing" that would compile
them into the app and the test bundle both, giving two copies of every static.
The hazard being caught is the same one either way -- a subject no test can
name produces no tests that name it, and every count in the gate still agrees.

    native_subject_in_test_target.py <sources-dir> <pbxproj> <sources-phase-id>

Exits non-zero and names the files on failure.
"""

import pathlib
import re
import sys

# One profile per checked directory, keyed by the directory's own name.
#
# `allowed_out` is keyed by file name and valued by the reason that file cannot
# be in the target.  A reason of the form "not yet" is a debt, not an exemption
# -- it belongs in TASKS.md as well as here.  The allowlist is the point of this
# script as much as the check is: a line someone can disagree with in review,
# where the alternative is not a shorter list but no list.
#
# The floors are floors, not exact counts.  Every failure mode of this script --
# a renamed phase id, a glob that matches nothing, a regex that stopped matching
# after a project-format change -- produces an empty set, and an empty set
# satisfies "every source is in the target" perfectly.  A checker whose broken
# state is indistinguishable from a clean tree is the defect it exists to catch.
# They are per-profile because iOS floors applied to the three-file Mac
# directory would fail as "checker broken", which would be the right answer for
# the wrong reason.
PROFILES = {
    "ScarecrowiOS": {
        "target": "iOS test target",
        "allowed_out": {
            "ScarecrowiOSApp.swift": (
                "declares @main; a second entry point in the test bundle does not link."
            ),
            "CaptureViews.swift": (
                "not yet, and not for the reason this entry used to give. It "
                "stores an @ObservedObject CaptureViewModel, so it cannot "
                "compile into a bundle that omits that type: this entry is "
                "downstream of CaptureViewModel's and clears when that one "
                "does. The old reason -- that SwiftUI view bodies need the M8 "
                "UI test target before compiling them in proves anything -- is "
                "disproved by BacklogViews.swift, which is equally a view and "
                "is in the target. A reason that is not the operative one is "
                "worse than none: it is the line review is supposed to be able "
                "to disagree with, and it would keep this file out for a "
                "milestone after its actual blocker had gone."
            ),
            "CaptureViewModel.swift": (
                "not yet: constructs AVAudioCaptureEngine and "
                "CaptureSessionController concretely, so nothing can be driven "
                "without a device until they are injected."
            ),
        },
        "min_sources": 15,
        "min_in_phase": 20,
    },
    "ScarecrowCore": {
        # Pointed at ScarecrowMac.app, not ScarecrowMacTests -- see the module
        # docstring.  Nothing is exempt here and nothing should be: the host app
        # is what ships, so a Mac source outside it is not an untested subject,
        # it is a file that is not in the product at all.  `ScarecrowMacApp.swift`
        # declares @main and belongs in the app target for that reason, which is
        # why the iOS allowlist's @main entry has no counterpart here.
        "target": "Mac host app (ScarecrowMac.app)",
        "allowed_out": {},
        # Slacker than the iOS floors on purpose, and not by oversight.  A
        # floor set at the directory's actual size swallows the verdict it
        # exists to protect: with three sources, `min_in_phase: 3` turned a
        # genuinely missing subject into "read 3 sources and 2 compiled files,
        # so this is the checker failing", which is the one answer that stops
        # anyone looking at the target.  Verified by removing ScarecrowViews
        # from a copy of the pbxproj.  The floor's job is to catch a parse that
        # returned nothing, so it belongs well below any legitimate count, and
        # a three-file directory leaves very little room beneath itself.
        "min_sources": 2,
        "min_in_phase": 1,
    },
}


def main() -> int:
    sources_dir, pbxproj_path, phase_id = sys.argv[1:4]

    # No fallback profile. A misconfigured checker that quietly adopts another
    # directory's floors and exemptions looks exactly like a working one, which
    # is this script's own doctrine applied one level up.
    key = pathlib.Path(sources_dir).name
    profile = PROFILES.get(key)
    if profile is None:
        print(
            f"native_subject_in_test_target: no profile for {key!r}.\n"
            f"  Known: {', '.join(sorted(PROFILES))}.\n"
            "  Add one with its own floors and allowlist rather than letting\n"
            "  this directory borrow another's.",
            file=sys.stderr,
        )
        return 2
    allowed_out = profile["allowed_out"]

    project = pathlib.Path(pbxproj_path).read_text()
    phase = re.search(
        re.escape(phase_id)
        # Whitespace-tolerant on purpose: Xcode rewrites this file in an
        # expanded form (newline after every "{") when it edits the project,
        # e.g. when a capability is added. A pattern that assumed the compact
        # one-line form matched nothing after such a rewrite, and this checker
        # reports "cannot see the target" -- which reads as a missing source
        # file rather than as a reformat.
        + r"\s*/\* Sources \*/\s*=\s*\{\s*isa = PBXSourcesBuildPhase;\s*"
        + r"buildActionMask = \d+;\s*files = \(([^)]*)\);",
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
            r"([A-F0-9]{24})\s*/\* (\S+\.swift) in Sources \*/"
            r"\s*=\s*\{\s*isa = PBXBuildFile",
            project,
        )
    )
    in_target = {names[i] for i in build_ids if i in names}
    on_disk = {p.name for p in pathlib.Path(sources_dir).glob("*.swift")}

    if (
        len(on_disk) < profile["min_sources"]
        or len(in_target) < profile["min_in_phase"]
    ):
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
    stale = sorted(name for name in allowed_out if name not in on_disk)
    if stale:
        print(
            "native_subject_in_test_target: allowlisted but not on disk: "
            f"{', '.join(stale)}.\n"
            "  Remove the entry; an exemption outliving its file is one the next\n"
            "  file with that name gets for free.",
            file=sys.stderr,
        )
        return 1

    missing = sorted(on_disk - in_target - set(allowed_out))
    if missing:
        print(
            f"native_subject_in_test_target: not compiled into the "
            f"{profile['target']}:\n"
            + "".join(f"    {m}\n" for m in missing)
            + "  No test can name these types, so no test declares a case about\n"
            "  them, so every count in this gate agrees. Add them to the Sources\n"
            f"  phase, or to PROFILES[{key!r}]['allowed_out'] with a reason.",
            file=sys.stderr,
        )
        return 1

    print(
        f"  subjects in the {profile['target']}: "
        f"{len(on_disk) - len(allowed_out)} of {len(on_disk)} "
        f"({len(allowed_out)} allowlisted out)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
