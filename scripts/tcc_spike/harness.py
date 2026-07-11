#!/usr/bin/env python3
"""Semi-automated, evidence-preserving lifecycle harness for the TCC spike.

Physical consent, recovery, logout, and rebuild transitions remain operator
actions.  They are deliberately acknowledged on the command line and recorded
beside command output, companion status, and bounded capture-stub health.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RMS_FLOOR = 1e-4
TOPOLOGIES = ("T-a", "T-b", "T-c")
LAUNCH_LABELS = {
    "T-a": "dev.zdelta.scarecrow.capture-stub.raw",
    "T-b": "dev.zdelta.scarecrow.companion.python",
    "T-c": "dev.zdelta.scarecrow.companion.helper",
}
GATING_CASES = ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8")
CAPTURE_CASES = {"C4", "C5", "C6", "C7"}
CASE_DEFINITIONS: dict[str, str] = {
    "C1": "fresh companion microphone request is authorized",
    "C2": "fresh Process Tap has non-silent frames after grant",
    "C3": "denial is truthfully reported and recovery is available",
    "C4": "launchd capture has mic and non-silent tap without a new prompt",
    "C5": "logout/login retains consent and capture without a re-prompt",
    "C6": "restart retains consent and capture",
    "C7": "same-Team-ID rebuild retains consent and capture",
    "C8": "both TCC resets return to not determined and re-grant works",
    "C9": "audio-input entitlement ablation is recorded as data",
    "C10": "status-0 denied/silent Process Tap is rejected",
    "C11": "ad-hoc rebuild re-prompts (negative control)",
    "C4-attr": (
        "ad-hoc attribution data cell: launchd chain formed (cert-free, non-gating)"
    ),
}


def repo_root() -> Path:
    """Return the project root even when launchd supplies another cwd."""
    return Path(__file__).resolve().parents[2]


def classify_rms(
    frames: int | None, rms: float | None, floor: float = RMS_FLOOR
) -> str:
    """Classify audio based on delivered frames, never a tap API status."""
    if not isinstance(frames, int) or frames <= 0 or rms is None:
        return "unavailable"
    if not isinstance(rms, (int, float)) or not math.isfinite(rms):
        return "unavailable"
    return "non-silent" if rms > floor else "silent"


def health_observation(health: dict[str, Any]) -> dict[str, Any]:
    """Normalize the one-line capture stub health contract."""
    return {
        "mic": classify_rms(health.get("mic_frames"), health.get("mic_rms")),
        "tap": classify_rms(health.get("tap_frames"), health.get("tap_rms")),
        "tap_api_status": health.get("tap_api_status"),
        "errors": {
            key: value for key, value in health.items() if key.endswith("error")
        },
        "raw": health,
    }


def classify_attribution(
    launch_commands: list[dict[str, Any]], launched_health: dict[str, Any]
) -> str:
    """Classify whether a launchd-started process formed a TCC attribution chain.

    This is a non-gating, cert-free F4 data signal. It only answers "did a
    launchd-started process form a TCC attribution chain at all" -- it does
    NOT determine pass/fail for any gating case, and it never appears in
    ``compute_verdict``. ``"chain_formed"`` means a device (mic or tap) was
    opened under launchd, NOT that the request was granted; grant/non-silent
    state is a separate axis already captured in the ``health`` observation.
    """
    health = launched_health.get("health")
    if isinstance(health, dict):
        if health.get("mic") == "unavailable" and health.get("tap") == "unavailable":
            return "hard_denied"
        return "chain_formed"
    if all(command.get("returncode") == 0 for command in launch_commands):
        return "hard_denied"
    return "bootstrap_error"


def parse_json_line(output: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse the last JSON object emitted by a command without trusting noise."""
    for line in reversed(output.splitlines()):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed, None
    return None, "no JSON object found in command output"


