# Verification hazards

> A result with the right *shape* is not a result.

Seven times in one night, this project produced — or came within one commit of
producing — a verdict from an instrument that was not looking at the thing being
tested — and in four of those the verdict had
the shape everyone expected, so it read as evidence.  This file exists because
the pattern is not memorable on its own: each instance looks like a local slip,
and only the tally makes it look like a class.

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

7. **"Nothing happened" spelled the same as the verdict.**  A regression test
   asserted that no storage notice surfaced after a mid-session close, and
   passed against the *unfixed* code: it closed the session during `start()`
   rather than during the timer tick, so the tick bailed at an earlier guard and
   surfaced nothing for a reason unrelated to the bug.  Any test whose assertion
   is an absence has this exposure, because the absence has more than one cause
   and the test cannot see which one it got.  Mutating the guard back out was
   the only thing that separated them — which is the argument for mutation
   testing every negative assertion, not just the interesting ones.

8. **A stale build artifact satisfied a reference the sources cannot.** A new
   iOS test file used `@testable import ScarecrowiOS` and passed, because warm
   DerivedData still held a module from an earlier configuration; the iOS test
   target compiles the app sources directly and no other test file imports at
   all.  The first clean build failed outright.  This is the only one of the
   eight whose lie was *"everything is fine"* about a thing that had never
   worked, and it is invisible to any amount of re-running on the same machine.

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
