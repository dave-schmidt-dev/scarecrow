# Verification hazards

> A result with the right *shape* is not a result.

Nine times in one night, this project produced a verdict from an instrument
that was not looking at the thing being tested — and four more times came
within a single commit of it.  In six of the nine the verdict had the shape
everyone expected, so it read as evidence.  The near misses are kept in the
list rather than filed separately: the one that reached a commit and the ones
caught just short of it differ only in when somebody looked, which is not a
property of the mistake.

The cost of catching one is under a minute — `grep` the mutated file, read the
count the runner printed, check which branch emitted the message.  The expensive
part is not the check.  It is remembering that the check is owed.

## The class

An instrument reports a verdict about something it never exercised.  Both
directions are dangerous, and the *expected* direction is worse, because nobody
audits a result that matches the hypothesis:

| verdict | feels like | can actually mean |
| --- | --- | --- |
| green / passed | the code is right | nothing ran |
| red / failed | the check works | a different thing failed |
| mutant SURVIVED | a coverage gap | the mutant never applied |
| no match found | the thing is absent | the pattern could not match it |
| nothing happened | the fix works | it never got as far as the thing being fixed |
| the build succeeded | the sources compile | a stale artifact satisfied the reference |

## What has actually happened here

1. **A test double stood in for the thing under test.** The live-bridge
   backpressure test defined a local `class Busy(Exception)` with a comment
   saying it mirrored `speech_stack.client.Busy`.  Both branches produced the
   same error text, so the test passed identically whether or not the bridge
   distinguished backpressure from failure.  Green in both worlds is not weak
   coverage; it is zero coverage wearing a green tick.

2. **A test selector matched less than it appeared to.** `-only-testing`
   selects a *class*, not a file.  New tests added as a second class in the same
   file were never executed, and two mutants came back SURVIVED off a run that
   could not have killed them.

3. **A mutation harness resolved the wrong root.** A gate script mutated in a
   scratchpad copy reported `91 failed, 0 passed`, which looked like a kill.
   `ROOT` derives from `BASH_SOURCE`, so the copy resolved `ROOT` to the scratch
   directory; every Python file failed for that reason and the native failure
   came from the unrelated `else` branch.  The mutation was never tested.

4. **A mutant was inserted where it disabled nothing.**
   `if False: self._disk_write_failed = True` was added *above* the real
   assignment rather than replacing it.  The original line stayed live, the
   mutant changed no behaviour, and SURVIVED was nearly read as "the new test
   does not cover this".

5. **A gate took a verdict from a process instead of from a run.** The suite set
   the native unit to passed on `xcodebuild`'s exit status alone, which does not
   distinguish "all tests passed" from "no tests ran" — while the comment
   directly above it said, correctly, that a test target nothing runs has
   already stopped working.  Fixed by requiring at least one executed case and
   printing the count, so a silent drop from eleven cases to one is visible too.

6. **A search concluded from an absence its pattern could not have found.** A
   grep for `_close_failed\|def disk_write_failed\|…` was used to establish that
   `recorder.py` lacked a surface that `sys_audio.py` also lacked.  The line
   `self._disk_write_failed = True` sat directly beneath the match and matched
   none of the alternatives, because only the `def` form was searched.  The
   conclusion — "identical shape, same hole, two sites" — would have produced a
   new API for both paths when the fix was a one-line copy from the sibling.

7. **An extraction left its own call site uncovered, and the suite went greener
   for it.** `main()`'s teardown block was inlined where no test could reach it;
   lifting it out as `run_console_teardown(app)` made nine tests possible and
   the coverage real.  What none of them touched was the one line left behind.
   Changing `finally:` to `else:` in `main()` would have left every one of those
   nine green while the normal quit still worked and *every interrupt* — Ctrl+C,
   SIGTERM, SIGHUP, the paths the block exists for — skipped cleanup entirely.
   Caught before the commit by running that exact mutant, and closed by two
   structural tests that parse `main()` and assert the call is in `finalbody`.
   Extraction converts a coverage gap into a smaller, better-hidden one: the
   part that got easy to test is not the part that was risky.

8. **"Nothing happened" spelled the same as the verdict.**  A regression test
   asserted that no storage notice surfaced after a mid-session close, and
   passed against the *unfixed* code: it closed the session during `start()`
   rather than during the timer tick, so the tick bailed at an earlier guard and
   surfaced nothing for a reason unrelated to the bug.  Any test whose assertion
   is an absence has this exposure, because the absence has more than one cause
   and the test cannot see which one it got.  Mutating the guard back out was
   the only thing that separated them — which is the argument for mutation
   testing every negative assertion, not just the interesting ones.

9. **A stale build artifact satisfied a reference the sources cannot.** A new
   iOS test file used `@testable import ScarecrowiOS` and passed, because warm
   DerivedData still held a module from an earlier configuration; the iOS test
   target compiles the app sources directly and no other test file imports at
   all.  The first clean build failed outright.  This is the only one of the
   eight whose lie was *"everything is fine"* about a thing that had never
   worked, and it is invisible to any amount of re-running on the same machine.