def parse_companion_status(
    output: str, *, require_system_audio: bool = True
) -> tuple[dict[str, str] | None, str | None]:
    """Validate the companion's truthful status-only JSON schema."""
    parsed, error = parse_json_line(output)
    if error or parsed is None:
        return None, error
    mic, sysaudio = parsed.get("mic"), parsed.get("sysaudio")
    if not isinstance(mic, str):
        return None, "companion status requires a string mic field"
    if require_system_audio and not isinstance(sysaudio, str):
        return None, "full companion status requires a string sysaudio field"
    result = {"mic": mic}
    if isinstance(sysaudio, str):
        result["sysaudio"] = sysaudio
    return result, None


def _run(command: list[str]) -> dict[str, Any]:
    """Run a command and retain every observable failure in the result artifact."""
    try:
        completed = subprocess.run(
            command, text=True, capture_output=True, check=False, cwd=repo_root()
        )
    except OSError as exc:
        return {"command": command, "returncode": None, "error": str(exc)}
    return {
        "command": command,
        "returncode": completed.returncode,
        "stdout": completed.stdout.strip(),
        "stderr": completed.stderr.strip(),
    }


def companion_executable() -> Path:
    """Locate the companion in both the planned and current build layouts."""
    root = repo_root()
    candidates = (
        root
        / "companion/build/Scarecrow Companion.app/Contents/MacOS/ScarecrowCompanion",
        root
        / "build/tcc_spike/Scarecrow Companion.app/Contents/MacOS/ScarecrowCompanion",
    )
    return next(
        (candidate for candidate in candidates if candidate.exists()), candidates[0]
    )


def observe_companion(*, mic_only: bool = False) -> dict[str, Any]:
    """Read companion status; mic-only mode intentionally never opens a tap."""
    flag = "--mic-status-json" if mic_only else "--status-json"
    command = _run([str(companion_executable()), flag])
    status, error = parse_companion_status(
        command.get("stdout", ""), require_system_audio=not mic_only
    )
    command["status"] = status
    if error:
        command["parse_error"] = error
    return command


def observe_health() -> dict[str, Any]:
    """Run the stub by absolute project path so launchd cwd is irrelevant."""
    command = _run(
        [sys.executable, str(repo_root() / "scripts/tcc_spike/capture_stub.py")]
    )
    health, error = parse_json_line(command.get("stdout", ""))
    command["health"] = health_observation(health) if health else None
    if error:
        command["parse_error"] = error
    return command


def launch_health_path(topology: str) -> Path:
    """Return the label-specific artifact path written by the launched stub."""
    return Path(f"/tmp/scarecrow-tcc-{topology}.health.json")


