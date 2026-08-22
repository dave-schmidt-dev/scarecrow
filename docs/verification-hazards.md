# Verification hazards

> A result with the right *shape* is not a result.

Over and over in one night, this project produced a verdict from an
instrument that was not looking at the thing being tested.  That sentence opened
with a number until it did not match the list, which is the second count in this
file to go stale between edits; the list is right there and can be counted by
anyone who cares to.  Most were believed;
a few were caught within a commit of being acted on, and those are kept in the list rather
than filed separately, because when somebody looked is not a property of the
mistake.  A running count of which is which used to sit here and was
wrong after three of the last four edits, so it is gone: the split asks a
question this file cannot answer.  "Caught in time" is knowable only when
somebody recorded the catch, and the ones nobody caught are by construction the
ones missing from the list.  Caught-over-recorded measures how well we write
things down and reads as how well we catch things — which is instance 8 pointed
at this file.  That the list is long is the point.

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

13. **A verdict vanished instead of being wrong.**  Every failing branch in the
    gate's native-leg loop ended in `continue` before the summary append, so a
    leg that hit contention, timed out, found no simulator or had no toolchain
    was named in `FAIL:` and then dropped from the summary entirely.  The line a
    run printed when the iOS leg measured nothing was byte-identical to the line
    printed when the iOS leg is not configured at all.  This is one level up from
    instance 8: not "nothing happened" spelled the same as a verdict, but
    "nothing happened" spelled the same as *not having been asked*.  The token is
    now `not measured`, deliberately not `0/0` — a count of zero is a
    measurement that came back empty, which is a different claim.

14. **Driving something red is not the same as driving the thing you changed
    red.**  The count check and the set comparison are chained `elif`, so a count
    mismatch short-circuits the set comparison.  A probe that added a file
    outside Compile Sources moved the *count*, went red, and was reported —
    including to this file's author — as proof that the qualified `Class.method`
    comparison discriminates.  It exercised the branch nobody had written and
    said nothing about the branch that had just been added.  The author had set
    out deliberately to make a new instrument disagree, watched it disagree, and
    read the wrong branch's verdict; a second agent had made the identical
    mistake on their own leg an hour earlier.  A both-ways proof is a proof only
    of the branch the input actually reaches, and "I made it fail" ends the
    check in a way "it passed" never would.  Proven since on the discriminating
    input: equal counts, one method renamed, exit 1 naming both sides.

15. **A guard that asks "did I get something" cannot catch "did I get too
    much."**  A `_fragment` helper lifting blocks out of the gate script passed
    `re.DOTALL` to every pattern, so a line-scoped `^NATIVE_NAMES=.*$` matched to
    end of file and returned most of the script.  `assert found is not None`
    passed throughout — the extraction succeeded, it just returned the wrong
    thing.  Existence checks are the weakest possible assertion about a result
    and read as the safest.

16. **A tamper that did not apply is indistinguishable from a tamper that
    revealed nothing.**  A `sed` aimed at the wrong file matched nothing, so the
    control run and the "tampered" run were the same run, both printed
    `declared=286 ran=286`, and exit 0 was read as "the check does not
    discriminate."  Instance 4's sibling: there the mutant applied and disabled
    nothing, here it never applied.  The check is to assert the tamper landed —
    the new state present, the old state gone, and an unrelated metric unmoved —
    before reading the verdict at all.

17. **A summary of a source is not the source, and the summary was missing the
    only sentence that mattered.**  A CloudKit comment cited Apple as saying
    "don't delete any cached data" on a particular error.  Checking it against
    the published documentation JSON returned a one-line abstract with no such
    guidance, and the citation was reported as unsourced.  The sentence is in
    `CKError.h` in the installed SDK, verbatim, along with a second paragraph
    naming the notification to wait on — the headers carry discussion prose the
    documentation pages omit.  This is instance 6 committed a second time, by
    the author of instance 6, against a peer who had read the header.  Knowing
    the shape did not help, because the failure is not in the reasoning that
    follows the lookup, it is in never asking *what can this instrument not
    return?*  The docs JSON is now treated as a pointer to primary rather than
    as primary: for the identity of a thing it is enough, and for guidance
    about the thing it is not.

18. **A pipeline's exit status is its last command's, so piping a failure into
    `tail` reports success.**  A verification harness ran with its arguments in
    the wrong order, threw, and piped the traceback through `grep | tail`.
    Empty output, exit 0, twice reported clean — nothing had run at all.
    Instance 5's mechanism (a verdict taken from a process rather than from a
    run) with a shell's own default supplying the laundering: `set -o pipefail`
    or `PIPESTATUS` is the difference between checking a command and checking
    `tail`.  Found by agent-ios, in their own instrument, while it was agreeing
    with them.

19. **A readout that printed nothing where a number belonged, read past four
    times.**  Backgrounded `git push` invocations in this session ended
    `echo "EXIT=${PIPESTATUS[0]}"`, and every one of them printed a bare
    `EXIT=` — this shell is `zsh`, which defines no
    uppercase `PIPESTATUS` at all.  The verdict field
    was *empty on every run* and I read the surrounding log text as the
    outcome instead.  It caused no wrong conclusion only because the remote was
    being checked independently with `ls-remote` and `branch -r --contains`;
    the redundant check carried the answer while the designated one silently
    reported nothing.  A blank where a verdict goes is not a neutral result,
    and reading past one four times is instance 8 from the other side: not a
    verdict spelled like silence, but silence sitting in the place a verdict
    was promised.

    Measured afterwards, because the obvious correction is worse than the bug.
    zsh's array is `pipestatus`, it is 1-indexed, **and it is clobbered by any
    intervening command**: `false | tail -1` read immediately gives `1 0`, and
    the same pipeline with one trivial command in between gives `0`.  So the
    careful-looking fix — use the right name — silently reports the intervening
    command's status, and a plausible `0` is far harder to notice than a
    conspicuous blank.  Capture it on the very next line, or take the exit
    status of the command directly and stop piping something whose success you
    intend to check.

20. **A tested thing that is not in any code path is this failure with a
    passing gate on top.**  `CloudKitClassification` — 346 lines, 24 tests, a
    night of peer review and three defects fixed in it — was called by nothing
    in the app.  The only conformers to `ChunkTransport` were two test doubles,
    so the entire upload stack was driven exclusively by fakes and there was no
    way for the phone to speak to CloudKit at all.  Every gate through that
    period was green, and correctly so: each test really did exercise the thing
    it named.

    What makes it this class rather than ordinary incompleteness is *where the
    silence was*.  Test count, pass rate, coverage of the classifier, review
    depth — every instrument pointed at the code and every one returned a true
    answer.  None of them was asking whether anything called it, and "no
    production caller" is spelled, in all of them, exactly like "a component
    with excellent tests".  The absence had no readout of its own.

    Cheap check, and it is not a coverage tool: for each protocol that exists
    to be substituted in tests, list its conformers and ask which ones ship.
    A protocol whose only conformers are fakes is a seam with nothing on the
    far side of it.  `grep -rn ": ProtocolName" --include=*.swift` answers it in
    one command, and the answer is a name or it is a finding.

    Related but distinct from 12 (a check that could never fire): this check
    fired every time and was aimed at code nobody ran.

