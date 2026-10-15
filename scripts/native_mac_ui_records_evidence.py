"""Finite hash-only recording audit validation for owned Mac UI fixtures."""

from __future__ import annotations

import hashlib
import math
import re
import uuid


def _canonical_uuid(value: str) -> str:
    if str(uuid.UUID(value)).upper() != value:
        raise ValueError("Noncanonical transport identity")
    return value


ROUTING_CASE = "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn"

SCENARIOS = {
    "testRootMetadataDraftRetry": "metadata-retry",
    "testRootVoiceDraftRetry": "voices-retry",
    "testRootLegacyRecoverySuccess": "recovery-success",
    "testRootLegacyRecoveryRefusal": "recovery-refusal",
    "testRootCaptureFollowAndParticipants": "capture-follow",
    ROUTING_CASE: "capture-follow",
}

SESSIONS = {
    "metadata-retry": "2026-10-08_12-00-01",
    "recovery-success": "2026-10-08_12-00-03",
    "recovery-refusal": "2026-10-08_12-00-04",
}

RECORD_LIMITS = {
    "audio.wav": 64,
    "transcript.jsonl": 1024,
    "manifest.json": 1024,
    ".active": 4096,
    ".native-pipeline.json": 1024,
    "audio.wav.partial": 0,
    ".recording-library-metadata.json": 4096,
}


def _digest(value, *, optional=False):
    if optional and value is None:
        return
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Invalid recording digest")


def _valid_capture_read_count(value):
    return type(value) is int and 1 <= value <= 3


def _capture_frame_edges(value):
    keys = {"x", "y", "width", "height"}
    if type(value) is not dict or set(value) != keys:
        return None
    numbers = [value[key] for key in ("x", "y", "width", "height")]
    if any(type(number) not in (int, float) for number in numbers):
        return None
    try:
        if not all(math.isfinite(number) for number in numbers):
            return None
    except OverflowError:
        return None
    x, y, width, height = numbers
    if width <= 0 or height <= 0:
        return None
    return x, y, x + width, y + height


def _capture_frame_contains(outer, inner):
    bounds, content = _capture_frame_edges(outer), _capture_frame_edges(inner)
    return (
        bounds is not None
        and content is not None
        and all(bounds[index] <= content[index] for index in (0, 1))
        and all(content[index] <= bounds[index] for index in (2, 3))
    )


def _validate_routing(route, case):
    if route is None and case != ROUTING_CASE:
        return
    expected = dict(
        synthetic_only=True,
        qualified=False,
        live_audio=False,
        revision=0,
        mode="all",
        included=[],
        excluded=[],
        state="unsupported",
        control_request_id=None,
        commands=[],
    )
    if case == ROUTING_CASE:
        if type(route) is not dict:
            raise ValueError("Missing synthetic routing proof")
        request = route.get("control_request_id")
        if not isinstance(request, str):
            raise ValueError("Missing routing control identity")
        _canonical_uuid(request)
        expected.update(
            revision=3,
            state="active",
            included=["test.synthetic.music"],
            control_request_id=request,
            commands=[
                {"changes": {"routing_mode": "include"}, "revision": 1},
                {
                    "changes": {"include_bundle_ids": ["test.synthetic.music"]},
                    "revision": 2,
                },
                {"changes": {"routing_mode": "all"}, "revision": 3},
            ],
        )
    import json

    if type(route) is not dict or json.dumps(route, sort_keys=True) != json.dumps(
        expected, sort_keys=True
    ):
        raise ValueError("Foreign synthetic routing proof")


