"""The stub that compiles, ships, and reports nothing.

``ScarecrowiOSApp`` built its ``UploadQueue`` and its ``SessionUploader`` with
``onStatus: { _ in }`` for as long as the backlog screen existed.  Both were
placeholders written to get the wiring compiling; neither was returned to.  The
cost was every fact the transfer side produced -- T11's orphan notice, T12's
pacing, T13.2's metered quote, and the per-chunk progress INV-1 exists for --
arriving at the app boundary and stopping there.

**Nothing in the Swift suite could see it.**  405 cases passed against those
stubs, including every case written about the events themselves: an assertion
about what an event *means* is satisfied by an event nobody receives.  The one
test that caught it was the one that went end to end, and it could only exist
after the wiring did.  A sink is a single argument at a single call site, and
re-stubbing one during a refactor is a three-token change with no failing test
anywhere -- which is precisely the shape this file exists to make loud.

Scoped to ``native/ScarecrowiOS`` deliberately.  The Mac sources are agent-mac's
and the same guard there is theirs to opt into, not mine to impose.
"""

from __future__ import annotations

import re
from pathlib import Path

SOURCES = Path("native/ScarecrowiOS")

# A call site, not a declaration.  At a call site the label is followed straight
# by a closure; a declaration always has a type in between
# (``onProgress: (ArchiveProgress) -> Void = { _ in }``), and its default is a
# legitimate "this caller does not care", not a dropped sink.
CALL_SITE = re.compile(r"\bon(?:Status|Progress)\s*:\s*\{")
DISCARDING = re.compile(r"\bon(?:Status|Progress)\s*:\s*\{\s*_\s+in\s*\}")

# The floor is a positive control, not a budget.  Without it a renamed parameter
# makes every search below return nothing, and a file that finds no sinks at all
# passes for the same reason a file with no stubs does -- the defect this whole
# module is about, one level up.  Growth is fine; a drop means the scanner has
# stopped looking at what it thinks it is looking at.
KNOWN_CALL_SITES = 4


def _production_sources() -> list[Path]:
    files = sorted(SOURCES.glob("*.swift"))
    assert files, f"no Swift sources under {SOURCES}; this test read nothing"
    return files


def test_the_matcher_tells_a_dropped_sink_from_a_declared_default():
    """The predicate, checked against both shapes before it is trusted.

    A regex that matched nothing would make every assertion below pass, so it is
    exercised on a literal of each kind rather than only on the tree.
    """
    assert DISCARDING.search("onStatus: { _ in }")
    assert DISCARDING.search("onProgress:{ _  in }")
    assert not DISCARDING.search("onProgress: (ArchiveProgress) -> Void = { _ in }")
    assert not DISCARDING.search("onStatus: { activity.record($0) }")
    assert not DISCARDING.search("onStatus: { [weak self] n in self?.apply(n) }")


def test_the_scanner_still_finds_the_sinks_it_is_meant_to_be_watching():
    found = [
        (path, match.start())
        for path in _production_sources()
        for match in CALL_SITE.finditer(path.read_text(encoding="utf-8"))
    ]
    assert len(found) >= KNOWN_CALL_SITES, (
        f"only {len(found)} status sinks found where {KNOWN_CALL_SITES} were known. "
        "Either they were removed, or the label was renamed and this file is now "
        "guarding nothing."
    )


def test_no_status_sink_discards_what_it_is_handed():
    dropped = []
    for path in _production_sources():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if DISCARDING.search(line):
                dropped.append(f"{path}:{number}: {line.strip()}")

    assert not dropped, (
        "a status sink throws away everything it is given, so nothing it reports "
        "reaches a screen:\n  " + "\n  ".join(dropped)
    )
