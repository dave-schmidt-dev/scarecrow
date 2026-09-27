"""Runs ``python -m scarecrow.native_bridge``: the source's __main__ guard, verbatim."""

from scarecrow.native_bridge import main

if __name__ == "__main__":  # pragma: no cover - exercised by launcher
    raise SystemExit(main())