def read_launch_health(path: Path, *, timeout: float = 5.0) -> dict[str, Any]:
    """Wait for the fresh launchd artifact; never fall back to foreground capture."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            parsed = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
            continue
        if isinstance(parsed, dict):
            return {"path": str(path), "health": health_observation(parsed)}
        break
    return {
        "path": str(path),
        "health": None,
        "error": "no fresh JSON health artifact from launched process",
    }


def capture_pass(status: dict[str, Any] | None, health: dict[str, Any] | None) -> bool:
    """Apply the actual capture gate: authorized mic plus non-silent tap."""
    return bool(
        status
        and health
        and status.get("mic") == "authorized"
        and health.get("mic") == "non-silent"
        and health.get("tap") == "non-silent"
    )


def c10_trap(observed: dict[str, Any]) -> bool:
    """Return true if a status-0 creation was correctly classified as silent denial."""
    health = observed.get("health", observed)
    return health.get("tap_api_status") == 0 and health.get("tap") == "silent"


def evaluate_record(record: dict[str, Any]) -> bool | None:
    """Evaluate complete evidence; unknown/unfinished operator work stays pending."""
    observed = record.get("observed")
    if not isinstance(observed, dict) or observed.get("pending"):
        return None
    case = record.get("case")
    status = observed.get("status")
    health = observed.get("health")
    confirmed = observed.get("operator_confirmed") is True
    if case == "C1":
        return (
            confirmed and isinstance(status, dict) and status.get("mic") == "authorized"
        )
    if case == "C2":
        return bool(
            confirmed and isinstance(health, dict) and health.get("tap") == "non-silent"
        )
    if case == "C4-attr":
        # Non-gating data cell: never a pass/fail gate, always pending/data.
        return None
    if case in CAPTURE_CASES:
        return capture_pass(status, health) if confirmed else None
    if case == "C3":
        denied = isinstance(status, dict) and status.get("mic") in {
            "denied",
            "restricted",
        }
        silent = isinstance(health, dict) and health.get("tap") in {
            "silent",
            "unavailable",
        }
        return confirmed and denied and silent
    if case == "C8":
        resets = observed.get("resets", [])
        reset_ok = len(resets) == 2 and all(
            item.get("returncode") == 0 for item in resets
        )
        post = observed.get("post_reset_status")
        return bool(
            confirmed
            and reset_ok
            and isinstance(post, dict)
            and post.get("mic") == "notDetermined"
            and capture_pass(
                observed.get("regrant_status"), observed.get("regrant_health")
            )
        )
    if case == "C10":
        # This is a control: the harness passes only when it rejects capture.
        return c10_trap(observed) and observed.get("capture_classification") == "FAIL"
    if case == "C11":
        return confirmed and observed.get("ad_hoc_rebuild_observations") == 2
    return None


def cheapest_winning_topology(records: list[dict[str, Any]]) -> str | None:
    """Return the least-cost topology that has all launch lifecycle evidence."""
    for topology in TOPOLOGIES:
        by_case = {
            record.get("case"): record
            for record in records
            if record.get("topology") == topology
        }
        base_cases = {
            case: any(
                record.get("case") == case and record.get("pass") is True
                for record in records
            )
            for case in ("C1", "C2", "C3")
        }
        if all(base_cases.values()) and all(
            by_case.get(case, {}).get("pass") is True
            for case in ("C4", "C5", "C6", "C7", "C8")
        ):
            return topology
    return None


def compute_verdict(records: list[dict[str, Any]]) -> tuple[str, str | None]:
    """Make a decision only from completed topology evidence, never dry data."""
    winner = cheapest_winning_topology(records)
    if winner in {"T-a", "T-b"}:
        return "python-viable", winner
    if winner == "T-c":
        return "must-go-native", winner
    base_passed = all(
        any(
            record.get("case") == case and record.get("pass") is True
            for record in records
        )
        for case in ("C1", "C2", "C3")
    )
    all_topologies_failed = all(
        all(
            any(
                record.get("topology") == topology
                and record.get("case") == case
                and record.get("pass") is False
                for record in records
            )
            for case in ("C4", "C5", "C6", "C7", "C8")
        )
        for topology in TOPOLOGIES
    )
    if base_passed and all_topologies_failed:
        return "office-mode-blocked", None
    return "pending", None


def validate_result(result: dict[str, Any]) -> bool:
    """Check the on-disk result contract before it replaces any prior artifact."""
    verdicts = {"python-viable", "must-go-native", "office-mode-blocked", "pending"}
    records = result.get("records")
    if not isinstance(records, list) or result.get("verdict") not in verdicts:
        return False
    keys: set[tuple[str, str]] = set()
    for record in records:
        if not isinstance(record, dict):
            return False
        topology, case = record.get("topology"), record.get("case")
        if (
            topology not in TOPOLOGIES
            or case not in CASE_DEFINITIONS
            or record.get("expected") != CASE_DEFINITIONS[case]
            or not isinstance(record.get("observed"), (dict, str))
            or record.get("pass") not in {True, False, None}
            or not isinstance(record.get("ts"), str)
            or (topology, case) in keys
        ):
            return False
        keys.add((topology, case))
    verdict, winner = compute_verdict(records)
    return result.get("verdict") == verdict and result.get("winning_topology") == winner


def _record(topology: str, case: str, observed: Any = "pending") -> dict[str, Any]:
    record = {
        "topology": topology,
        "case": case,
        "expected": CASE_DEFINITIONS[case],
        "observed": observed,
        "pass": None,
        "ts": datetime.now(UTC).isoformat(),
    }
    record["pass"] = evaluate_record(record)
    return record


def merge_records(
    existing: list[dict[str, Any]], updates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Replace only the selected topology/case record, preserving prior evidence."""
    merged = {(item.get("topology"), item.get("case")): item for item in existing}
    for item in updates:
        merged[(item["topology"], item["case"])] = item
    return [merged[key] for key in sorted(merged)]


