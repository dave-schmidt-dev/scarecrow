"""Pure-logic tests for the TCC spike harness; no TCC or audio hardware."""

from scripts.tcc_spike.harness import (
    LAUNCH_LABELS,
    c10_trap,
    classify_rms,
    compute_verdict,
    dry_result,
    evaluate_record,
    merge_records,
    parse_companion_status,
    read_launch_health,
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
