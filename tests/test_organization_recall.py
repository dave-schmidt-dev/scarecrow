"""Recalling a person's organization from earlier recordings.

Covers the schema-2 signature, the newest-first lookup, and the read-only
``recall_organization`` live speaker op.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import psutil
import pytest

from scarecrow import organization_recall
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.archive_operations import is_read_only_snapshot
from scarecrow.organization_recall import recall_organization
from scarecrow.prior_context import signature
from scarecrow.prior_context.identity import recording_key
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
)
from tests._organization_recall_support import write_org_recording
from tests._prior_context_support import make_recording, store_for
from tests.test_native_bridge_live_speaker_op import _LiveCapture

CURRENT = "2026-12-10_10-00-00_current"
NOT_FOUND = {
    "found": False,
    "organization": "",
    "organizationRole": "absent",
    "recording_key": "",
    "complete": True,
}


def _current(root: Path) -> Path:
    path = make_recording(root, CURRENT, finished=False)
    (path / ".active").write_text(
        json.dumps({"pid": os.getpid(), "create_time": psutil.Process().create_time()})
    )
    return path


def _recall(root: Path, name: str = "Ana Ruiz", **options) -> dict:
    return recall_organization(store_for(root), root / CURRENT, name, **options)


def test_newest_match_wins(tmp_path):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-01_09-00-00_old", {"Ana Ruiz": ("Old Co", "external")}
    )
    newer = write_org_recording(
        tmp_path, "2026-12-05_09-00-00_new", {"Ana Ruiz": ("Acme", "internal")}
    )
    result = _recall(tmp_path)
    assert result == {
        "found": True,
        "organization": "Acme",
        "organizationRole": "internal",
        "recording_key": recording_key(newer),
        "complete": True,
    }
    assert result["recording_key"].startswith("rk:")


@pytest.mark.parametrize("asked", ["ana ruiz", "  ANA   RUIZ ", "Ana\tRuiz\n"])
def test_name_identity_ignores_case_and_spacing(tmp_path, asked):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana  Ruiz": ("Acme", "external")}
    )
    result = _recall(tmp_path, asked)
    assert (result["found"], result["organization"]) == (True, "Acme")
    assert result["organizationRole"] == "external"


def test_other_names_do_not_match(tmp_path):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ben Ode": ("Acme", "internal")}
    )
    assert _recall(tmp_path) == NOT_FOUND


def test_recording_without_org_is_skipped_for_an_older_one(tmp_path):
    _current(tmp_path)
    older = write_org_recording(
        tmp_path, "2026-12-01_09-00-00_old", {"Ana Ruiz": ("Acme", "internal")}
    )
    write_org_recording(
        tmp_path,
        "2026-12-05_09-00-00_new",
        {"Ana Ruiz": ("", "absent")},
        transcript_only=("Cara Lin",),
    )
    result = _recall(tmp_path)
    assert result["recording_key"] == recording_key(older)
    assert result["organization"] == "Acme"


def test_role_alone_counts_as_an_answer(tmp_path):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("", "external")}
    )
    result = _recall(tmp_path)
    assert (result["found"], result["organization"]) == (True, "")
    assert result["organizationRole"] == "external"


def test_transcript_only_names_have_no_organization(tmp_path):
    _current(tmp_path)
    path = write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {}, transcript_only=("Ana Ruiz",)
    )
    sig = signature.signature_for(store_for(tmp_path), path)
    assert [
        (p.name, p.organization, p.organization_role) for p in sig.profile.participants
    ] == [("ana ruiz", "", "absent")]
    assert _recall(tmp_path) == NOT_FOUND


def test_current_recording_is_excluded(tmp_path):
    current = write_org_recording(
        tmp_path, "2026-12-10_10-00-00_current", {"Ana Ruiz": ("Mine", "internal")}
    )
    (current / ".active").write_text("{}")
    write_org_recording(
        tmp_path, "2026-12-01_09-00-00_old", {"Ana Ruiz": ("", "absent")}
    )
    assert _recall(tmp_path) == NOT_FOUND


def test_later_recordings_are_not_earlier_context(tmp_path):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-11_09-00-00_later", {"Ana Ruiz": ("Acme", "internal")}
    )
    assert _recall(tmp_path) == NOT_FOUND


def test_deadline_returns_incomplete_not_found(tmp_path):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("Acme", "internal")}
    )
    assert _recall(tmp_path, deadline_s=0.0) == {**NOT_FOUND, "complete": False}


def test_deadline_mid_scan_keeps_earlier_work_and_flags_incomplete(tmp_path):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-06_09-00-00_b", {"Ben Ode": ("Beta", "external")}
    )
    write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("Acme", "internal")}
    )
    ticks = iter([0.0, 0.5, 5.0, 5.0, 5.0, 5.0])
    result = _recall(tmp_path, deadline_s=1.0, clock=lambda: next(ticks))
    assert result == {**NOT_FOUND, "complete": False}


def test_corrupt_recording_is_skipped(tmp_path):
    _current(tmp_path)
    good = write_org_recording(
        tmp_path, "2026-12-01_09-00-00_good", {"Ana Ruiz": ("Acme", "internal")}
    )
    bad = tmp_path / "2026-12-08_09-00-00_bad"
    bad.mkdir()
    (bad / "transcript.jsonl").write_bytes(b'\xff{"type": "session_start"\n{not json\n')
    (bad / "prior_signature.json").write_text("{broken")
    broken_ops = write_org_recording(
        tmp_path, "2026-12-09_09-00-00_ops", {"Ana Ruiz": ("Bad", "internal")}
    )
    (broken_ops / "speaker_ops.jsonl").write_text("not json at all\n")
    result = _recall(tmp_path)
    assert result["recording_key"] == recording_key(good)
    assert result["complete"] is True


def test_store_failure_for_one_recording_is_skipped(tmp_path, monkeypatch):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-01_09-00-00_good", {"Ana Ruiz": ("Acme", "internal")}
    )
    boom = write_org_recording(
        tmp_path, "2026-12-08_09-00-00_boom", {"Ana Ruiz": ("Boom", "external")}
    )
    real = signature.signature_for

    def flaky(store, path, **kwargs):
        if Path(path) == boom:
            raise RuntimeError("store exploded")
        return real(store, path, **kwargs)

    monkeypatch.setattr(signature, "signature_for", flaky)
    assert _recall(tmp_path)["organization"] == "Acme"


def test_schema_one_cache_is_ignored(tmp_path):
    _current(tmp_path)
    path = write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("Acme", "internal")}
    )
    store = store_for(tmp_path)
    cache = path / signature.FILENAME
    signature.signature_for(store, path)
    value = json.loads(cache.read_text())
    assert value["schema"] == 2
    assert value["participants"][0]["organization"] == "Acme"
    assert signature.parse(value) is not None
    assert signature.read_cached(path) is not None
    stale = {**value, "schema": 1}
    stale["participants"] = [{"name": "ana ruiz", "person_id": "ls:1"}]
    assert signature.parse(stale) is None
    cache.write_text(json.dumps(stale))
    assert signature.read_cached(path) is None
    assert _recall(tmp_path)["organization"] == "Acme"
    assert json.loads(cache.read_text())["schema"] == 2


def test_malformed_cached_role_parses_as_absent(tmp_path):
    _current(tmp_path)
    path = write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("Acme", "internal")}
    )
    signature.signature_for(store_for(tmp_path), path)
    value = json.loads((path / signature.FILENAME).read_text())
    for bad in (["internal"], {"x": 1}, 7):
        value["participants"][0]["organization_role"] = bad
        parsed = signature.parse(value)
        assert parsed is not None
        assert parsed.profile.participants[0].organization_role == "absent"


def test_cached_signature_is_used_without_the_store(tmp_path):
    _current(tmp_path)
    path = write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("Acme", "internal")}
    )
    store = store_for(tmp_path)
    signature.signature_for(store, path)
    original = signature.compute
    signature.compute = lambda *a, **k: pytest.fail("cache must be reused")
    try:
        assert _recall(tmp_path)["organization"] == "Acme"
    finally:
        signature.compute = original


def test_bad_name_never_matches(tmp_path):
    _current(tmp_path)
    assert _recall(tmp_path, "   ") == NOT_FOUND
    assert _recall(tmp_path, "!!!") == NOT_FOUND


def test_recall_logs_counts_only(tmp_path, caplog):
    _current(tmp_path)
    write_org_recording(
        tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("Secret Org", "internal")}
    )
    with caplog.at_level("DEBUG"):
        _recall(tmp_path)
    text = caplog.text
    assert "examined=" in text
    assert "Ana" not in text and "Secret" not in text


# -- the live speaker op ------------------------------------------------------


@pytest.fixture
def runtime(tmp_path):
    session = _current(tmp_path)
    runtime = RuntimeCoordinator(
        capture=_LiveCapture(str(session)), recordings_root=tmp_path
    )
    runtime._state = RuntimeState.RECORDING
    yield runtime
    runtime.shutdown()


def _journal(tmp_path: Path) -> bytes:
    path = tmp_path / CURRENT / "speaker_ops.jsonl"
    return path.read_bytes() if path.exists() else b""


@pytest.mark.parametrize("state", [RuntimeState.RECORDING, RuntimeState.PAUSED])
def test_op_returns_the_recalled_organization_without_journaling(
    tmp_path, runtime, state
):
    key = recording_key(
        write_org_recording(
            tmp_path, "2026-12-05_09-00-00_a", {"Ana Ruiz": ("Acme", "internal")}
        )
    )
    runtime._state = state
    events = []
    runtime._emit = lambda *args, **kwargs: events.append(args)
    before = _journal(tmp_path)
    reply = runtime.handle_live_speaker_op(
        {"op": "recall_organization", "name": "ana ruiz"}
    )
    assert reply == {
        "found": True,
        "organization": "Acme",
        "organizationRole": "internal",
        "recording_key": key,
        "complete": True,
    }
    assert _journal(tmp_path) == before and events == []


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "recall_organization"},
        {"op": "recall_organization", "name": "Ana", "extra": 1},
        {"op": "recall_organization", "name": "Ana", "refresh": False},
        {"op": "recall_organization", "name": ""},
        {"op": "recall_organization", "name": "x" * 81},
        {"op": "recall_organization", "name": None},
        {"op": "recall_organization", "name": ["Ana"]},
        {"op": "recall_organization", "name": 7},
    ],
)
def test_op_rejects_malformed_payloads(tmp_path, runtime, payload):
    before = _journal(tmp_path)
    with pytest.raises(RuntimeCommandError) as caught:
        runtime.handle_live_speaker_op(payload)
    assert caught.value.code is RuntimeErrorCode.INVALID_COMMAND
    assert _journal(tmp_path) == before


def test_op_accepts_an_80_character_name(tmp_path, runtime):
    reply = runtime.handle_live_speaker_op(
        {"op": "recall_organization", "name": "x" * 80}
    )
    assert reply["found"] is False and reply["complete"] is True


def test_op_is_refused_while_processing(runtime):
    runtime._state = RuntimeState.PROCESSING
    with pytest.raises(RuntimeCommandError) as caught:
        runtime.handle_live_speaker_op({"op": "recall_organization", "name": "Ana"})
    assert caught.value.code is RuntimeErrorCode.INVALID_STATE


def test_op_does_not_hold_the_runtime_lock_while_scanning(runtime, monkeypatch):
    acquired = []

    def probe(*_args, **_kwargs):
        def attempt() -> None:
            got = runtime._lock.acquire(timeout=1.0)
            acquired.append(got)
            if got:
                runtime._lock.release()

        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join(timeout=3.0)
        return dict(NOT_FOUND)

    monkeypatch.setattr(organization_recall, "recall_organization", probe)
    runtime.handle_live_speaker_op({"op": "recall_organization", "name": "Ana"})
    assert acquired == [True]


def test_op_runs_off_the_lifecycle_lane():
    def parsed(op: str) -> RuntimeCommand:
        return RuntimeCommand(
            CommandName.LIVE_SPEAKER_OP, "request-1", {"op": op, "name": "Ana"}
        )

    assert is_read_only_snapshot(parsed("recall_organization"))
    assert is_read_only_snapshot(parsed("snapshot"))
    assert not is_read_only_snapshot(parsed("label"))