def validate_records_audit(audit, case):
    """Validate finite hash-only fixture inventory and terminal causal receipts."""
    permitted = {
        "nonce",
        "pid",
        "bundle_id",
        "executable",
        "calls",
        "revision",
        "asset_path",
        "forbidden_commands",
        "synthetic",
        "scenario",
        "records_manifest",
        "metadata_retry_release",
        "recovery",
        "voice_library",
        "manual_marker_cleanup",
        "recovery_validation_release",
        "capture_follow",
        "capture_routing",
    }
    if set(audit) - permitted:
        raise ValueError("Foreign audit payload field")
    scenario = SCENARIOS.get(case)
    if audit.get("scenario") != scenario:
        raise ValueError("Foreign fixture scenario")
    route = audit.get("capture_routing")
    if "capture_routing" in audit and route is None:
        raise ValueError("Null routing proof")
    if scenario == "capture-follow":
        _validate_routing(route, case)
    elif route is not None:
        raise ValueError("Foreign routing proof")
    capture_follow = audit.get("capture_follow")
    if case == ROUTING_CASE:
        # This journey exercises routing only, never append/idle controls.
        keys = {
            "seeded_rows",
            "seed_batches",
            "appended_rows",
            "append_request_id",
            "follow_transitions",
            "screen_frame",
            "visible_frame",
            "window_frame",
            "idle_entered",
            "idle_request_id",
            "annotation_snapshot_reads",
            "annotation_snapshot_payload_shape",
            "session_id",
            "live_speaker_snapshot_reads",
            "live_speaker_snapshot_payload_shape",
            "live_summary_snapshot_reads",
            "live_summary_snapshot_payload_shape",
        }
        import json

        fixed = dict(
            seeded_rows=80,
            seed_batches=1,
            appended_rows=0,
            append_request_id=None,
            idle_entered=False,
            idle_request_id=None,
            session_id="capture-follow",
        )
        if (
            type(capture_follow) is not dict
            or set(capture_follow) != keys
            or any(
                json.dumps(capture_follow[key]) != json.dumps(value)
                for key, value in fixed.items()
            )
        ):
            raise ValueError("Foreign routing-only Capture follow state")
        for key, shape in (
            ("annotation", "empty"),
            ("live_speaker", "snapshot"),
            ("live_summary", "session-id-only"),
        ):
            count = capture_follow[key + "_snapshot_reads"]
            if (
                type(count) is not int
                or not 0 <= count <= 3
                or capture_follow[key + "_snapshot_payload_shape"] not in (None, shape)
            ):
                raise ValueError("Foreign routing-only snapshot state")
        trace = capture_follow["follow_transitions"]
        if (
            type(trace) is not list
            or len(trace) > 16
            or any(type(x) is not bool for x in trace)
        ):
            raise ValueError("Foreign routing-only follow trace")
        frames = [
            capture_follow[k] for k in ("screen_frame", "visible_frame", "window_frame")
        ]
        if any(x is not None for x in frames) and not (
            _capture_frame_contains(frames[0], frames[1])
            and _capture_frame_contains(frames[1], frames[2])
        ):
            raise ValueError("Foreign routing-only window frame")
    elif scenario == "capture-follow":
        if (
            not isinstance(capture_follow, dict)
            or set(capture_follow)
            != {
                "seeded_rows",
                "appended_rows",
                "seed_batches",
                "append_request_id",
                "follow_transitions",
                "screen_frame",
                "visible_frame",
                "window_frame",
                "idle_entered",
                "idle_request_id",
                "annotation_snapshot_reads",
                "annotation_snapshot_payload_shape",
                "session_id",
                "live_speaker_snapshot_reads",
                "live_speaker_snapshot_payload_shape",
                "live_summary_snapshot_reads",
                "live_summary_snapshot_payload_shape",
            }
            or capture_follow["seeded_rows"] != 80
            or capture_follow["appended_rows"] != 2
            or type(capture_follow["seed_batches"]) is not int
            or capture_follow["seed_batches"] != 1
            or not isinstance(capture_follow["follow_transitions"], list)
            or len(capture_follow["follow_transitions"]) > 16
            or any(
                type(value) is not bool
                for value in capture_follow["follow_transitions"]
            )
            or not _capture_frame_contains(
                capture_follow["screen_frame"], capture_follow["visible_frame"]
            )
            or not _capture_frame_contains(
                capture_follow["visible_frame"], capture_follow["window_frame"]
            )
            or capture_follow["idle_entered"] is not True
            or not all(
                _valid_capture_read_count(capture_follow[key])
                for key in (
                    "annotation_snapshot_reads",
                    "live_speaker_snapshot_reads",
                    "live_summary_snapshot_reads",
                )
            )
            or capture_follow["annotation_snapshot_payload_shape"] != "empty"
            or capture_follow["session_id"] != "capture-follow"
            or capture_follow["live_speaker_snapshot_payload_shape"] != "snapshot"
            or capture_follow["live_summary_snapshot_payload_shape"]
            != "session-id-only"
        ):
            raise ValueError("Missing synthetic Capture follow proof")
        _canonical_uuid(capture_follow["append_request_id"])
        _canonical_uuid(capture_follow["idle_request_id"])
    elif capture_follow is not None:
        raise ValueError("Foreign Capture follow proof")
    records = audit.get("records_manifest")
    if not isinstance(records, list):
        raise ValueError("Missing records manifest")
    session = SESSIONS.get(scenario)
    allowed = {}
    if session:
        leaves = ["audio.wav", "transcript.jsonl"]
        leaves += (
            ["manifest.json"]
            if scenario == "metadata-retry"
            else [".active", ".native-pipeline.json"]
        )
        allowed.update(
            {f"recordings/{session}/{leaf}": RECORD_LIMITS[leaf] for leaf in leaves}
        )
    if scenario == "metadata-retry":
        allowed["recordings/.recording-library-metadata.json"] = 4096
    if scenario == "recovery-success":
        allowed.update(
            {
                f"recordings/2026-10-08_12-00-05/{leaf}": RECORD_LIMITS[leaf]
                for leaf in [".active", "audio.wav.partial"]
            }
        )
    paths = []
    for entry in records:
        if not isinstance(entry, dict) or set(entry) != {"path", "size", "sha256"}:
            raise ValueError("Invalid recording inventory entry")
        path, size = entry["path"], entry["size"]
        if (
            path not in allowed
            or type(size) is not int
            or not 0 <= size <= allowed[path]
        ):
            raise ValueError("Foreign or oversized recording path")
        _digest(entry["sha256"])
        paths.append(path)
    if paths != sorted(set(paths)):
        raise ValueError("Unsorted or duplicate recording inventory")
    required = (
        {f"recordings/{session}/{leaf}" for leaf in ["audio.wav", "transcript.jsonl"]}
        if session
        else set()
    )
    if scenario == "metadata-retry":
        required |= {
            f"recordings/{session}/manifest.json",
            "recordings/.recording-library-metadata.json",
        }
    if scenario == "recovery-success":
        required.add("recordings/2026-10-08_12-00-05/audio.wav.partial")
    if not required.issubset(paths):
        raise ValueError("Missing synthetic recording asset")
    release = audit.get("metadata_retry_release")
    if scenario == "metadata-retry":
        if (
            not isinstance(release, dict)
            or set(release) != {"request_id", "released", "permissions_restored"}
            or release["released"] is not True
            or release["permissions_restored"] is not True
        ):
            raise ValueError("Missing metadata retry release")
        _canonical_uuid(release["request_id"])
    elif release is not None:
        raise ValueError("Foreign metadata release")
    recovery = audit.get("recovery")
    if scenario in {"recovery-success", "recovery-refusal"}:
        if (
            not isinstance(recovery, dict)
            or recovery.get("session_id") != session
            or recovery.get("command_count") != 1
        ):
            raise ValueError("Missing recovery command proof")
        recovery_keys = {
            "session_id",
            "selected_marker_sha256",
            "command_count",
            "commands",
            "pipeline_finished",
            "success",
            "marker_reconciliation",
            "admission_pending",
        }
        if (
            set(recovery) - (recovery_keys | {"confirmed_command_count"})
            or not recovery_keys.issubset(recovery)
            or recovery.get("confirmed_command_count", 1) != 1
        ):
            raise ValueError("Foreign recovery receipt fields")
        release = audit.get("recovery_validation_release")
        if (
            recovery.get("admission_pending") is not False
            or not isinstance(release, dict)
            or set(release) != {"request_id", "released"}
            or release["released"] is not True
        ):
            raise ValueError("Unreleased recovery validation admission")
        _canonical_uuid(release["request_id"])
        digest = recovery.get("selected_marker_sha256")
        _digest(digest)
        if recovery.get("commands") != [
            {
                "name": "recover",
                "payload": {
                    "session_dir": session,
                    "action": "reprocess_legacy",
                    "expected_marker_digest": digest,
                },
            }
        ]:
            raise ValueError("Foreign recovery payload")
        success = scenario == "recovery-success"
        if (
            recovery.get("pipeline_finished") is not success
            or recovery.get("success") is not success
        ):
            raise ValueError("False recovery terminal proof")
        reconciliation = recovery.get("marker_reconciliation", {})
        keys = {
            "active_before_sha256",
            "pipeline_before_sha256",
            "active_claimed_sha256",
            "pipeline_created_sha256",
            "active_after_sha256",
            "pipeline_after_sha256",
            "active_after_present",
            "pipeline_after_present",
        }
        if (
            set(reconciliation) != keys
            or reconciliation["active_before_sha256"] != digest
            or reconciliation["pipeline_before_sha256"] is not None
        ):
            raise ValueError("Foreign recovery marker reconciliation")
        for key in keys - {"active_after_present", "pipeline_after_present"}:
            _digest(reconciliation[key], optional=True)
        if success:
            if (
                reconciliation["active_claimed_sha256"] is None
                or reconciliation["pipeline_created_sha256"] is None
                or any(
                    reconciliation[k] is not None
                    for k in ["active_after_sha256", "pipeline_after_sha256"]
                )
                or reconciliation["active_after_present"] is not False
                or reconciliation["pipeline_after_present"] is not False
                or any(
                    path.endswith(("/.active", "/.native-pipeline.json"))
                    for path in paths
                )
            ):
                raise ValueError("False successful marker retirement")
        elif (
            reconciliation["active_after_sha256"] != digest
            or reconciliation["active_after_present"] is not True
            or reconciliation["pipeline_after_present"] is not False
            or reconciliation["pipeline_after_sha256"] is not None
            or f"recordings/{session}/.active" not in paths
        ):
            raise ValueError("Lost refused recovery marker")
    elif recovery is not None or audit.get("recovery_validation_release") is not None:
        raise ValueError("Foreign recovery receipt")
    manual = audit.get("manual_marker_cleanup")
    if scenario == "recovery-success":
        if (
            not isinstance(manual, dict)
            or set(manual)
            != {
                "request_id",
                "before_sha256",
                "removed",
                "resulting_marker_sha256",
                "after_present",
            }
            or manual["before_sha256"] != hashlib.sha256(b"{}").hexdigest()
            or manual["removed"] is not True
            or manual["after_present"] is not False
            or manual["resulting_marker_sha256"] is not None
        ):
            raise ValueError("Missing manual marker cleanup proof")
        _canonical_uuid(manual["request_id"])
    elif manual is not None:
        raise ValueError("Foreign manual marker cleanup")
    voice = audit.get("voice_library")
    if scenario == "voices-retry":
        if (
            not isinstance(voice, dict)
            or voice.get("capability_advertised") is not True
            or not isinstance(voice.get("rename_attempts"), list)
            or len(voice["rename_attempts"]) != 2
        ):
            raise ValueError("Missing voice retry proof")
        if (
            set(voice)
            != {
                "capability_advertised",
                "initial_name",
                "rename_attempts",
                "final_name",
            }
            or voice["initial_name"] != "Ada"
        ):
            raise ValueError("Foreign voice receipt fields")
        for attempt in voice["rename_attempts"]:
            if (
                not isinstance(attempt, dict)
                or set(attempt) - {"label", "name", "ok", "error"}
                or attempt.get("label") != "S1"
                or attempt.get("name") != "Grace Hopper"
                or len(str(attempt.get("error", ""))) > 4096
            ):
                raise ValueError("Foreign voice retry payload")
        first, last = voice["rename_attempts"]
        if (
            first.get("ok") is not False
            or not first.get("error")
            or last.get("ok") is not True
            or voice.get("final_name") != last.get("name")
        ):
            raise ValueError("False voice retry success")
    elif voice is not None:
        raise ValueError("Foreign voice retry receipt")
