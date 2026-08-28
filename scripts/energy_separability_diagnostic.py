#!/usr/bin/env python3
"""Retired diagnostic entry point.

The former report depended on private capture material that is no longer
part of this repository. Synthetic fixtures are intentionally not used to
claim energy separability or production AEC efficacy.
"""

from __future__ import annotations


def main() -> None:
    """Explain why the retired diagnostic cannot be run from this checkout."""
    raise SystemExit(
        "energy separability diagnostic retired: obtain a separately "
        "approved privacy-reviewed corpus before measuring efficacy"
    )


if __name__ == "__main__":
    main()
