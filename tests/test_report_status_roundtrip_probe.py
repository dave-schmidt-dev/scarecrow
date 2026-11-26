"""The Mac report test probe speaks the real Python status command."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_report_status_probe_returns_recording_correlated_bridge_response(tmp_path):
    recording_id = "report-status-probe"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(ROOT / "tests" / "report_status_roundtrip_probe.py"),
            "--recordings-root",
            str(tmp_path),
            "--recording-id",
            recording_id,
            "--request-id",
            "report-status-probe-request",
        ],
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(ROOT),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(tmp_path),
        },
        capture_output=True,
        check=False,
        timeout=20,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    reply = json.loads(result.stdout)
    assert reply["type"] == "response"
    assert reply["command"] == "recording_report_status"
    assert reply["request_id"] == "report-status-probe-request"
    assert reply["ok"] is True
    assert reply["payload"]["recording_id"] == recording_id
    assert reply["payload"]["state"] == "deferred"
    assert reply["payload"]["error"] == "speaker_publication_unproven"
