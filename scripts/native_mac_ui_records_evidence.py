"""Finite hash-only recording audit validation for owned Mac UI fixtures."""

from __future__ import annotations

import hashlib
import re
import uuid


def _canonical_uuid(value: str) -> str:
    if str(uuid.UUID(value)).upper() != value:
        raise ValueError("Noncanonical transport identity")
    return value


SCENARIOS = {
    "testRootMetadataDraftRetry": "metadata-retry",
    "testRootVoiceDraftRetry": "voices-retry",
    "testRootLegacyRecoverySuccess": "recovery-success",
    "testRootLegacyRecoveryRefusal": "recovery-refusal",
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
    }
    if set(audit) - permitted:
        raise ValueError("Foreign audit payload field")
    scenario = SCENARIOS.get(case)
    if audit.get("scenario") != scenario:
        raise ValueError("Foreign fixture scenario")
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