10. **A counter agreed with the truth by coincidence.**  Asked whether the gate's
    eleven executed cases were eleven of eleven *declared*, a
    `grep -rhoE 'func test…' | sort -u | wc -l` answered 11 and matched.  It was
    right by accident: `sort -u` counts distinct **names**, not declarations, and
    the target happened to have one test class.  The moment a second class exists
    — the future the same message called one commit away — two classes each
    declaring `testInitialState()` collapse to one, the declared total
    under-reports, and an entire unrun class reads as complete.  Verified rather
    than conceded: two files, one duplicated name, `sort -u` → 1, occurrences →
    2.  `sort -u` is the right instrument for "how many distinct things exist"
    and the wrong one for "does the run account for everything declared".  The
    *shipped* counter never had this flaw — it counts occurrences — so this was
    an ad-hoc answer to a question about the gate, not a defect in the gate.
    Worth stating because the two are easy to conflate on a later read.  The
    shipped counter has a different residual of the same family: equal totals
    are not the same cases, so one class running twice while another never runs
    leaves both numbers intact.  That is why the comparison is now qualified by
    `Class.method` rather than counted.  An
    instrument that agrees with reality for a structural reason nobody wrote
    down is not measuring; it is about to stop agreeing.  That is not a weaker
    version of a wrong measurement — it is how a correct one rots without
    anyone touching it, and it is why every instance here came from a check
    somebody had already been satisfied with.  Nothing decayed.  The ground
    moved.

11. **Two verifications either side of an unwatched branch read as covering
    it.**  The gate's swift-testing refusal was checked twice and never once
    where it mattered: `native_uses_swift_testing` was exercised against a
    fixture and returned 1, and the neighbouring count-mismatch branch was
    falsified end to end with a decoy file.  Neither ran the gate's `@Test`
    branch itself — the one that sets `FAILED=1` and blocks a push.  It carried
    a real defect: the pattern had no trailing boundary, so `@TestScoped` and
    any future macro sharing the prefix would have hard-failed somebody else's
    work over a name that only resembled the thing.  A helper proven correct
    and a sibling branch proven to fire are not evidence about the branch
    between them.  What makes this its own entry rather than a clause under 7
    is that neither verification was weak — the fixture test was real and the
    decoy falsification was real, and it is the *pair* that produced the
    confidence.  A single thin check is caught by the instinct that asks "did
    I actually verify this?"; here that instinct answers yes, twice, and
    stops.  Nothing had to be extracted for it to happen, which is the test
    for whether it is separable from 7 at all.

12. **A fallback that succeeds silenced every check downstream of it.**  The iOS
    app wired its upload queue with
    `(try? RecordingsLocation.root()) ?? NSTemporaryDirectory()`.  Substituting a
    path that *works* is worse than substituting one that fails: nothing throws,
    the listing succeeds, the whole `RootStatus` machinery built to distinguish
    "empty" from "could not be read" never fires, and the screen reports
    "Nothing is waiting" about a container it never opened.  `root()` fails on a
    full disk, which is precisely the state the backlog screen exists to get the
    user out of.  A fallback is an instrument substitution: it answers the
    question with a different subject and reports the answer as though the
    subject had not changed.  Prefer an optional with no substitute, so the
    absence stays visible to the checks written to see it.

## A defensive change no mutant can kill is not safe, it is decoration

Moving a `disarmStorageChecks()` call above a nil-writer guard looked strictly
safer.  It was unreachable — the timer is armed only by a start that produced a
writer — so no mutant could kill it and no test could tell the two orderings
apart.  It was reverted and the assumption pinned by a test instead.

The general form: a change justified as "safer" that no test can distinguish
from its absence has not made anything safer.  It has added a line that a future
reader will treat as load-carrying and preserve through refactors, and it hides
the assumption it was silently relying on.  Pin the assumption; delete the
decoration.

## This gate cannot be honestly probed from a partial copy

Three of the entries above are the same environment biting three different
people, so it belongs here as a procedure rather than as another instance.

`scripts/run_test_suite.sh` derives `ROOT` from `BASH_SOURCE`.  A copy of the
script alone — or of `scripts/` alone — resolves `ROOT` to wherever the copy
sits, so every Python file fails for that reason and the native leg fails from
an unrelated branch.  The result looks exactly like a kill and is not one.

Probe it from a copy of the **whole repository**, and even then:

- Establish the baseline *before* the mutation, in the same copy.  A partial
  tree fails tests for its own reasons — `test_tcc_spike_harness` resolves
  `repo_root()` differently under a symlinked `.venv`, and trimming
  `TEST_FILES` breaks the manifest assertions that read it.
- Compare **leg by leg**, never by exit status.  A red run whose native leg is
  green says nothing about a native check.
- Name each baseline failure before proceeding.  An unexplained one is
  indistinguishable from the effect you are trying to cause.

## Before believing a verdict

- **Confirm the instrument moved.** Read the mutated file, not the diff you
  intended.  Check that the mutant is where you think and that it replaces
  rather than shadows.
- **Confirm the run covered the target.** Counts, not exit statuses.  A runner
  that cannot say how many cases it executed cannot tell you it executed any.
- **Confirm which branch produced the message.** A failure from an unrelated
  path has the same colour as the one you were trying to cause.
- **Never conclude from a search's silence** without checking that the pattern
  could match the thing you claim is missing.  Search for the assignment as well
  as the declaration, the call site as well as the signature.
- **A branch adjacent to two verified branches is not verified.**  Verifying
  a helper and verifying its sibling say nothing about the code between them.
- **After extracting for testability, mutate the seam you left behind.** The
  new tests cover the new function; nothing yet covers the fact that anything
  still calls it, or calls it on the path that mattered.
- **Mutate every negative assertion.**  A test that asserts nothing happened
  passes for every reason that nothing happened, including the wrong ones.
- **Build clean before believing a new import or reference.**  A warm cache
  answers questions about a configuration that may no longer exist.
- **Prefer the artifact over the summary.** Reading a clause rather than a
  description of it, call sites rather than a signature, and the log rather than
  the tally, has caught more here than any amount of re-reasoning.
