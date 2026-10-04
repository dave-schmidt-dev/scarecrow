"""CLI commands for listing, showing, and pruning the voice library."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow import config as _cfg
from scarecrow.speaker_library import (
    AmbiguousNameError,
    SpeakerLibrary,
)
from scarecrow.speaker_library.persistence import LibraryUnavailableError

from .usage import _USAGE

# ---------------------------------------------------------------------------
# _cmd_list
# ---------------------------------------------------------------------------

_RULE = "─" * 38


def _cmd_list(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers list``.

    Prints a human-readable table of all speakers and sample counts, or the
    raw ``library.stats()`` dict as JSON when ``--json`` is passed.

    Args:
        argv: Arguments after ``list``.

    Returns:
        Exit code (0 = success, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    as_json = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            as_json = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        i += 1

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)
    if not library.available:
        print(
            f"  Library unavailable/read-only: {library.unavailable_reason}",
            file=sys.stderr,
        )
        return 1
    stats = library.stats()

    if as_json:
        print(json.dumps(stats, indent=2))
        return 0

    if stats["total_speakers"] == 0:
        print("  (no speakers in library yet)")
        return 0

    model_ok = library.model_matches()
    model_match_str = "yes" if model_ok else "NO — rebuild recommended"

    print()
    print("  Voice fingerprint library")
    print("  " + _RULE)
    print(f"  Path: {library_path}")
    print(
        f"  Embedding model: {stats['embedding_model']}"
        f"  (matches current: {model_match_str})"
    )
    t = stats["thresholds"]
    print(f"  Thresholds: T_high={t['T_high']:.2f}  T_low={t['T_low']:.2f}")
    n = stats["total_speakers"]
    print(f"  Speakers ({n}):")
    for name, count in sorted(
        stats["samples_per_speaker"].items(), key=lambda kv: -kv[1]
    ):
        if library.schema_version == 2:
            display = stats["identities"][name]["name"]
            print(f"    {name}  {display}: {count} samples")
            continue
        print(f"    {name:<16}{count} sample{'s' if count != 1 else ''}")
    print()
    return 0


# ---------------------------------------------------------------------------
# _cmd_show
# ---------------------------------------------------------------------------


def _cmd_show(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers show <name>``.

    Lists per-sample metadata for the named speaker.  With ``--json``, prints
    the raw sample list (sample_id + meta dicts) as JSON.

    Args:
        argv: Arguments after ``show``.

    Returns:
        Exit code (0 = success, 1 = name not found, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    as_json = False
    name: str | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            as_json = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        else:
            if name is None:
                name = arg
            else:
                print(f"Unexpected positional argument: {arg!r}", file=sys.stderr)
                return 2
        i += 1

    if name is None:
        print("usage: scarecrow speakers show <name> [options]", file=sys.stderr)
        return 2

    library_path = SpeakerLibrary.default_path(recordings_dir)

    library = SpeakerLibrary.load(library_path)
    if not library.available:
        print(
            f"  Library unavailable/read-only: {library.unavailable_reason}",
            file=sys.stderr,
        )
        return 1
    try:
        key = library.resolve_identity(name) if library.schema_version == 2 else name
    except AmbiguousNameError:
        print(f"  Ambiguous name {name!r}; use an identity ID.", file=sys.stderr)
        return 1
    except KeyError:
        key = name
    samples = library._speakers.get(key)

    if not samples:
        print(f"  No samples for {name!r} in the library.")
        return 1

    if as_json:
        print(json.dumps(samples, indent=2))
        return 0

    n = len(samples)
    print()
    print(f"  {name} — {n} sample{'s' if n != 1 else ''}")
    print("  " + _RULE)
    for idx, sample in enumerate(samples, 1):
        sid = sample.get("sample_id", "?")
        meta = sample.get("meta", {})
        session = meta.get("session", "?")
        date_str = meta.get("date", "?")
        dur = meta.get("duration_s")
        dur_str = f"{dur:.1f}s" if dur is not None else "?"
        sim = meta.get("similarity_at_admission")
        sim_str = f"{sim:.2f}" if sim is not None else "n/a"
        print(
            f"  [{idx}] sample_id={sid[:8]}..."
            f"  session={session}"
            f"  date={date_str}"
            f"  duration={dur_str}"
            f"  sim_at_admission={sim_str}"
        )
    print()
    return 0


# ---------------------------------------------------------------------------
# _cmd_prune
# ---------------------------------------------------------------------------


def _cmd_prune(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers prune <name>``.

    Without ``--sample``: removes all samples for the named speaker after
    confirmation (bypassed with ``--yes``).

    With ``--sample SAMPLE_ID``: removes only that specific sample.

    Args:
        argv: Arguments after ``prune``.

    Returns:
        Exit code (0 = success, 1 = not found / error, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    yes = False
    sample_id: str | None = None
    name: str | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--yes":
            yes = True
        elif arg == "--sample":
            i += 1
            if i >= len(argv):
                print("--sample requires a sample ID argument", file=sys.stderr)
                return 2
            sample_id = argv[i]
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        else:
            if name is None:
                name = arg
            else:
                print(f"Unexpected positional argument: {arg!r}", file=sys.stderr)
                return 2
        i += 1

    if name is None:
        print("usage: scarecrow speakers prune <name> [options]", file=sys.stderr)
        return 2

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)
    if not library.available:
        print(
            f"  Library unavailable/read-only: {library.unavailable_reason}",
            file=sys.stderr,
        )
        return 1

    try:
        key = library.resolve_identity(name) if library.schema_version == 2 else name
    except AmbiguousNameError:
        print(f"  Ambiguous name {name!r}; use an identity ID.", file=sys.stderr)
        return 1
    except KeyError:
        key = name
    existing_samples = library._speakers.get(key, [])
    # Resolve once before any prompt; commit uses the stable ID after a rename.
    name = key

    if not existing_samples:
        print(f"  No samples for {name!r} in the library.")
        return 1

    if sample_id is not None:
        # Per-sample eviction.
        sample_ids_present = {s["sample_id"] for s in existing_samples}
        if sample_id not in sample_ids_present:
            print(f"  Sample {sample_id} not found for {name!r}.")
            return 1

        if not yes:
            try:
                ans = (
                    input(f"  Remove sample {sample_id[:8]}... for {name!r}? [y/N]: ")
                    .strip()
                    .lower()
                )
            except EOFError:
                # No stdin (non-interactive / piped) → default-deny for a
                # destructive prune rather than raising.
                ans = "n"
            except KeyboardInterrupt:
                # Ctrl-C at the confirmation prompt → treat as decline.
                # Newline keeps the terminal output tidy since the shell
                # printed "^C" mid-line.
                print()
                ans = "n"
            if ans != "y":
                print("  Cancelled.")
                return 0

        try:
            evicted = library.commit(lambda fresh: fresh.evict(name, sample_id))
        except LibraryUnavailableError as exc:
            print(f"  Library unavailable/read-only: {exc}", file=sys.stderr)
            return 1
        if not evicted:
            print(f"  Sample {sample_id} not found for {name!r}.")
            return 1
        print(f"  Removed sample {sample_id[:8]}... for {name!r}.")
    else:
        # Prune all samples.
        n_samples = len(existing_samples)
        if not yes:
            try:
                ans = (
                    input(
                        f"  Remove all {n_samples} "
                        f"sample{'s' if n_samples != 1 else ''}"
                        f" for {name!r}? [y/N]: "
                    )
                    .strip()
                    .lower()
                )
            except EOFError:
                # No stdin (non-interactive / piped) → default-deny for a
                # destructive prune rather than raising.
                ans = "n"
            except KeyboardInterrupt:
                # Ctrl-C at the confirmation prompt → treat as decline.
                # Newline keeps the terminal output tidy since the shell
                # printed "^C" mid-line.
                print()
                ans = "n"
            if ans != "y":
                print("  Cancelled.")
                return 0

        try:
            removed = library.commit(lambda fresh: fresh.prune(name))
        except LibraryUnavailableError as exc:
            print(f"  Library unavailable/read-only: {exc}", file=sys.stderr)
            return 1
        print(f"  Removed {removed} sample{'s' if removed != 1 else ''} for {name!r}.")

    return 0
