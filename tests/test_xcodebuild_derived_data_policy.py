"""Every ``xcodebuild`` invocation under ``scripts/`` must place its build
directories inside the tree it builds.

Xcode keys its shared ``~/Library/Developer/Xcode/DerivedData`` directory on the
project's absolute path.  An invocation that leaves the build directories at
their defaults therefore mints a fresh, permanent ~130 MB entry for every
distinct tree it is ever run from -- mutation harnesses, worktrees and agent
scratchpad copies included -- and nothing ever collects them, because the tree
they name is gone.  Eighty-six such entries holding 11 GiB were swept from this
machine on 2026-09-04.  Redirected, the same copied-tree build leaves a 24 KB
log stub.

Two spellings satisfy the rule, because xcodebuild accepts only one of them per
invocation:

``-derivedDataPath``
    One flag for all of it, but xcodebuild rejects it unless ``-scheme``,
    ``-testProductsPath`` or ``-xctestrun`` is also given.  The gate in
    ``scripts/native_mvp_gate.py`` passes ``-scheme``, so it uses this.

``OBJROOT`` + ``SYMROOT``
    Build settings, accepted on any invocation.  The deployment wrapper in
    ``scripts/build_install_mac_app.sh`` is a ``-target`` build of an app with
    no scheme, so this is its only option.

The check is static: it reads the scripts and never shells out to ``xcodebuild``,
so it costs nothing and runs anywhere.
"""

from __future__ import annotations

import ast
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"

DERIVED_DATA_FLAG = "-derivedDataPath"
BUILD_ROOT_SETTINGS = ("OBJROOT=", "SYMROOT=")

#: Directories under ``scripts/`` that hold no scripts of ours.
SKIP_DIRECTORIES = {"__pycache__", "fixtures"}


def _is_assignment(token: str) -> bool:
    """True for ``NAME=value``, which is a shell assignment or an env prefix."""
    name, separator, _ = token.partition("=")
    return bool(separator) and name.isidentifier()


def _names_xcodebuild(token: str) -> bool:
    """True when a command-position token resolves to xcodebuild.

    Matches the bare command and the indirections this repository uses for it,
    such as ``"$xcodebuild_command"``, without matching a token that merely
    mentions the word inside a larger string.
    """
    bare = token.strip("\"'").strip("${}").rstrip("}")
    bare = bare.split(":-")[-1].strip("}")
    return (
        bare == "xcodebuild"
        or bare.endswith("xcodebuild")
        or bare.endswith("xcodebuild_command")
    )


def shell_invocations(text: str) -> list[list[str]]:
    """Return the token list of every xcodebuild command in a shell script.

    Backslash continuations are joined first, because the invocation and its
    flags are written across several lines.  Comment lines are dropped, so a
    script that only mentions xcodebuild in prose is not a finding.
    """
    joined: list[str] = []
    buffer = ""
    for raw in text.splitlines():
        line = buffer + raw.rstrip()
        if line.endswith("\\"):
            buffer = line[:-1] + " "
            continue
        buffer = ""
        joined.append(line)
    if buffer:
        joined.append(buffer)

    invocations: list[list[str]] = []
    for line in joined:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            tokens = shlex.split(stripped, posix=False)
        except ValueError:
            tokens = stripped.split()
        while tokens and _is_assignment(tokens[0]):
            tokens = tokens[1:]
        if tokens and _names_xcodebuild(tokens[0]):
            invocations.append(tokens)
    return invocations


