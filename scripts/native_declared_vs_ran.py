#!/usr/bin/env python3
"""Declared vs ran for an XCTest target, compared on `Class.method`.

The gate's shell counters compare two *totals*, which catches the failure they
were written for -- a file on disk but absent from the target's Compile Sources
phase runs nothing, and the count drops.  A total cannot catch the other shape:
one class running twice while another never runs at all leaves the totals equal.

This compares the sets.  Both sides used to be bare method names, and they
agreed -- for a structural reason nobody had written down: no two classes
happened to declare the same method name.  The day they do, a class that never
ran reads as complete, because its names are all present from the class that
did.  So the comparison is qualified, and the failure names the class.

    native_declared_vs_ran.py <tests-dir> <xcresult-bundle>
"""

import json
import pathlib
import re
import subprocess
import sys

CLASS = re.compile(r"\s*(?:public\s+|final\s+|internal\s+)*class\s+(\w+)\s*:")
# Unanchored, and matched with `search`.  `@MainActor func testX()` and
# `override func testX()` are both legal, and an anchor requiring leading
# whitespace also misses a top-level `func testX()` entirely -- which XCTest
# never runs, so it has to be refused rather than quietly not counted.  The
# empty parens are part of the pattern: `testHelper(for:)` is not a case, and
# counting it would fail the gate forever over something real.
CASE = re.compile(r"(?:^|[^A-Za-z0-9_])func\s+(test[A-Za-z0-9_]*)\s*\(\s*\)")
SWIFT_TESTING = re.compile(r"^\s*@Test([^A-Za-z0-9_]|$)", re.M)


def declared(tests_dir: pathlib.Path) -> set[str]:
    """Every `Class.testMethod` the sources declare."""
    found = set()
    for path in sorted(tests_dir.glob("*.swift")):
        text = path.read_text()
        # swift-testing is invisible to both sides at once, so the counts would
        # stay in agreement while the new cases went unmeasured.  Refuse rather
        # than pass something that cannot be seen.
        if SWIFT_TESTING.search(text):
            sys.exit(
                f"FAIL: {path.name} uses swift-testing @Test, which this cannot see"
            )
        current = None
        for line in text.splitlines():
            match = CLASS.match(line)
            if match:
                current = match.group(1)
            match = CASE.search(line)
            if match:
                if current is None:
                    sys.exit(
                        f"FAIL: {path.name} declares {match.group(1)} outside any class"
                    )
                found.add(f"{current}.{match.group(1)}")
    return found


def ran(xcresult: str) -> set[str]:
    """Every `Class.testMethod` the result bundle says was dispatched.

    Outcome-agnostic on purpose: a skipped case is a case that ran and reported,
    and treating it as absent is the exact silent gap this exists to catch.
    """
    probe = subprocess.run(
        [
            "xcrun",
            "xcresulttool",
            "get",
            "test-results",
            "tests",
            "--path",
            xcresult,
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
    )
    # A bundle that cannot be read has to say so.  A traceback here would be
    # loud but unreadable, and an empty set would read as "nothing ran" -- a
    # verdict about the tests drawn from a failure to look at them.
    if probe.returncode != 0:
        detail = (probe.stderr.strip().splitlines() or ["no detail"])[-1]
        sys.exit(f"FAIL: could not read {xcresult}: {detail}")
    found = set()

    def walk(node, suite):
        name = node.get("name", "")
        if node.get("nodeType") == "Test Case":
            # An unattributed case would be `?.testX`, which matches nothing on
            # the declared side and fails loudly rather than quietly.
            found.add(f"{suite}.{name.split('(')[0]}")
        for child in node.get("children") or []:
            walk(child, name if node.get("nodeType") == "Test Suite" else suite)

    for node in json.loads(probe.stdout).get("testNodes", []):
        walk(node, "?")
    return found


def main() -> int:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    tests_dir, xcresult = pathlib.Path(sys.argv[1]), sys.argv[2]
    if not tests_dir.is_dir():
        sys.exit(f"FAIL: {tests_dir} is not a directory")
    have, did = declared(tests_dir), ran(xcresult)
    print(f"  {tests_dir.name}: declared={len(have)} ran={len(did)}")
    if have == did:
        return 0
    for name in sorted(have - did):
        print(f"  declared, never ran: {name}")
    for name in sorted(did - have):
        print(f"  ran, never declared: {name}")
    print("  A class absent from the scheme's test action, or a file absent from")
    print("  the target's Compile Sources build phase, is the usual cause.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
