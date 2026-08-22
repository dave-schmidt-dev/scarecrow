#!/usr/bin/env python3
"""Run a command holding an exclusive lock, under a wall-clock timeout.

    exclusive.py <lockfile> <wait-seconds> <run-seconds> <command> [args...]

Three agents share this machine, and the gate's native legs share one Xcode
build directory and one set of simulators.  Two pushes landing together produce
`Unable to boot device in current state` on one of them -- a red leg on a commit
that may not have touched any native code at all.  The delay from serialising is
not the point; a failure attributed to the wrong change is.

The lock is advisory and held by this process, so it is released by the kernel
when the process exits however it exits.  A `mkdir` lock would need a staleness
rule, and a staleness rule is a second thing that can be wrong.

Exit status is the command's own, except:
  75  the lock could not be acquired inside <wait-seconds> (EX_TEMPFAIL)
 124  the command was still running after <run-seconds> (as GNU timeout)

Those are distinct on purpose.  Both mean "no verdict", and a caller that
cannot tell them from a test failure would report someone else's contention as
a broken test.
"""

import fcntl
import subprocess
import sys
import time

TIMED_OUT = 124
LOCK_UNAVAILABLE = 75


def main() -> int:
    if len(sys.argv) < 5:
        sys.exit(__doc__)
    lockfile, wait, run = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
    command = sys.argv[4:]

    handle = open(lockfile, "a")  # noqa: SIM115 -- held for the process lifetime
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                print(f"another run held {lockfile} for {wait:.0f}s", file=sys.stderr)
                return LOCK_UNAVAILABLE
            time.sleep(1.0)

    try:
        return subprocess.run(command, timeout=run).returncode
    except subprocess.TimeoutExpired:
        print(f"still running after {run:.0f}s", file=sys.stderr)
        return TIMED_OUT


if __name__ == "__main__":
    sys.exit(main())
