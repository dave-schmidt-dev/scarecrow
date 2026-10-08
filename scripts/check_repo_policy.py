#!/usr/bin/env python3
"""Repository policy checks used by git hooks."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REQUIRED_DOCS = ("README.md", "INVARIANTS.md")
CODE_PREFIXES = ("scarecrow/", "tests/", "scripts/")
CODE_SUFFIXES = (".py", ".tcss", ".toml", ".yaml", ".yml", ".json", ".md")
_TRANSCRIBER_PATH = Path("scarecrow/transcriber.py")
_LAUNCHER_PATH = Path("scripts/launch.sh")
_ITERM_PROFILE_PATH = Path("examples/scarecrow-iterm-profile.json")


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _staged_files() -> list[str]:
    output = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR")
    return [line.strip() for line in output.splitlines() if line.strip()]


def _is_code_change(path: str) -> bool:
    if path in REQUIRED_DOCS:
        return False
    return path.startswith(CODE_PREFIXES) or path.endswith(CODE_SUFFIXES)


def check_required_docs() -> list[str]:
    failures: list[str] = []
    for doc in REQUIRED_DOCS:
        if not (REPO_ROOT / doc).exists():
            failures.append(f"Missing required project doc: {doc}")
    return failures


def check_history_updated(staged_files: list[str]) -> list[str]:
    # HISTORY.md is intentionally gitignored and local-only.  Public clones
    # must be policy-valid without requiring that audit log to exist.
    return []


def _check_bug_sections(sections: list[str]) -> list[str]:
    """Validate a list of raw bug section bodies (text after the heading marker)."""
    failures: list[str] = []
    for raw in sections:
        title, _, body = raw.partition("\n")
        # Only squashed bugs require a regression test reference.
        # Won't-fix bugs are exempt — they have no fix to regress.
        if "- Status: squashed" not in body:
            continue
        match = re.search(r"(?mi)^- Regression test:\s*(.+)$", body)
        if match is None:
            failures.append(f"{title.strip()}: missing regression test entry.")
            continue
        value = match.group(1).strip().lower()
        # A valid reference must contain a test path (tests/) or test node (::).
        # Everything else — plain English, script commands, "n/a", "none",
        # "pending", "manual", "not a formal test" — is rejected.
        has_test_ref = "::" in value or "tests/" in value
        if not has_test_ref:
            failures.append(
                f"{title.strip()}: squashed bug must name a regression test."
            )
    return failures


def check_bugs_regression_refs() -> list[str]:
    failures: list[str] = []

    # Backward compat: scan BUGS.md if it still exists (during migration).
    bugs_path = REPO_ROOT / "BUGS.md"
    if bugs_path.exists():
        text = bugs_path.read_text(encoding="utf-8")
        sections = re.split(r"(?m)^## ", text)
        failures.extend(_check_bug_sections(sections[1:]))

    # Also scan HISTORY.md for bug entries.  In HISTORY.md bugs are nested
    # under date headings, so they use h3 (### [BUG-) instead of h2.
    history_path = REPO_ROOT / "HISTORY.md"
    if history_path.exists():
        text = history_path.read_text(encoding="utf-8")
        sections = re.split(r"(?m)^### ", text)
        bug_sections = [s for s in sections[1:] if s.startswith("[BUG-")]
        failures.extend(_check_bug_sections(bug_sections))

    return failures


def _is_speech_stack_client_import(node: ast.AST) -> bool:
    """Return whether *node* is the required speech-stack client import."""
    return (
        isinstance(node, ast.ImportFrom)
        and node.module == "speech_stack"
        and any(alias.name == "client" for alias in node.names)
    )


def _is_unaliased_speech_stack_client_import(node: ast.AST) -> bool:
    """Return whether *node* imports the required client under its real name."""
    return (
        isinstance(node, ast.ImportFrom)
        and node.module == "speech_stack"
        and any(alias.name == "client" and alias.asname is None for alias in node.names)
    )


def _check_unconditional_client_import(source: str) -> list[str]:
    """Ensure the client import is top-level, not hidden by a try block."""
    try:
        module = ast.parse(source)
    except SyntaxError:
        return ["Production STT seam must remain valid Python source."]

    failures: list[str] = []
    if not any(_is_unaliased_speech_stack_client_import(node) for node in module.body):
        failures.append(
            "Production STT seam must import speech_stack.client unconditionally."
        )
    if any(
        _is_speech_stack_client_import(node)
        and not _is_unaliased_speech_stack_client_import(node)
        for node in ast.walk(module)
    ):
        failures.append("Production STT seam must not alias speech_stack.client.")
    if any(
        isinstance(node, ast.Try)
        and any(_is_speech_stack_client_import(child) for child in ast.walk(node))
        for node in ast.walk(module)
    ):
        failures.append(
            "Production STT seam must not guard the speech-stack client import."
        )
    return failures


def _daemon_client_call_count(source: str) -> int:
    """Count real ``client.stt_pcm`` calls, excluding comments and strings."""
    try:
        module = ast.parse(source)
    except SyntaxError:
        return 0
    return sum(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "stt_pcm"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "client"
        for node in ast.walk(module)
    )


def _has_nullable_client_assignment(source: str) -> bool:
    """Return whether production code assigns ``None`` to ``client``."""
    try:
        module = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(module):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and node.value.value is None
            and any(
                isinstance(target, ast.Name) and target.id == "client"
                for target in node.targets
            )
        ):
            return True
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "client"
            and isinstance(node.value, ast.Constant)
            and node.value.value is None
        ):
            return True
    return False


def _executable_shell_lines(source: str) -> list[str]:
    """Return non-empty shell lines after removing full-line comments."""
    return [
        line.strip()
        for line in source.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _profile_command(source: str) -> str | None:
    """Read the Scarecrow dynamic profile command from valid profile JSON."""
    try:
        document = json.loads(source)
    except json.JSONDecodeError:
        return None
    profiles = document.get("Profiles") if isinstance(document, dict) else None
    if not isinstance(profiles, list):
        return None
    for profile in profiles:
        if isinstance(profile, dict) and profile.get("Name") == "Scarecrow":
            command = profile.get("Command")
            return command if isinstance(command, str) else None
    return None


def check_daemon_launch_contract() -> list[str]:
    """Reject accidental restoration of alternate STT or launch routes."""
    failures: list[str] = []
    transcriber_path = REPO_ROOT / _TRANSCRIBER_PATH
    launcher_path = REPO_ROOT / _LAUNCHER_PATH
    profile_path = REPO_ROOT / _ITERM_PROFILE_PATH

    if not transcriber_path.exists():
        return [f"Missing production STT seam: {_TRANSCRIBER_PATH}"]
    transcriber = transcriber_path.read_text(encoding="utf-8")
    failures.extend(_check_unconditional_client_import(transcriber))
    if _has_nullable_client_assignment(transcriber):
        failures.append(
            "Production STT seam must not use a nullable speech-stack client."
        )
    if "SCARECROW_STT_BACKEND" in transcriber:
        failures.append(
            "Production STT seam must not restore SCARECROW_STT_BACKEND selection."
        )
    if _daemon_client_call_count(transcriber) != 2:
        failures.append(
            "Production STT seam must have exactly one transcription route "
            "plus one warm probe."
        )
    if re.search(
        r"\b(?:parakeet_mlx|mlx_audio|load_model|get_parakeet_model)\b", transcriber
    ):
        failures.append(
            "Production STT seam must not select an in-process Parakeet model."
        )

    if not launcher_path.exists():
        failures.append(f"Missing Scarecrow launcher: {_LAUNCHER_PATH}")
    else:
        launcher = launcher_path.read_text(encoding="utf-8")
        executable_lines = _executable_shell_lines(launcher)
        if 'SCRIPT_DIR="${0:A:h}"' not in executable_lines or (
            'REPO_ROOT="${SCRIPT_DIR:h}"' not in executable_lines
        ):
            failures.append(
                "Scarecrow launcher must derive REPO_ROOT from its own script location."
            )
        if not any(
            re.fullmatch(
                r'exec "\$REPO_ROOT/\.venv/bin/python" -m scarecrow(?: "\$@")?',
                line,
            )
            for line in executable_lines
        ):
            failures.append(
                "Scarecrow launcher must exec the repository .venv Python "
                "module entry point."
            )

    if not profile_path.exists():
        failures.append(f"Missing iTerm profile: {_ITERM_PROFILE_PATH}")
    else:
        command = _profile_command(profile_path.read_text(encoding="utf-8"))
        if command is None:
            failures.append(
                "Scarecrow iTerm profile must contain a valid Command field."
            )
        else:
            if not re.search(
                r"(?:^|&&\s*)scripts/launch\.sh\s+--help;\s*rc=\$\?", command
            ):
                failures.append(
                    "Scarecrow iTerm profile must invoke scripts/launch.sh --help "
                    "for maintenance with its exit-status capture."
                )
            if ".venv/bin/scarecrow" in command or re.search(
                r"(?:^|[^\w.-])python\s+-m\s+scarecrow\b", command
            ):
                failures.append(
                    "Scarecrow iTerm profile must not bypass scripts/launch.sh "
                    "with a direct Python entry point."
                )
    return failures


def check_file_sizes() -> list[str]:
    """Check staged source sizes and forward advisory warnings unchanged."""
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_file_size.py"), "--staged"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.returncode:
        lines = [line for line in result.stderr.splitlines() if line]
        return lines or [f"file-size check exited {result.returncode}"]
    return []


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--staged-only",
        action="store_true",
        help="Use staged files to decide whether HISTORY.md must be updated.",
    )
    args = parser.parse_args()

    failures: list[str] = []
    staged_files = _staged_files() if args.staged_only else []

    failures.extend(check_required_docs())
    failures.extend(check_bugs_regression_refs())
    failures.extend(check_daemon_launch_contract())
    if args.staged_only:
        failures.extend(check_history_updated(staged_files))
        failures.extend(check_file_sizes())

    if failures:
        for failure in failures:
            print(f"policy: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