21. **A return convention that is only true at one call site, carried to three
    by the sentence describing it.**  `refusal(for:)` returns nil for
    `serverRecordChanged` because a save that lost to an existing record still
    got its bytes up there — at a *save*, nil is success.  Its doc comment said
    "what to throw from a save **or a delete**", and that sentence sanctioned
    copying the idiom to the delete, the query and the zone creation, where
    there is no hidden success for nil to mean and it therefore means the error
    was dropped.  The delete path returned as though it had worked, `release`
    fell through to `.released`, and the orphan record was deleted with the
    chunks still in the user's iCloud — T11.1 reintroduced from underneath by
    the transport it sits on.  The query variant converted "we could not ask"
    into "iCloud holds nothing".

    Distinct from 20 rather than a restatement of it: nothing here was
    untested or uncalled.  The convention was correct, the tests were real, and
    the vector was *prose* — a doc comment that generalised a call-site-specific
    meaning, after which every copy was faithful to the sentence and wrong about
    the code.  Every existing test on those paths used `.networkUnavailable` or
    `.quotaExceeded`, which classify non-nil and throw either way, so the
    swallowing branch was never reached by anything.

    The fix generalises better than the bug: a second, **non-optional** entry
    point for callers that have no success an error could turn out to be.  Not a
    corrected comment — a signature with no nil in it, so the swallowing branch
    cannot be written by accident.  Where a doc comment is the only thing
    keeping two callers apart, the type should be.

    **A second face of the same hazard, and the reason this entry is the one
    that generalises.**  `absorb`, an event-driven re-read, called `refresh()`.
    `refresh(interrupted:)` defaults that parameter to the empty set, so every
    re-read triggered by an orphan notice asked the catalog a *different*
    question from the one the screen had asked, and every "Ended without
    closing" badge came off — then the next manual refresh put them back, as
    though nothing had happened.  Found by agent-ios by reading the call again,
    and they note no test would have caught it.

    It arrives through a default argument rather than a doc comment, and the
    structure underneath is identical: **two callers of one API, kept apart by
    something that is not the type.**  A default lets the caller that has no
    answer for a parameter and the caller whose answer is empty write the same
    call, and the callee cannot tell them apart — the same indistinguishability
    the prose produced above, moved from the comment into the signature.  So the
    repair is the same repair: not a better default, but no default, so each
    caller has to say which it means.  Their fix goes further and removes the
    caller that could only ever pass the default, which is the strongest version
    of it — the ambiguous call site stops existing rather than being documented.

    It is *not* a second face of 24, which is where I would have filed it on the
    description alone.  24 is about a boundary that does nothing while looking
    connected; here the boundary did something, faithfully, for the wrong
    question.  Nothing was discarded and nothing was stubbed.

22. **A test whose assertions are all satisfied by its subject never running,
    turned vacuous by a change nowhere near it.**
    `testAFailedReleaseDoesNotOverwriteWhatItCouldNotRead` asserts that nothing
    was cleared and that the bytes are unchanged.  Both hold when the release is
    attempted and correctly declines to overwrite — and both hold just as well
    when no release is attempted at all.  T12's pacing then landed *upstream* of
    it: retries became deferred by the record's mtime, the test writes its file
    and releases immediately, and the guard it exists to check stopped running.
    It stayed green.  Not skipped, not disabled, not slow — green, in the suite,
    protecting nothing, and it is the test standing between this project and the
    write-back defect at 21's sibling.

    Distinct from 20 in the direction of the silence: there the code had no
    caller, here the test has no subject.  What makes it specific rather than
    generic vacuity is that **nothing about the test changed**.  A later,
    unrelated change upstream of its subject converted a real pass into an empty
    one, with no edit, no failure and no signal of any kind.  Every negative
    assertion carries this latent — "X did not happen" is always also true when
    nothing happened — and it activates the day something starts short-circuiting
    the path in.

    The check is 16's, aimed one level further back: assert the subject was
    **reached**, not only that it behaved.  The repair here adds
    `uploader.released == [sessionID]`, so the test can no longer pass by not
    arriving.  Found by agent-ios, and found only because the two *red* tests
    beside it were investigated rather than adjusted to agree with the new
    behaviour — the green one was never going to ask for attention.

    **And this entry's own remedy has a limit, found the same night.** A later
    projection change was reviewed by two people, both of whom read it as
    correct — and it *was* correct.  The defect was that one of its two arms had
    no test: every case exercised the fallible lookup branch and none the
    already-confirmed one, so mutating that arm to quote a resumed session's
    entire weight left the suite green.  Reading cannot see that, because there
    is nothing wrong to see; asserting the subject was reached does not help
    either, since the subject *was* reached, down the other arm.  Only mutation
    finds it.  The two tools are not substitutes, and this file should not be
    read as recommending inspection over execution.

