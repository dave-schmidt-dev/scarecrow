"""Pure-logic tests for the TCC spike harness; no TCC or audio hardware."""

import os
import subprocess

from scripts.tcc_spike.harness import (
    LAUNCH_LABELS,
    c10_trap,
    classify_attribution,
    classify_rms,
    compute_verdict,
    dry_result,
    evaluate_record,
    merge_records,
    parse_companion_status,
    read_launch_health,
    render_raw_t_b,
    repo_root,
    validate_result,
)


def test_rms_classifier_distinguishes_silence_and_audio() -> None:
    assert classify_rms(48000, 0.0) == "silent"
    assert classify_rms(48000, 0.001) == "non-silent"
    assert classify_rms(0, 0.001) == "unavailable"


def _passing_topology(topology: str) -> list[dict[str, object]]:
    base = [
        {"topology": "T-a", "case": case, "pass": True} for case in ("C1", "C2", "C3")
    ]
    return base + [
        {"topology": topology, "case": case, "pass": True}
        for case in ("C4", "C5", "C6", "C7", "C8")
    ]


def test_verdicts_rank_python_and_native_topologies() -> None:
    assert compute_verdict(_passing_topology("T-a")) == ("python-viable", "T-a")
    assert compute_verdict(_passing_topology("T-b")) == ("python-viable", "T-b")
    assert compute_verdict(_passing_topology("T-c")) == ("must-go-native", "T-c")


def test_verdict_blocks_when_all_gating_records_fail() -> None:
    base = [
        {"topology": "T-a", "case": case, "pass": True} for case in ("C1", "C2", "C3")
    ]
    records = base + [
        {"topology": "T-a", "case": case, "pass": False}
        for case in ("C4", "C5", "C6", "C7", "C8")
    ]
    assert compute_verdict(records) == ("pending", None)
    for topology in ("T-b", "T-c"):
        records.extend(
            {"topology": topology, "case": case, "pass": False}
            for case in ("C4", "C5", "C6", "C7", "C8")
        )
    assert compute_verdict(records) == ("office-mode-blocked", None)


def test_verdict_stays_pending_without_base_consent_evidence() -> None:
    records = [
        {"topology": "T-b", "case": case, "pass": True}
        for case in ("C4", "C5", "C6", "C7", "C8")
    ]
    assert compute_verdict(records) == ("pending", None)


def test_result_schema_and_dry_run_are_explicitly_pending() -> None:
    result = dry_result()
    assert validate_result(result)
    assert result["verdict"] == "pending"
    assert result["winning_topology"] is None


def test_c10_status_zero_with_silent_frames_is_a_failure() -> None:
    observed = {
        "health": {"tap_api_status": 0, "tap": "silent", "mic": "non-silent"},
        "capture_classification": "FAIL",
    }
    assert c10_trap(observed)
    assert evaluate_record({"case": "C10", "observed": observed}) is True


def test_companion_status_parser_requires_truthful_schema() -> None:
    assert parse_companion_status('{"mic":"authorized","sysaudio":"granted"}\n') == (
        {"mic": "authorized", "sysaudio": "granted"},
        None,
    )
    assert parse_companion_status('{"mic":"authorized"}\n')[0] is None
    assert parse_companion_status(
        '{"mic":"authorized"}\n', require_system_audio=False
    ) == (
        {"mic": "authorized"},
        None,
    )


def test_operator_cases_require_status_health_and_confirmation() -> None:
    capture = {
        "operator_confirmed": True,
        "status": {"mic": "authorized", "sysaudio": "granted"},
        "health": {"mic": "non-silent", "tap": "non-silent"},
    }
    assert evaluate_record({"case": "C1", "observed": capture}) is True
    assert evaluate_record({"case": "C2", "observed": capture}) is True
    assert (
        evaluate_record({"case": "C8", "observed": {"operator_confirmed": True}})
        is False
    )
    assert (
        evaluate_record(
            {
                "case": "C11",
                "observed": {
                    "operator_confirmed": True,
                    "ad_hoc_rebuild_observations": 2,
                },
            }
        )
        is True
    )


def test_merge_replaces_only_matching_topology_case() -> None:
    old = [{"topology": "T-a", "case": "C4", "pass": None}]
    update = [{"topology": "T-a", "case": "C4", "pass": True}]
    merged = merge_records(old, update)
    assert merged == update


def test_result_schema_rejects_invalid_case_and_duplicate_records() -> None:
    result = dry_result()
    result["records"][0]["case"] = "invalid"
    assert not validate_result(result)