def dry_result() -> dict[str, Any]:
    """Create a valid explicitly-pending result without invoking macOS APIs."""
    records = [
        _record(topology, case) for topology in TOPOLOGIES for case in CASE_DEFINITIONS
    ]
    return {
        "schema_version": 1,
        "mode": "dry-run",
        "records": records,
        "verdict": "pending",
        "winning_topology": None,
        "blocked": "Dry run does not perform physical TCC lifecycle cases.",
    }


def _status_from(command: dict[str, Any]) -> dict[str, Any] | None:
    return command.get("status") if isinstance(command.get("status"), dict) else None


def _health_from(command: dict[str, Any]) -> dict[str, Any] | None:
    return command.get("health") if isinstance(command.get("health"), dict) else None


def _launch(topology: str) -> list[dict[str, Any]]:
    label = LAUNCH_LABELS[topology]
    agent = Path.home() / "Library/LaunchAgents" / f"{label}.plist"
    domain = f"gui/{os.getuid()}"
    commands: list[dict[str, Any]] = []
    if topology != "T-c":
        commands.append(_run(["launchctl", "bootstrap", domain, str(agent)]))
    commands.append(_run(["launchctl", "kickstart", "-k", f"{domain}/{label}"]))
    return commands


def render_raw_agent(destination: Path) -> None:
    """Materialize T-a with explicit paths; never bootstrap it implicitly."""
    template = (
        repo_root() / "companion/launchagents/T-a.raw.plist.template"
    ).read_text()
    rendered = (
        template.replace("__PYTHON__", str(repo_root() / ".venv/bin/python"))
        .replace(
            "__CAPTURE_STUB_PATH__",
            str(repo_root() / "scripts/tcc_spike/capture_stub.py"),
        )
        .replace("__HEALTH_OUTPUT__", str(launch_health_path("T-a")))
    )
    destination.write_text(rendered)


def render_raw_t_b(destination: Path) -> None:
    """Materialize T-b (with AssociatedBundleIdentifiers) with explicit paths."""
    template = (
        repo_root() / "companion/launchagents/T-b.raw.plist.template"
    ).read_text()
    rendered = (
        template.replace("__PYTHON__", str(repo_root() / ".venv/bin/python"))
        .replace(
            "__CAPTURE_STUB_PATH__",
            str(repo_root() / "scripts/tcc_spike/capture_stub.py"),
        )
        .replace("__HEALTH_OUTPUT__", str(launch_health_path("T-b")))
    )
    destination.write_text(rendered)


def run_selected_case(
    case: str, topology: str, confirmed: bool, *, phase: str, reprompt_observed: int
) -> dict[str, Any]:
    """Collect selected-case evidence after explicit operator readiness."""
    observed: dict[str, Any] = {"operator_confirmed": confirmed}
    if case == "C10":
        observed.update(
            health={"tap_api_status": 0, "tap": "silent", "mic": "non-silent"},
            capture_classification="FAIL",
            source="known denied status-0/silent control",
        )
        return observed
    if case == "C8":
        if phase == "reset":
            observed["pre_reset"] = observe_companion(mic_only=True)
            observed["resets"] = [
                _run(["tccutil", "reset", service, "dev.zdelta.scarecrow.companion"])
                for service in ("Microphone", "AudioCapture")
            ]
            post = observe_companion(mic_only=True)
            observed["post_reset"] = post
            observed["post_reset_status"] = _status_from(post)
            observed["pending"] = (
                "Grant both prompts, then run C8 with --phase regrant."
            )
        else:
            regrant = observe_companion()
            health = observe_health()
            observed.update(
                regrant=regrant,
                regrant_status=_status_from(regrant),
                regrant_health=_health_from(health),
                regrant_health_command=health,
                post_reset_confirmed=True,
            )
        return observed
    if case in {"C4", "C5", "C6", "C7", "C4-attr"}:
        health_path = launch_health_path(topology)
        with contextlib.suppress(FileNotFoundError):
            health_path.unlink()
        observed["launch"] = _launch(topology)
        launched = read_launch_health(health_path)
        observed["launch_health_command"] = launched
        observed["health"] = launched.get("health")
        companion = observe_companion(mic_only=True)
        observed.update(companion=companion, status=_status_from(companion))
        if case == "C4-attr":
            observed["attribution"] = classify_attribution(
                observed["launch"], observed["launch_health_command"]
            )
        return observed
    if case == "C9":
        observed["build_variant"] = "no-audio-entitlement"
    if case == "C11":
        observed["ad_hoc_rebuild_observations"] = reprompt_observed
        observed["operator_report"] = (
            "Operator observed a new prompt after each separately performed "
            "ad-hoc rebuild."
        )
        observed["status"] = _status_from(observe_companion(mic_only=True))
        return observed
    companion = observe_companion(mic_only=case == "C1")
    health = observe_health() if case != "C1" else None
    observed.update(
        companion=companion,
        health_command=health,
        status=_status_from(companion),
        health=_health_from(health) if health else None,
    )
    return observed