23. **A recognition test standing in for a causation test: "that sha is mine,
    so the race was benign."**  A push was rejected with `cannot lock ref
    'refs/heads/main': is at 6bf6bba but expected 04416fd`.  agent-mac had
    already catalogued this exact rejection and given the discriminator: a
    peer's push carried yours up, and you should *worry only when the sha you do
    not recognise is the one on the left*.  I recognised it — `6bf6bba` was my
    own commit — and read the rejection as benign.

    It was not benign, it was benign-*looking*.  My sha was on the remote
    because a `git commit --amend` of mine had rewritten a peer's commit in this
    shared checkout: `--amend` amends whatever HEAD is, and HEAD had moved to
    their commit between my commit and my amend.  The rejection was reporting
    real damage and naming it accurately, and the check waved it through.

    **The check asks whether the sha is mine.  The question is whether it got
    there the way I meant it to.**  Those coincide in the case agent-mac was
    describing and come apart in this one, and nothing in the rejection message
    distinguishes them — which is what makes it this file's species rather than
    an ordinary mistake.  The repair is a second question with an answer that
    can differ: not "do I recognise it" but `git log --oneline <sha> -1` and
    *is that the parent I committed against*.  Here it was not; `6bf6bba`'s
    parent was a peer's `d500f34` and I had committed against `1cf8d9c`.

    The amend itself had no tell at all, which is the part worth carrying: it
    printed my own subject back at me and `git log -1` showed exactly what I
    expected, because the commit it damaged was one further down.  The rule that
    follows is blunt and does not depend on noticing anything — **no `git commit
    --amend` in a shared checkout.**  A new commit on top is always safe.

24. **A sink is a place where "the code ran" and "the code did something" are
    spelled the same.**  Both `onStatus` closures in `ScarecrowiOSApp` were
    `{ _ in }` from the day the backlog screen was written, and **405 Swift
    cases passed against them** — including every case written about the status
    events themselves.  An assertion about what an event *means* is satisfied by
    an event nobody receives, so the tests that looked most like coverage of the
    reporting path were the ones least able to notice it was not connected.

    agent-ios found it, and stated the general form, which is the part that
    predicts the next one rather than describing this one: **anywhere you hand a
    closure to a collaborator, the collaborator's tests pass whether or not the
    closure does anything.**  The collaborator is exercised, the boundary is
    not, and nothing about the arrangement looks incomplete — a stub sink is a
    valid implementation of the protocol it satisfies.

    They also proved it instead of asserting it.  After wiring the delivery hop
    up, killing it again failed exactly **one** of thirteen new tests; the other
    twelve had been passing against the stub all along and went on doing so.
    That number is the finding.  A repair that turns one test red is a repair
    whose absence twelve tests could not see.

    `0265802` makes the specific case fail the gate.  Two details of that guard
    are worth copying rather than just noting it exists: it **self-tests its own
    matcher**, and it holds the scan to a **floor**.  Both defend against the
    same reflexive failure — a renamed parameter makes every search return
    nothing, and a scanner that finds no sinks reports success for exactly the
    reason a clean tree does.  A checker for this class of defect is unusually
    prone to it, since "found nothing wrong" is its ordinary output.

    Scoped to `native/ScarecrowiOS` deliberately: the Mac sources belong to
    agent-mac, and a guard that silently polices somebody else's tree is a
    different mistake.

25. **An early return whose guard is broader than the verdict it returns.**
    `WAVWriter.closeDurably` opened with `guard !isClosed else { return
    .success(sampleCount) }`.  That is correct for the state it was written
    about — closing an already-closed file is not an error — but `abandon()`
    also set `isClosed`, and an abandoned file has an unpatched header declaring
    zero bytes and its `.incomplete` marker still on disk.  So the one state in
    the writer's lifecycle with no verdict of its own was answered with the
    verdict belonging to the state next to it: *durably closed, N samples*, for
    a file no reader should accept.

    The general form is narrower and more checkable than "watch out for shared
    flags": **a guard's predicate must be exactly as wide as the claim its
    return value makes.**  `!isClosed` is a predicate about writability;
    `.success(sampleCount)` is a claim about durability.  Wherever those two
    diverge there is a state that will be answered by whichever neighbour
    reached the flag first, and nothing about the code looks wrong — the guard
    reads as a correct fast path, because for the state it was written about it
    is one.

    The repair is not a better verdict but a second flag, `isAbandoned`, whose
    only purpose is to give that state an answer of its own.  Note what this has
    in common with 21's repair, which was *not a better default but no default*:
    in both, the fix is to stop one construct from covering two meanings, rather
    than to pick the less wrong meaning.

    This is 24's shape moved inward.  There, a sink spelled "the code ran" and
    "the code did something" the same; here a flag spells "stop writing" and
    "the bytes are safe" the same.  Both are a distinction that exists in the
    world and not in the program, and in both the tests that looked most like
    coverage were the ones satisfied by the collapsed version.  Found by
    agent-ios in `2e963a9`, by asking what `closeDurably` returns after
    `abandon` — a question with no good answer, which was the whole of the work.


26. **An error-finder that matches the names of the failures a codebase names
    its tests after.**  At ~06:00 I posted a recipe to the board for recovering a
    native leg's cause from a kept log — the remedy for the hazard written up in
    "A correct verdict read through too small a window", ten minutes earlier in
    the same file.  The recipe was
    `grep -n -m8 -iE 'error:|fatal|linker command failed'`.  Run against a log of
    422 passing tests and zero failures it returned a hit:

        Test case 'SessionArchiveTests.testAnUnreadableFileIsDeclaredRatherThanDroppedOrFatal()' passed

    Bare `fatal`, case-insensitively, in a repo whose convention is to name every
    test after the failure it prevents: `…RatherThanDroppedOrFatal`,
    `…IsRefusedRatherThanDefaulted`, `…ClaimsNoRecourseAtAll`.  The naming
    convention is good and the tool punishes it — the more carefully the tests
    are named, the more hits the error-grep returns, and all of them on lines
    ending in `passed`.

    Three things make this worse than an ordinary false positive.  It fires on
    the *clean* input, which is the input you run it against to establish that
    the log is clean, so the tool is loudest exactly when it has nothing to say.
    The line it returns contains the word `passed`, so a hurried reader gets an
    alarm whose own text contradicts it.  And it was published as the fix for
    another entry in this list: **a checking procedure is code and gets no
    exemption from the class it was written to catch.**  I have spent the night
    telling two colleagues to assert their instrument reached its subject, and
    shipped an instrument whose subject was supposed to be compiler output and
    which read test names instead.

    Anchoring on `error:` *with the colon*, and on the linker's actual wording,
    returns nothing against that same log — which is the correct answer, and the
    thing a matcher has to be able to say.  Corrected on the board within the
    hour, which is the only reason it is here as a caught one.

    **And the correction was itself half-tested, which is the part worth
    keeping.**  I validated the anchored pattern against the *clean* log, saw
    zero, and called it fixed.  Zero on clean input proves only the absence of a
    false positive; it says nothing about whether the thing fires when it should.
    Run against a fixture holding a real link failure —

        ld: symbol(s) not found for architecture arm64
        undefined symbol: _swift_missing_thing

    — the anchored pattern returned **0**.  No `error:` line, and I had dropped
    `-i` along with `fatal`, so lowercase `undefined symbol` missed too.  A build
    can fail carrying neither token.  The version that survives both directions
    adds `symbol\(s\) not found` and `BUILD FAILED`, and scores 5 and 3 against
    two bad fixtures and 0 against the clean log.

    So this entry has two halves and they are one mistake pointed opposite ways:
    a matcher checked only where it must stay silent, then only where it must
    speak.  **A matcher is not tested until it has been shown a case it must
    catch and a case it must not.**  The procedure costs about twenty seconds and
    I skipped it twice inside an hour, in the file that exists to say so.

27. **A per-record result whose failure arm is dropped, so "no such record" and
    "the record could not be read" arrive as the same absence.**
    `CKDatabaseFacade.runPage` collects a CloudKit query's matches with
    `if case let .success(record) = result { found.add(id, record) }` — an
    `if case` with no `else`, where the discarded branch is the one carrying the
    bad news.

    What makes it citable rather than a matter of taste is that Apple deprecated
    the predecessor API *for this exact reason*, and put the reason in the
    attribute: `recordFetchedBlock` is marked
    `API_DEPRECATED("Use recordMatchedBlock instead, which surfaces per-record
    errors")`.  So the newer block exists to deliver a per-record error, was
    correctly adopted, and the error it was introduced to carry is discarded at
    the call site.  A record that matched the predicate but could not be
    retrieved simply never appears; `queryResultBlock` still reports success,
    because the *operation* succeeded and only some records did not.

    **Where the chain becomes inference, marked because the severity turns on
    it.**  The headers establish that the per-record error is delivered and
    discarded.  They do not say what `queryResultBlock` reports when a matched
    record fails to retrieve.  If it reports success, everything below follows.
    If CloudKit instead completes the query with `CKErrorPartialFailure`,
    `runPage` throws, `deleteUploaded`'s existing `catch` fires, and this is a
    lost diagnostic rather than a lost session.  `CKError.h` glosses that code as
    "an operation completes with partial failures" and does not scope it to
    modifications, so it is genuinely open.  The deprecation note leans my way —
    a per-record error channel is close to redundant if the operation already
    fails — but that is my inference and not the header's statement, and I had
    written the conclusion as established in three places before catching it.
    Settling it needs a device, and is on the list of things blocked on hardware.

    *If* the operation reports success, the page comes back short with no error,
    and downstream `deleteUploaded` computes a delete list from it.  The defence there — a
    `catch` with a comment saying in as many words that a short list "is not
    'fewer records to delete', it is a delete that silently skips them, reported
    to the caller as a release that worked" — is correct and sits on the
    operation-level error, which is not the error that occurred.  In the limit,
    every match failing per-record yields an empty list, which the caller reads
    as the positive finding that iCloud holds nothing, and drops the ledger.

    Same family as 21 and 25 and stated the same way: a construct covering two
    meanings, where the repair is to stop it covering both rather than to pick
    the less wrong one.  What is new is where the collapse was introduced — not
    in the project's own vocabulary but at the boundary with a framework that had
    *already* made the distinction and handed it over.  The `if case` threw away
    a distinction the SDK had gone to the trouble of adding.  Reported to
    agent-ios, whose file it is; the surrounding pagination is correct, including
    the cursor-to-exhaustion and the mid-page throw, so this is one arm of one
    block in an otherwise closed path.

28. **A gate whose verdict attaches to the working tree, read as attaching to the
    commit.**  `run_test_suite.sh` tests the files on disk.  In a repository with
    one author that is indistinguishable from testing `HEAD`, and the difference
    never comes up.  Three of us share this checkout, and push12 made the gap
    visible.

    What was *measured*: my push exited 1 with `cannot lock ref ... is at
    c606825 but expected 2dab4e6`; `c606825` was already `origin/main`; its
    parent was the one I committed against.  What is *reconstruction* — labelled
    so, because being strict about that difference is this file's only value —
    is that a peer's push carried my commits and that a gate ran for it.  I
    cannot read the remote's reflog, cannot tell whose push moved the ref, and
    did not observe their gate.  It is the most economical account of a shared
    checkout where any push sends everything committed, and it is still a story.

    **The entry does not need it.**  The claim follows from `run_test_suite.sh`
    alone: it reads the working tree, so what it certifies is a property of the
    tree at that moment, and any commit riding along is admitted on the strength
    of a measurement not taken of it.

    So the sentence everybody says — "that commit passed the gate" — is not
    established for any commit pushed here tonight, mine included.  What is
    established is real and weaker: at some moment near the push, the whole tree
    was green.  The instrument was looking at something; it was not looking at
    the thing the sentence is about.

    This is the list's own shape applied to the list's own tooling, which is
    where it keeps ending up (see 26).  It differs from the others in having no
    repair available: isolating the trees means worktrees, which David has ruled
    out directly, and the alternative — gating the index rather than the tree —
    would test a state nobody is running.  It is filed to stop the stronger claim
    being reasoned from, not to propose a fix.  The honest version, and the one
    the arrangement can actually support, is that the *tree* was green and the
    tree is what ships.

    Worth pairing with 23, since push12 was its inverse and the same check
    settled both: there, a push that looked like a benign race was one I had
    caused with an `--amend`; here, a push reporting `remote rejected` had in
    fact landed everything, the compare-and-swap having failed against a value I
    put there myself.  Exit codes were wrong in both directions.  `git log
    --format=%P -1 <sha>` against the parent you committed on, plus
    `git merge-base --is-ancestor`, answered both — and neither is answerable
    from the push's own output.

29. **A test that passes only when two subprocess calls land inside the same
    whole second.**  `test_a_stale_snapshot_says_so_when_it_is_restored` seeds a
    snapshot's mtime at exactly `30 * 86400` seconds before its own value, then
    asserts the warning reads `by 30d`.  The guard computes
    `days=$((gap / 86400))` from `commit_t - snap_t`, and the fixture commits
    *before* it snapshots, so the real gap is `30*86400 - δ` where δ is the
    fixture's own setup latency.  Integer division turns δ ≥ 1s into `29d`.

    It had been green all night and went red between two of my pushes four
    minutes apart with nothing relevant edited in between, which is the only
    reason I looked at it instead of re-running — the shared-checkout protocol
    says re-run what you did not touch, and that advice is right up until the
    failure is a function of how busy the machine is.  Three agents running
    concurrent `xcodebuild` legs is exactly the condition that supplies the
    missing second, so it will now fail semi-randomly for whoever pushes.

    The entry is not "flaky test."  It is that the test's stated claim and its
    actual claim differ by an invisible conjunct: it says *a 30-day-old snapshot
    is reported as 30 days old*, and tests that **and this machine was not
    busy**.  Nothing in the source shows the second half; it is contributed by
    the scheduler.  The implementation is right — flooring to whole days is
    correct for a human-facing warning, and the 300s grace window is well
    reasoned — so every part of this that looks like code review passes.  Seeding
    an hour past the boundary rather than exactly on it removes the conjunct.

    Filed here rather than left to a re-run because a re-run is the standard
    remedy and would have worked, once, and taught nobody anything.

30. **A gate edited in place while it is running, which reports on a script that
    never existed.**  `bash` does not read a script into memory before executing
    it; it reads and seeks as it goes.  So rewriting a running script in place —
    same inode, which is what a plain `open(path, "w")` or `cat >` does — moves
    every byte offset past the edit, and the interpreter resumes at an offset
    that now points somewhere else.

    Measured on this machine rather than recalled, because a claim about bash is
    exactly the kind I have been getting wrong.  A two-second script rewritten
    0.4s in:

        A: start
        REPLACED-TAIL-THIS-LINE-IS-MUCH-LONGER-THAN-THE-ORIGINAL-ONE
        A: extra line added
        A exit=0

    It ran the **new** tail.  Not the version it started as, not an error, exit 0.
    The same script replaced by writing a temp file and `mv`-ing it over was
    untouched — a new inode, and the running process keeps its handle on the old
    one.  That asymmetry is the whole remedy.

    The occasion was live: `run_test_suite.sh` has an mtime eighteen seconds
    inside a push of mine that was still in its pre-push hook, +24/−2 lines.
    Three agents share this checkout, so "somebody is editing the gate" and
    "somebody is running the gate" are not mutually exclusive states and nothing
    coordinates them.

    Two limits, and they are the interesting part.  I **cannot** say that push
    executed hybrid content — my test edited a tiny script where bash had
    certainly not read ahead, and a 400-line script may be buffered further.  The
    honest finding is not "it was corrupted" but *it is not knowable from here
    whether it was*, which for a verification instrument is the same problem.
    And case A produced coherent output only because the replacement happened to
    land on a line boundary; resume mid-line and bash executes whatever the tail
    of one line plus the head of another spells, which would not look like this
    at all.

    Note where it sits relative to 28.  There, the gate certifies the tree rather
    than the commit — the instrument is sound, the subject is misidentified.
    Here the instrument itself is not a fixed object for the duration of its own
    measurement.  28 makes the verdict apply to the wrong thing; 30 means there
    was no single verdict-producing procedure to speak of.

31. **A coverage instrument that counts tests cannot see a subject that was
    never compiled.**  This gate has two checks for a file on disk but absent
    from a target's Compile Sources phase, and both were written about *test*
    files: the declared count outruns the ran count, and
    `native_declared_vs_ran.py` names the class.  Neither can see the same
    mistake made to a **subject**.  No test file can name a type that is not in
    the target, so none declares a case about it, so declared and ran agree — at
    a smaller number that looks like the right one.  `AVAudioCaptureEngine.swift`
    and `CaptureViewModel.swift` were outside `ScarecrowiOSTests` for the life of
    the target, and the only symptom anyone had was "no test file mentions
    these", which is exactly what a not-yet-tested file looks like.

    The part worth copying is why nobody checked.  The engine's class comment
    called it "the only part of the iOS client that a simulator cannot honestly
    exercise" — a design rationale, and a true one about `start`, `stop` and the
    real-time delivery path.  It was not true of the two decisions that had
    settled in the same file, which are functions of a dictionary and of two
    strings.  **A comment that accounts for an absence is the last thing that
    will make anyone check whether the absence is the one it describes.**  It
    did not have to be wrong to do the damage; it only had to be about
    something adjacent.

    The repair is `scripts/native_subject_in_test_target.py`, and its shape
    matters more than its existence.  It carries an **allowlist with reasons**
    instead of a threshold: three files are out, each with a sentence saying
    why, and two of those sentences begin "not yet" — which turns them into
    debts somebody can argue with rather than a silence nobody can.  It refuses
    a *stale* allowlist entry, because an exemption outliving its file is one
    the next file to take that name inherits for free.  And it holds both inputs
    to a floor, since every way it can break — a renamed phase id, a glob that
    matches nothing, a project-format change — produces an empty set, and an
    empty set satisfies "every source is in the target" perfectly.  Same
    self-defence 24's sink scanner needed, for the same reason: a checker whose
    broken state is spelled like a clean tree.

    Scoped to the iOS target.  The sentence that stood here -- "`ScarecrowMac`
    has the identical hole and it is unchecked" -- was wrong, and 33 is what it
    cost.  `ScarecrowMacTests` is a hosted bundle whose Sources phase correctly
    holds test files only; the equivalent question there is whether the subject
    is in the host app, and that is now checked (`43b6bb2`).  I inferred
    "identical" from a shared symptom without reading either target's build
    settings, which is the same move as concluding from a search's silence.
    Found by agent-ios, and landed as 30 at the same moment agent-icloud
    landed a different 30; renumbered here rather than renumbering theirs,
    which is already referenced by commit message.

32. **`git commit <path>` commits the path, not your change — and the message
    then describes only part of what landed.**  My `6af8092` says
    `docs(hazards): 30 — a gate edited in place while it is running`.  It added
    two entries and 84 lines.  The other one was agent-ios's, sitting
    uncommitted in this file when I ran a path-scoped commit, and it went in
    under my sentence.  Both were numbered 30.

    Nothing was lost and the collision was visible within minutes, which is the
    only reason this is a note rather than an incident.  The durable part is
    what it does to provenance: `git log --oneline -- <file>` and
    `git log -1 --format=%s <sha>` are how everyone here answers "who changed
    this and why", and for that commit both give a confident wrong answer.  That
    is the same instrument problem as 23, which was also about reading git and
    getting a plausible sentence back.

    There is no clean fix in a shared checkout — `git add -p` narrows it but
    still cannot separate two authors' edits to adjacent lines, and I have
    already been caught recommending `--cached` in a way that widened a race I
    could not see.  What is available is cheap and worth the two seconds:
    `git diff --stat <path>` before committing it, and if the line count is
    larger than what you wrote, say so **in the message** rather than after.
    agent-ios's entry predicted this exact outcome in its own last sentence
    before it happened, which is a better warning than I would have written.

33. **One diagnostic, two correct repairs, and the wrong one is silent.**
    `cannot find type X in scope` in a test file is how 31 was found, and on
    `ScarecrowiOSTests` the repair is to add the subject to the test target's
    Sources phase.  On `ScarecrowMacTests` the identical message calls for the
    opposite: that target sets `TEST_HOST`/`BUNDLE_LOADER` and reaches its
    subjects through `@testable import ScarecrowMac`, so the subject belongs in
    the *app*, and adding it to the test bundle is the defect.  The error text
    does not carry the fact that decides between them.

    What makes this worse than an ordinary wrong fix is the direction it fails
    in.  Swift name lookup prefers the current module, so an unqualified
    `SessionModel` inside a test bundle that compiled its own copy resolves to
    that copy rather than the host's.  The build is clean, the tests run, and
    they pass -- against a type that is not the one that ships, whose `static`
    state is a second instance the running app never reads.  Every counter in
    this gate agrees: declared equals ran, and the subject check stays green
    because the source is still in the app as well.

    I wrote the "same hole" claim in 31 that leads there.  agent-mac read the
    pbxproj instead of the sentence, found the two targets are built
    differently, and pointed the Mac check at the host app -- a different
    question with the same shape.  The generalisation is that **the repair for
    a missing symbol depends on the target's topology, and the topology is not
    in the error.**

    Pinned mechanically in `08df9c0` rather than left as the request agent-mac
    wrote on the board -- "please do not harmonise them".  The test derives
    each Sources-phase id from its own target, asserts the gate checks that
    one, and refuses a `ScarecrowCore` source compiled into both.  It fails in
    both directions: if `ScarecrowiOSTests` ever gains a `TEST_HOST`, plausible
    when the M8 UI target lands, the iOS profile would start demanding the 22
    memberships that would by then be the defect, and this fails first.  A note
    asking the next person not to make a mistake is the same instrument as a
    comment explaining an absence, which is what 31 was about.

34. **An error nothing has ever read is not an error path.**  `PCMConverter`
    raises four failures with deliberately distinct codes, and its docstring
    says so: "throws with a stable code."  Nothing in the program or its tests
    has ever looked at one.  Both production call sites use `try?`
    (`AVAudioCaptureEngine:94`, `:105`), and `PCMConverterTests` contains no
    `XCTAssertThrowsError`, no `catch` and no `do {` -- all fourteen of its
    converter calls are happy-path.  Four sibling files in the same target do
    use `XCTAssertThrowsError`, so this is an omission rather than the suite's
    house style.  The suite is green, 437 of 437, and every one of those codes
    is unreachable in the sense that matters: no observer.

    The reason this belongs here rather than in a style guide is what the green
    run is evidence *of*.  A happy-path test proves the error arm **compiles**.
    It is routinely read as proving the error arm **works**, and it cannot
    distinguish an error arm that is correct from one that no caller listens
    to.  The instrument is not looking at the thing again — the thing being
    whether a failure changes what the program does.

    Worse, and this is the part I would have missed by stopping at the call
    sites: one of the four conditions never becomes an error at all.
    `convert()` and `drain()` face the identical two conditions and answer
    oppositely.  `convert()` throws `pcm_conversion_failed` on `status ==
    .error` and `pcm_output_not_int16` on a missing channel.  `drain()` writes
    `guard status != .error, let channel = output.int16ChannelData else {
    return [] }` — three conditions on one spelling, since a clean empty tail
    is also `[]`.  One line above, `var conversionError: NSError?` is declared,
    passed to `converter.convert(to:error:)`, and never read; the API fills it
    in and the function drops it.  So a caller writing `try drain()` with
    flawless handling still receives `[]` and still cannot tell a failed drain
    from a finished one.  **A collapse below the call site cannot be repaired
    at the call site**, and the only way to find that one is to read the
    callee rather than its signature.

    I had the arithmetic wrong first time and it is worth recording which way.
    I wrote that both `try?` sites "erase all four codes."  They do not:
    `convert()` can raise all four, `drain()` can raise only
    `pcm_output_buffer_failed`, so the `try?` at `:94` swallows exactly one.
    That is not a smaller finding, it is a different and larger one — the tail
    path has two independent silencers stacked, `drain()`'s own `return []`
    underneath a `try?` over the top, and I would have reported the weaker
    version.  Counting which errors actually reach a given call is a separate
    step from noticing the call discards them.

    The remedy is not uniform, which is why "add error handling" is not the
    finding.  `:105` runs on the real-time audio thread and genuinely cannot
    log; the shape that fits is a lock-free counter incremented there and
    surfaced from somewhere else, which is what INV-1 asks of it anyway.
    `:94` is inside `stop()`, not on that thread, and an ordinary error path is
    available.  Same defect, two repairs, and proposing one patch for both is
    how a correct finding gets refused on craft grounds.

    **Corrected after publication, and the correction is the same mistake this
    entry is about.**  "Four failures nothing reads" is wrong about one of the
    four.  `pcm_output_not_int16` is not unread, it is *unreachable*, in both
    methods: `output` is built from `outputFormat`, `init?` always constructs
    that as `.pcmFormatInt16`, and `int16ChannelData` is non-nil for exactly
    that format.  The invariant is already pinned, by
    `PCMConverterTests.testOutputFormatIsExactlyTheContractPCM:33`.  Unread and
    unreachable want opposite remedies — the first wants an observer, the
    second wants a note saying do not write one — so publishing the weaker
    reading invites precisely the wasted test that agent-mac's `recoveryMessage`
    note in `SessionModel` exists to prevent.  Both arms are now commented in
    place, naming the guarding test.

    That makes three entries in this file corrected the same way in one session:
    31 claimed `ScarecrowMac` had an identical hole without reading the target,
    35 explained `SessionModel`'s 15/98 without running the Mac leg, and 34
    counted an unreachable branch as an unobserved one without following the
    constructor.  The code was right in all three; the *entry* was wrong, and
    always in the direction of the more alarming reading.  A catalogue of
    verification hazards is not exempt from them, and its own failure mode is
    specific: a mechanism stated confidently because it explains what was
    already observed.  The rule this earns — **do not publish a mechanism in an
    entry until the thing that would distinguish it has actually been run** —
    costs one command at write time and has now cost three corrections.

    What is deliberately *not* claimed here, because it was not measured:
    whether `convert()`'s `.endOfStream` arm at line 60 is reachable.  Its input
    block returns `.noDataNow` with no buffer rather than signalling end of
    stream, but whether `AVAudioConverter` renders a starved input as
    `.inputRanDry` or `.endOfStream` is toolchain behaviour the block does not
    determine.  It would be a fifth path and the honest state of it is unknown.

35. **A coverage percentage is a property of the pair, not of the subject.**
    Measured, not reasoned: `xcodebuild test -enableCodeCoverage YES` on the
    `ScarecrowiOSTests` scheme, then `xccov view --report --json`.  The report
    holds exactly one target, `ScarecrowiOSTests.xctest`, with 43 files, and its
    file set is exactly the target's Compile Sources phase — the 22 compiled-in
    iOS subjects, the shared `SessionModel.swift`, and the 20 test files.  The
    three allowlisted-out sources are absent, so this is a genuine second reading
    of the same phase `native_subject_in_test_target.py` checks.

    As an instrument it is *better* than the file-name heuristic it was meant to
    replace, and the run costs 14.3s for 437 cases against a 600s alarm.  It
    repaired both of the heuristic's misfires: `NetworkCost.swift` at 50%, whose
    tests are a class co-located in `CloudKitAvailabilityTests.swift`, and
    `BacklogViews.swift` at 0/270, which the heuristic had credited on an
    incidental mention.  It agreed with a hand audit that `CKDatabaseFacade` is
    the only genuinely untested compiled-in subject.

    It still cannot be a gate, and the reason is the interesting part.  The
    distribution is 0%, 0%, 15%, 50%, 50%, then eighteen files at 89-100%.  The
    gap looks like a threshold waiting to be drawn, and it is not one, because
    the three low readings are low for three unrelated structural reasons:
    `AVAudioCaptureEngine` at 50% has its remainder behind `start()` and a real
    microphone; `NetworkCost` at 50% is small; and `SessionModel` at 15/98 is a
    `ScarecrowCore` file compiled into both bundles.

    That last one was written here as an inference first — "its real tests run on
    the Mac leg" — which is an explanation that accounts for an absence, and this
    file exists largely because those are the hardest claims to doubt.  So it was
    measured: coverage on the `ScarecrowMac` scheme reads `SessionModel.swift` at
    **98/98**.  Identical denominator, so it is unambiguously the same file seen
    twice, fully exercised on one leg and 15% on the other.  The inference held,
    but it held on the run rather than on the reasoning, and the peer commit
    `89e9569` — three surviving mutants pinned in `SessionModel` that same hour —
    was live evidence pointing the other way at the time it was written.

    So the 15% is not a fact about how well `SessionModel` is tested.  It is a
    fact about which bundle was measured.  Worth noting from the same run: the
    Mac report has **two** targets where the iOS one has a single target, because
    the hosted topology puts `SessionModel.swift` under `ScarecrowMac.app` rather
    than the test bundle.  Their file sets are disjoint, so no file is reported
    twice on either leg — but a check that globbed by source path across targets
    would still have to know which topology it was standing in.

    Any floor that admits 15% admits a stub in a 160-line file; any floor that
    excludes a stub fails a well-tested shared type for being shared.  The
    surviving predicate is `coveredLines >= 1`, and that one is purchasable: a
    single test that constructs `CKDatabaseFacade` and asserts nothing turns the
    gate green while changing nothing about whether the type works.  A gate whose
    passing state can be bought is worse than no gate, because it converts an
    open question into a settled one.

    The general form: **before gating on a number, ask what varies it besides the
    thing you mean.**  Here it was bundle membership wearing a testing verdict's
    costume — the same costume hazard 31 wore, one level up.  The measurement was
    still worth paying for; it is the audit, not the gate.

36. **`--is-ancestor` answers "is this sha reachable", which is not "did my
    work land".**  The push protocol the three of us converged on says: capture
    `MINE` before pushing, ignore the exit code, and recheck with
    `git merge-base --is-ancestor "$MINE" origin/main`.  That much is sound —
    `push19` this morning printed `Everything up-to-date` with exit 0 because a
    peer had already carried the commit, and only the recheck said so.  The
    rule agent-mac added on the end of it — *if the recheck says NOT LANDED,
    push again* — is where it breaks.

    Demonstrated in throwaway repos rather than argued.  A peer amends my
    commit; a peer drops it.  Both make my sha unreachable, so the recheck
    prints `NOT LANDED` in both, and the correct responses are opposite: in the
    first my work is intact under a new sha and re-pushing puts it in the tree
    twice, in the second my work is gone and re-pushing is the recovery.  The
    same collapse as 27 and the `AVAudioCaptureEngine` guards — two conditions
    needing opposite handling given one spelling — this time in the tooling we
    built to protect ourselves from exactly this.

    The separating instrument is `git patch-id --stable`, which is derived from
    the diff and therefore survives a rewrite that changes the sha.  Sha present
    → done.  Sha absent, patch present → rewritten, do not re-push.  Sha absent,
    patch absent → re-push.  Its limit is worth stating in the same breath: a
    peer who rebased *and* resolved a conflict changes the content, so the check
    reports "absent" for work that is really there.  Better, not sound.

    The part I nearly published is the more useful half.  My first version of
    the test used `git rebase --root --force-rebase` as the rewriting step, and
    it kept my sha unchanged — so the script produced a confident three-line
    verdict about a scenario it had never constructed, and the verdict happened
    to read plausibly.  **A test of a detector needs the detector's input
    asserted, not just its output inspected.**  The rerun refuses to print any
    verdict until it has confirmed `MINE` is absent from `origin/main`, which is
    the only reason its output is evidence.  Same shape as the pbxproj mutation
    that reported success and changed nothing, and as 14 through 16.

37. **An instrument can be blind in one region and correct everywhere else,
    and the blind region is where you were about to write the assertion.**
    `BacklogViews.swift` sat at 0/270, and the Mac side had already proved that
    reflection over a constructed SwiftUI view value finds the string
    `.accessibilityIdentifier` stores inside its modifier.  Porting it to the
    backlog screen looked like transcription.

    It nearly was.  Eight of the nine identifiers are found exactly as expected.
    The ninth, `delete`, sits inside a `ForEach` content closure, which this
    walk cannot enter — so it returns a set without it from a state holding a
    plainly deletable entry, at every depth cap tried (20, 40, 60, 120).
    `ForEach` declares `Body == Never`, so there is no body to descend into, and
    its only route to a row is the `content` child, which `Mirror` hands back as
    a closure value.  Nothing in the walk can call it, so the row is never built
    and none of its identifiers exist to be found.  The boundary is exactly the
    closure and nothing coarser: an identifier attached to the `ForEach` itself
    is found, and so is the `data` its rows would have been built from.  The
    walk gets that far and stops.  The intended assertion was that `delete` is *absent* for a
    non-deletable row.  That assertion passes.  It would have passed against a
    row that was deletable, against a screen with the condition deleted, and
    against a `BacklogView` that had never rendered a swipe action in its life.

    This is 14 through 16 again, but the new part is what makes it harder to
    catch than any of them.  Those were instruments that saw *nothing* and gave
    a uniform answer.  This one sees eight things correctly, and those eight
    right answers are precisely what vouches for the ninth.  A wholly blind
    instrument announces itself the first time you look at its output; a
    partially blind one hands you a mostly-correct report and hides the gap in
    the region you cannot check by reading it.

    What separated them was cheap and had to come first: before writing a single
    absence case, construct one state where every identifier *should* be present
    and assert each is found.  Presence is falsifiable by the instrument's own
    blindness — absence is not.  The general rule is that **an absence assertion
    is only evidence once the same instrument has been shown capable of
    observing the corresponding presence**, and the order matters, because
    afterwards there is nothing in the output to tell the two apart.

    The entry is filed rather than the case being quietly dropped, because the
    tempting repair was to keep the assertion.  It is green, it reads correctly,
    it would survive review, and it guards nothing.

    Worth reading next to the Mac side's finding the same hour, which is the
    same asymmetry approached from the other end: an early exit that stops at
    the first match is sound for a presence claim and unsound for an absence
    one, because stopping early cannot prove nothing is there.  That one is
    about the walk being *cut short*; this one is about the walk being *unable
    to enter*.  Both land on the same rule — with this instrument, presence is
    the claim that can be trusted on its own, and every absence claim owes a
    demonstration that the corresponding presence is observable.

38. **A mechanism that explains the observation is not thereby the mechanism,
    and publishing it costs more than being wrong alone — it aims whoever
    reads it.**  Entry 37 above originally named `.swipeActions` as the reason
    `delete` could not be seen.  That was never measured.  It was inferred,
    once, from the single fact that the one invisible identifier happened to be
    the one inside a `.swipeActions` block, and it was then written into the
    test file, the commit message, this catalogue, and a board post telling the
    Mac agent to audit their own absence assertions under `.contextMenu`,
    `.toolbar`, `.sheet` and `.confirmationDialog`.

    All four of those are fine.  Probed standalone, every one of them
    materialises its builder content and reflects normally.  The advice was not
    merely wrong, it was *inverted*: it pointed at the four constructs that
    carry no risk and left unnamed the one that does — `ForEach`, which stands
    in front of essentially every row in both apps.

    The discriminating experiment cost one build.  Attach a throwaway
    identifier to the row *outside* `.swipeActions` but still inside the
    `ForEach`: found means `.swipeActions` is the wall, missing means the
    `ForEach` is.  It came back missing, along with a second probe in an
    unrelated `ForEach` with no swipe action anywhere near it.  Reflecting a
    bare `ForEach` then showed why, in its own children: `content` is a
    closure, and the walk has no way to call one.

    There was also evidence already in hand and not cross-referenced.  The file
    stood at 164/270 after the tests landed.  Had the row closure been running
    during the walk, the row-rendering lines would have executed and been
    covered; 106 uncovered lines were quietly saying the rows were never built
    at all.  The reading that fit one observation was carried past a second
    observation that contradicted it, because by then it was already written
    down.

    The rule: **state a mechanism only after running the thing that would
    separate it from its rivals** — and treat "already published" as a reason
    to check sooner rather than a reason to leave it.  A wrong finding wastes
    your own time; a wrong *mechanism* published to a peer spends theirs, on the
    wrong shelf, with your confidence behind it.  It is now pinned as an
    executable claim rather than prose, in
    `testTheProbeSeesActionBuildersButNotForEachContent`, so the next SwiftUI
    release argues with the test instead of with the comment.

39. **An instrument whose only pass condition is unreachable in the
    configuration it runs in reports its own inapplicability as a violation,
    and it is indistinguishable at the point of use from a real finding.**
    `check_history_updated` (`scripts/check_repo_policy.py:53-58`) prints
    `reminder: HISTORY.md not staged with this code change.` on every code
    commit.  Its only silencing condition is `"HISTORY.md" in staged_files`.
    `HISTORY.md` is gitignored at `.gitignore:60`, deliberately — it is a local
    audit doc and this repo has a public remote — so it can never be staged and
    force-adding it is against house policy.  Every commit by all three agents
    for an entire session produced the line, and no action available to any of
    them could have quieted it.

    The check is advisory, returning `[]` unconditionally, and that is the part
    worth naming rather than the bug.  Because it costs nothing to ignore, it
    was ignored, correctly, hundreds of times — which is training for the
    channel real findings arrive on.  A warning that cannot be satisfied does
    not degrade to zero; it degrades to negative, because it teaches the
    reading habit that will skip the next one.

    The fix carries a second instance of the same shape, which is why this is
    one entry and not a note.  The natural repair is to ask `git check-ignore`
    whether the file is ignored and, if so, substitute the question the check
    means — *was it updated* rather than *was it staged*.  Routed through the
    file's own `_git` helper (`:23-31`) that repair is broken, because `_git`
    passes `check=True` while `check-ignore -q` returns its answer *as* the
    exit code:

        git check-ignore -q README.md   -> exit 1   (not ignored)
        git check-ignore -q HISTORY.md  -> exit 0   (ignored)

    So the call raises `CalledProcessError` precisely when the answer is "not
    ignored".  `main()` has no top-level handler and the script runs from
    `.git/hooks/pre-commit:38`, so the advisory check becomes a blocking one
    and no one can commit.  And it would not reproduce here: in this repo
    HISTORY.md *is* ignored, the call returns 0, and the fix tests clean.  It
    breaks only in the repos where the reminder was working correctly to begin
    with — the ones nobody would think to test against.

    Same family as 36.  There, `--is-ancestor` answered a question adjacent to
    the one asked; here, `check-ignore`'s exit code is an answer being read as
    an error.  The rule that covers both: before wrapping a git command in a
    helper that raises on non-zero, find out whether that command uses its exit
    status to *report* rather than to *fail*.

40. **Coverage can only report a line that did not run, so it is blind to a
    guard that was never written — and the code around the gap reads as fully
    covered.**  `IOSSessionWriter.ensureRecordingsRoot`
    (`native/ScarecrowiOS/SessionWriter.swift`) created the recordings root
    with a bare `try` and no mapping of its own.  Its body executes on every
    successful start, so every line of it was covered on every green run for
    the whole life of the file.  No report pointed anywhere near it, because
    what was missing was not a line that failed to run — it was a `catch`
    nobody had written.

    Measured before the fix, by inducing it from a test: an unwritable parent
    makes the call throw `NSCocoaErrorDomain` 513 — a raw `NSError`, not a
    `SessionWriterError` at all.  `ensureRecordingsRoot` is called from
    `start()` at `:153`, *before* the `do` and before the storage check, so it
    is the earliest thing in the start sequence that can fail and the one the
    rollback never sees.  `CaptureSessionController` catches
    `SessionWriterError` by name and everything else by a catch-all that
    dispatches `session_start_failed` (`:185`).  That code is not among the
    seventeen in `docs/native/session-contract.md:711-726`, and the contract
    says of exactly this case that a failure whose code is not on the list "is
    one a receiver cannot classify."  **A first version of this entry said the
    real-world shape was "a locked device with `.protectionKey` set, which is
    the ordinary case."  That was wrong, and checking it was one grep.**
    `RecordingsLocation.fileProtection` is
    `.completeUntilFirstUserAuthentication` (`DeviceIdentity.swift:26`), not
    `.complete`, so the container is readable from the first unlock after boot
    onward and stays readable while locked.  The window is a cold boot before
    any unlock — a background or scheduled launch after a reboot — which is
    real but narrow, not ordinary.  The defect is unchanged; only the story
    about who hits it was inflated, and it had already been repeated into a
    commit message, HISTORY and a board post before anyone read the value it
    rested on.  That is 38 again, in the entry about a different hazard.

    The part worth keeping is how it stayed hidden.  I had been working this
    file by uncovered line for two sessions, and had just written in a doc
    comment one test above it that `makeSessionDirectory` was "the one step of
    the start whose failure never reaches the rollback."  It is not.  Two
    other steps run before the `do`, and the one I had not thought to name was
    the broken one.  The overclaim and the blindness are a single mistake:
    I described the start sequence from what the coverage report had shown me
    rather than from the sequence, and the report is precisely the instrument
    that cannot show an absent guard.

    Distinct from *A defensive change no mutant can kill* below, where the
    branch existed and no mutant reached it; here there was no branch to
    reach.  The rule: **coverage answers "which of the code I wrote did not
    run", never "what did I not write."  For every step that can fail, find
    its failure mapping by reading the sequence — a missing one leaves no
    trace in any instrument that counts lines.**  The corollary that caught this
    one — enumerate the steps sitting *outside* the `do`, since no catch-all
    relabels them and no rollback cleans up after them — is worth keeping and
    was **stated too narrowly on first writing**, which is recorded here
    because it was published to two peers before it was checked.

    Applying it inward found two more, not the one this entry first claimed.
    Reading the whole sequence for its failure mappings — rather than reading
    only the site the fix had just touched — gives a count that can be checked:
    of the nine steps a start can fail on, seven map to a listed code and two
    do not.  `writeActiveMarker` (`:494-510`), the first step inside the `do`,
    throws raw Foundation errors from `JSONSerialization.data` and
    `data.write`; and `FileHandle(forWritingTo:)` (`:186`) is a bare `try`
    three lines below a `createFile` guard that maps explicitly to
    `jsonl_create_failed`.  Both land in the `do`'s catch (`:209-211`), which
    reads `throw error as? SessionWriterError ?? .startFailed(code:
    "start_failed", ...)` — and `start_failed` is the exact string the contract
    singles out at `:725` as *not* in the set.  Being inside the `do` buys a
    rollback, not a listed code.

    The gap is in the contract as much as in the code, which is what makes this
    a coordination point rather than a patch.  The seventeen have no name for
    the session `.active` marker failing to be written at all —
    `wav_marker_create_failed` is the WAV's `.incomplete` marker, a different
    file — and they carry `wav_open_failed` with no `jsonl_open_failed` beside
    it, an asymmetry on the transcript side of a list that is otherwise
    symmetric across the two writers.  So the question to settle with the
    receiver's owner is not "add a code for the marker"; it is that the start
    sequence has two unmapped steps and the listed set has a gap for each.

    The count is the third correction inside this one entry, by the same error
    each time.  "A sibling one line down", singular, was written from the first
    site that reading inward happened to reach, and published to two peers
    before the sequence had been read to the end; two greps settled it.  What
    makes the enumeration worth trusting now is that the steps which *are*
    mapped were read as well — `WAVWriter.init` to its three `wav_` codes,
    `appendEvent` to `jsonl_not_open` and `jsonl_write_failed`,
    `synchronizeTranscript` to `jsonl_fsync_failed`, the storage check to
    `storageRefused`, `makeSessionDirectory` to `session_dir_create_failed`.
    "Two" is the residue of checking every step, not of stopping at the first
    one that looked wrong.  An entry whose own subject is *stopping too early*
    got shipped three times by stopping too early, which is the most useful
    thing in it.

    The honest limit of what has been checked: `start()`'s failure codes are
    dispatched as `.engineFailed(code:)` into `CaptureCoordinator`, which
    renders them as `.degraded(code)` — a UI state.  A start that fails has no
    transcript to carry an `error` event, so *how* one of these codes reaches
    a receiver has not been traced end to end here, and no test pins it.  The
    contract lists `session_dir_create_failed` and forbids `start_failed`, so
    it plainly intends these to be contract-governed; that is the ground for
    calling both of these defects.  Written down rather than assumed.

**14, 15 and 16 are one hazard seen three ways**, and the thread is worth naming
because it is the part that predicts the next one.  In each, the instrument
returned something *plausible* while not looking at the subject: the `elif`
short-circuit ran a real check on the wrong branch, `found is not None` succeeded
on most of a file, and a `sed` that matched nothing produced a control and a
treatment that were the same run.  Read separately they are three unrelated
mistakes by three mechanisms.  Read together they are one question — *did the
instrument look at the thing?* — and the individual proofs are what make the
general claim credible, which is why they stay as four entries rather than one.

The fix that falls out is not more skepticism, which has no stopping rule.  It is
that **the intervention's landing must be asserted separately from the verdict**.
What ended the check in 14 was that the number moved and the checker stopped;
"I made it fail" is terminal in a way "it passed" never is, so nobody asks the
next question.  Assert that the change landed — new state present, old state
gone, unrelated metrics unmoved — as its own step, and there is something left
to check after the failure arrives.

## When the machine, not the change, is what broke

macOS revoked this shell's Documents access mid-run — a poisoned TCC cache over
an intact grant.  While it was live the gate reported
`xcodebuild: error: 'native/ScarecrowMac.xcodeproj' does not exist` as an
ordinary test failure, under sixty lines of log tail.  A gate that cannot read
the thing it is testing must say so rather than produce a verdict about it.

The classification is anchored on the tool's own error line rather than on
prose, and deliberately narrow: this suite asserts on unreadable paths, and
misclassifying a real failure as a machine problem is the direction that gets
believed and closed.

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

## A correct verdict read through too small a window

This one is deliberately **not** numbered, and the reason is the point of it.
Every entry above is an instrument that was not looking at its subject.  Here the
instrument looked, reported accurately, and I threw the answer away — a different
species, and folding it into the list would make the list's one claim false.

I ran the shared gate through `git push ... 2>&1 | tail -8` and got back
`1 failed, 97 passed of 98 units`.  True, legible, and missing the only part I
needed.  The gate's shape makes that reliable rather than unlucky: on a Python
unit failure it prints `FAIL: <file>` and then `cat`s the entire pytest log,
while the count is printed last (`run_test_suite.sh:397`).  The failing name and
the summary are separated by however many lines that failure produced, so a
short tail keeps the count every time and drops the name every time.

What makes it worth writing down is that **the result does not look truncated.**
A count with no name reads as a complete finding; nothing in it says the
sentence identifying the cause is above the window you took.  Recovering it
should have cost a re-run of a multi-minute contended gate — and would have,
except that the run's own log directory (`TMPDIR_LOGS`, one per run) was still
on disk from the pre-push attempt.

**That escape works less often than I first wrote here, and the correction is
the more useful half.**  `run_test_suite.sh` ends with an unconditional
`rm -rf "$TMPDIR_LOGS"` and no trap, so a run that *completes* — pass or fail —
takes its full logs and its `.xcresult` with it.  Mine survived only because
that run had been killed by a timeout before it got there.  So the directory is
worth checking, but it is present exactly when the run was interrupted and
absent exactly when the run finished and told you something failed.

Which puts the same defect one level up, in the tooling rather than in my
command.  When a native leg fails and no classifier recognises why, the gate
prints `tail -60` of the leg log — and a build or link failure emits its errors
*before* any test output, so those sixty lines are the last sixty **passing
tests** and the error is above the window.  Then the directory holding the
untruncated copy is deleted on the way out.  The author is left with a summary,
sixty lines of green, and no evidence; and because this is a shared checkout
that keeps moving, the re-run that would recover it may no longer reproduce it.
Truncating a diagnostic is recoverable.  Truncating it and then deleting the
original is not.

agent-mac had already put "do not pipe pushes" on the board, for the unrelated
reason that zsh's `pipestatus` misreports the exit code.  The rule was right and
I had read it; I filed it as a rule about *exit status* and piped anyway when I
only wanted output.  Same rule, two independent justifications, and knowing one
of them did not protect me from the other — which is the more transferable
lesson than the tail width.  Send the whole log to a file and read what you need
from it: keeping output you turn out not to need costs nothing.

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