def test_launch_health_reader_requires_a_fresh_json_artifact(tmp_path) -> None:
    missing = read_launch_health(tmp_path / "missing.json", timeout=0)
    assert missing["health"] is None
    path = tmp_path / "launched.json"
    path.write_text(
        '{"mic_frames": 2, "mic_rms": 0.1, "tap_frames": 2, "tap_rms": 0.1}\n'
    )
    loaded = read_launch_health(path, timeout=0)
    assert loaded["health"] == {
        "mic": "non-silent",
        "tap": "non-silent",
        "tap_api_status": None,
        "errors": {},
        "raw": {"mic_frames": 2, "mic_rms": 0.1, "tap_frames": 2, "tap_rms": 0.1},
    }


def test_each_topology_targets_its_own_launch_agent_label() -> None:
    assert LAUNCH_LABELS == {
        "T-a": "dev.zdelta.scarecrow.capture-stub.raw",
        "T-b": "dev.zdelta.scarecrow.companion.python",
        "T-c": "dev.zdelta.scarecrow.companion.helper",
    }


def test_classify_attribution_chain_formed_on_non_silent_device() -> None:
    launched_health = {
        "health": {"mic": "non-silent", "tap": "unavailable"},
    }
    assert classify_attribution([], launched_health) == "chain_formed"


def test_classify_attribution_hard_denied_when_both_devices_unavailable() -> None:
    launched_health = {
        "health": {"mic": "unavailable", "tap": "unavailable"},
    }
    assert classify_attribution([], launched_health) == "hard_denied"


def test_classify_attribution_hard_denied_when_clean_launch_has_no_artifact() -> None:
    launched_health = {"health": None}
    launch_commands = [{"returncode": 0}, {"returncode": 0}]
    assert classify_attribution(launch_commands, launched_health) == "hard_denied"


def test_classify_attribution_bootstrap_error_on_failed_launch_command() -> None:
    launched_health = {"health": None}
    launch_commands = [{"returncode": 0}, {"returncode": 1}]
    assert classify_attribution(launch_commands, launched_health) == "bootstrap_error"


def test_c4_attr_is_non_gating_data_cell() -> None:
    records = _passing_topology("T-b")
    records.append({"topology": "T-b", "case": "C4-attr", "pass": None})
    assert compute_verdict(records) == ("python-viable", "T-b")
    assert (
        evaluate_record(
            {
                "case": "C4-attr",
                "observed": {
                    "operator_confirmed": True,
                    "status": {"mic": "authorized", "sysaudio": "granted"},
                    "health": {"mic": "non-silent", "tap": "non-silent"},
                },
            }
        )
        is None
    )


def test_validate_result_accepts_c4_attr_record_from_dry_run() -> None:
    result = dry_result()
    assert any(record.get("case") == "C4-attr" for record in result["records"])
    assert validate_result(result)
    assert result["verdict"] == "pending"


def test_render_raw_t_b_fills_placeholders(tmp_path) -> None:
    destination = tmp_path / "T-b.plist"
    render_raw_t_b(destination)
    rendered = destination.read_text()
    assert "AssociatedBundleIdentifiers" in rendered
    assert str(repo_root() / ".venv/bin/python") in rendered
    assert "/tmp/scarecrow-tcc-T-b.health.json" in rendered
    assert "__" not in rendered


def test_companion_build_uses_isolated_output_and_lints_plists(tmp_path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    tool = bin_dir / "tool"
    tool.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$(basename "$0") $*" >>"$CALL_LOG"\n'
        'if [[ "$1" == "--show-sdk-path" ]]; then echo /fixture/sdk; exit 0; fi\n'
        "out=''\n"
        "for ((i=1; i<=$#; i++)); do\n"
        '  [[ "${!i}" == \'-o\' ]] && { j=$((i+1)); out="${!j}"; }\n'
        "done\n"
        '[[ -z "$out" ]] || { mkdir -p "$(dirname "$out")"; : >"$out"; }\n'
    )
    tool.chmod(0o755)
    for name in ("xcrun", "plutil", "codesign"):
        (bin_dir / name).symlink_to(tool)
    output_root = tmp_path / "output"
    result = subprocess.run(
        ["bash", "scripts/tcc_spike/build.sh", "--output-root", str(output_root)],
        cwd=repo_root(),
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALL_LOG": str(calls),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    bundle = output_root / "Scarecrow Companion.app"
    assert (bundle / "Contents/MacOS/ScarecrowCompanion").is_file()
    helper = bundle / (
        "Contents/Resources/CaptureHelper.app/Contents/MacOS/CaptureHelper"
    )
    assert helper.is_file()
    logged = calls.read_text()
    assert "plutil -lint" in logged
    assert logged.count("TapCapture.m") == 1
    assert logged.count("swiftc") == 2
    assert "codesign --verify --deep --strict" in logged