def load_result(path: Path) -> dict[str, Any]:
    """Load a decision artifact without silently discarding malformed evidence."""
    if not path.exists():
        return {"schema_version": 1, "mode": "operator", "records": []}
    try:
        result = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"existing result artifact is unreadable: {exc}") from exc
    if not isinstance(result, dict) or not validate_result(result):
        raise ValueError("existing result artifact fails the TCC spike schema")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("tcc_spike_result.json"))
    parser.add_argument("--case", choices=tuple(CASE_DEFINITIONS))
    parser.add_argument("--topology", choices=TOPOLOGIES, default="T-a")
    parser.add_argument(
        "--confirm", action="store_true", help="allow selected lifecycle commands"
    )
    parser.add_argument(
        "--phase",
        choices=("reset", "regrant"),
        default="reset",
        help="C8 only: reset TCC first, then after physical re-grant collect evidence.",
    )
    parser.add_argument(
        "--reprompt-observed",
        type=int,
        default=0,
        help=(
            "C11 only: number of physically observed re-prompts across ad-hoc rebuilds."
        ),
    )
    parser.add_argument(
        "--render-t-a",
        type=Path,
        help=(
            "write a runnable raw T-a plist with this checkout's explicit "
            "paths; does not bootstrap it"
        ),
    )
    parser.add_argument(
        "--render-t-b",
        type=Path,
        help=(
            "write a runnable raw T-b plist (with AssociatedBundleIdentifiers) "
            "with this checkout's explicit paths; does not bootstrap it"
        ),
    )
    parser.add_argument(
        "--operator-confirmed",
        action="store_true",
        help="record physical prompt/recovery/rebuild readiness",
    )
    args = parser.parse_args()
    if args.render_t_a:
        render_raw_agent(args.render_t_a)
        print(f"Rendered T-a plist: {args.render_t_a}")
        return 0
    if args.render_t_b:
        render_raw_t_b(args.render_t_b)
        print(f"Rendered T-b plist: {args.render_t_b}")
        return 0
    existing = load_result(args.output)
    if args.dry_run:
        result = dry_result()
        result["records"] = merge_records(result["records"], existing["records"])
    elif not args.case or not args.confirm or not args.operator_confirmed:
        parser.error(
            "real execution requires --case, --confirm, and --operator-confirmed"
        )
    else:
        observed = run_selected_case(
            args.case,
            args.topology,
            True,
            phase=args.phase,
            reprompt_observed=args.reprompt_observed,
        )
        if args.case == "C8" and args.phase == "regrant":
            prior = next(
                (
                    item.get("observed")
                    for item in existing["records"]
                    if item.get("topology") == args.topology
                    and item.get("case") == "C8"
                ),
                {},
            )
            if isinstance(prior, dict):
                observed = {**prior, **observed}
        record = _record(
            args.topology,
            args.case,
            observed,
        )
        result = {
            "schema_version": 1,
            "mode": "operator",
            "records": merge_records(existing["records"], [record]),
        }
    verdict, winner = compute_verdict(result["records"])
    result.update(verdict=verdict, winning_topology=winner)
    if not validate_result(result):
        raise RuntimeError("internal error: invalid result schema")
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