def python_invocations(text: str) -> list[list[str]]:
    """Return the elements of every ``["xcodebuild", ...]`` literal in a module.

    Parsed rather than grepped so that a command split across lines, or one
    carrying non-literal elements such as ``str(PROJECT)``, is still recognised
    as a single invocation.
    """
    invocations: list[list[str]] = []
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
            continue
        first = node.elts[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        if not _names_xcodebuild(first.value):
            continue
        invocations.append(
            [
                element.value
                for element in node.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            ]
        )
    return invocations


def _script_files(suffix: str) -> list[Path]:
    return sorted(
        path
        for path in SCRIPTS.rglob(f"*{suffix}")
        if not set(path.relative_to(SCRIPTS).parts) & SKIP_DIRECTORIES
    )


def _all_invocations() -> dict[Path, list[list[str]]]:
    found: dict[Path, list[list[str]]] = {}
    for path in _script_files(".sh"):
        calls = shell_invocations(path.read_text(encoding="utf-8"))
        if calls:
            found[path] = calls
    for path in _script_files(".py"):
        calls = python_invocations(path.read_text(encoding="utf-8"))
        if calls:
            found[path] = calls
    return found


def redirects_its_build_directories(tokens: list[str]) -> bool:
    """True when an invocation keeps its build directories out of the default."""
    bare = [token.strip("\"'") for token in tokens]
    if DERIVED_DATA_FLAG in bare:
        return True
    return all(
        any(token.startswith(setting) for token in bare)
        for setting in BUILD_ROOT_SETTINGS
    )


def test_every_scripted_xcodebuild_redirects_its_build_directories() -> None:
    """The guard itself: no invocation may fall back to shared DerivedData."""
    offenders = [
        (path.relative_to(ROOT).as_posix(), tokens)
        for path, calls in _all_invocations().items()
        for tokens in calls
        if not redirects_its_build_directories(tokens)
    ]
    assert not offenders, (
        f"xcodebuild invocations that do not redirect their build directories: "
        f"{offenders}. Pass {DERIVED_DATA_FLAG} where the invocation has a "
        f"-scheme, otherwise {' and '.join(BUILD_ROOT_SETTINGS)}, pointing "
        "inside the tree being built so they are removed when it is."
    )


def test_the_scan_still_sees_the_known_invocations() -> None:
    """A silently blind extractor would make the guard above pass on anything."""
    found = {
        path.relative_to(ROOT).as_posix(): calls
        for path, calls in _all_invocations().items()
    }
    assert "scripts/build_install_mac_app.sh" in found
    assert "scripts/native_mvp_gate.py" in found
    assert len(found["scripts/native_mvp_gate.py"]) >= 2, (
        "the gate runs a project preflight and at least one test invocation"
    )
    assert sum(len(calls) for calls in found.values()) >= 3


def test_the_scan_catches_an_invocation_that_drops_the_flag() -> None:
    """Proves the guard fails when the flag is removed, without editing a script."""
    shell = shell_invocations(
        "#!/usr/bin/env bash\n"
        "# xcodebuild is mentioned here and must not count\n"
        'xcodebuild_command="${SCARECROW_XCODEBUILD:-xcodebuild}"\n'
        'for dependency in "$xcodebuild_command"; do :; done\n'
        '"$xcodebuild_command" build \\\n'
        "  -project native/ScarecrowMVP.xcodeproj\n"
    )
    assert len(shell) == 1, shell
    assert not redirects_its_build_directories(shell[0])

    python = python_invocations(
        'run(["xcodebuild", "test", "-project", str(PROJECT)])\n'
    )
    assert len(python) == 1, python
    assert not redirects_its_build_directories(python[0])

    # Half the pair is not enough: SYMROOT alone still files the intermediates
    # under the shared directory.
    assert not redirects_its_build_directories(
        shell_invocations('xcodebuild build "SYMROOT=$root/Products"\n')[0]
    )


def test_the_scan_accepts_an_invocation_that_keeps_the_flag() -> None:
    """The complement, so the guard cannot pass by finding nothing at all."""
    shell = shell_invocations(
        '"$xcodebuild_command" build \\\n'
        '  "OBJROOT=$candidate_root/BuildRoot/Intermediates" \\\n'
        '  "SYMROOT=$candidate_root/BuildRoot/Products"\n'
    )
    assert shell and redirects_its_build_directories(shell[0])

    python = python_invocations(
        'run(["xcodebuild", "-list", "-derivedDataPath", derived_data])\n'
    )
    assert python and redirects_its_build_directories(python[0])
