#!/usr/bin/env bash
# Counting helpers for the gate's native (XCTest) leg.
#
# These live in their own sourceable file for one reason: the gate cannot be
# run from a test, so anything written inline in it can only ever be checked by
# asserting that a string appears in the script -- which proves the text exists,
# not that it counts correctly. As functions they can be called against a
# fixture log and a fixture source tree, and a wrong count can be observed
# rather than reasoned about.
#
# Source, do not execute:  . scripts/native_case_counts.sh

# How many XCTest cases the sources under $1 declare.
#
# A method is an XCTest case iff it takes no arguments and its name begins with
# `test`, so the empty parens are part of the pattern -- without them a
# `testHelper(for:)` would be counted as a case that never runs, and the gate
# would fail every time for a reason that isn't real.
#
# Not anchored to the start of the line: `@MainActor func testX()` and
# `override func testX()` are both legal declarations, and an anchored pattern
# would report them as absent -- concluding from a search's silence that the
# pattern could not have broken.
native_declared_cases() {
  grep -rhoE 'func[[:space:]]+test[A-Za-z0-9_]*\(\)' \
    --include='*.swift' "$1" 2> /dev/null | wc -l | tr -d '[:space:]'
}

# How many cases the run in log $1 actually dispatched.
#
# Deliberately outcome-agnostic. Every per-case line xcodebuild emits begins
# `Test case '...'` whatever the verdict, and this is only ever consulted after
# xcodebuild has already exited 0, so nothing here failed. Matching only
# ` passed` would have meant guessing the vocabulary for outcomes this project
# has not yet produced -- and a skipped case that the counter silently treats
# as absent is the exact failure this check exists to catch.
native_ran_cases() {
  # grep -c prints nothing at all when the file is missing, so the substitution
  # has to supply the zero -- an empty string here reaches the gate's numeric
  # comparison as a syntax error rather than as "no cases ran".
  local count
  count=$(grep -cE "^Test case '" "$1" 2> /dev/null | tr -d '[:space:]')
  echo "${count:-0}"
}

# 1 if the sources under $1 use swift-testing's @Test macro, else 0.
#
# Neither counter above can see swift-testing: it declares cases with a macro
# rather than a `test` prefix, and reports them in a format `native_ran_cases`
# does not match. Both counts would stay consistent while the new cases went
# unmeasured, so the gate refuses instead of passing something it cannot count.
native_uses_swift_testing() {
  # The trailing class matters: without it this matches @TestScoped and any
  # future macro sharing the prefix, and this branch is a hard push-blocker --
  # a false positive here stops someone's work over a name that merely looks
  # like the thing. `@Test` may be followed by a space, a `(`, or end of line.
  if grep -rqE '^[[:space:]]*@Test([^A-Za-z0-9_]|$)' --include='*.swift' "$1" 2> /dev/null; then
    echo 1
  else
    echo 0
  fi
}
