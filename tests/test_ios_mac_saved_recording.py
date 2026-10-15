"""One fictional source contract shared with the three native test bundles."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scarecrow.recording_document import DocumentValidationError
from scarecrow.recording_document_io import (
    ImportVerificationCache,
    verify_import_provenance,
)
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore

FIXTURE = Path(__file__).resolve().parent / "fixtures/ios_mac_saved_recording.json"


@pytest.fixture
def contract():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def materialize(root: Path, contract: dict, *, legacy: bool = False) -> Path:
    """Write immutable fixture bytes and the native importer's index envelope."""
    profile = contract["legacy"] if legacy else contract
    receipt = json.loads(profile["receipt_json"])
    session = root / contract["directory"]
    session.mkdir()
    (session / "audio.wav").write_bytes(base64.b64decode(contract["audio_base64"]))
    (session / "iphone_events.jsonl").write_bytes(profile["events_jsonl"].encode())
    (session / "transcript.jsonl").write_bytes(profile["transcript_jsonl"].encode())
    (session / "phone_import.json").write_bytes(profile["receipt_json"].encode())
    index = {
        receipt["session_id"]: {
            "directory": session.name,
            "manifest_digest": receipt["manifest_digest"],
            "audio_bytes": receipt["audio_byte_count"],
            "audio_sha256": receipt["audio_sha256"],
            "events_bytes": receipt.get("events_byte_count"),
            "events_sha256": receipt.get("events_sha256"),
        }
    }
    (root / ".native-import-index.json").write_text(json.dumps(index))
    return session


def test_exact_asset_and_receipt_identities(contract):
    """Python hashes source assets; Swift owns canonical manifest production."""
    manifest = json.loads(contract["manifest_json"])
    receipt = json.loads(contract["receipt_json"])
    for prefix, asset in (
        ("audio", base64.b64decode(contract["audio_base64"])),
        ("events", contract["events_jsonl"].encode()),
    ):
        manifest_prefix = "chunk" if prefix == "audio" else prefix
        digest = hashlib.sha256(asset).hexdigest()
        assert digest == receipt[f"{prefix}_sha256"]
        assert digest == manifest[f"{manifest_prefix}_sha256"]
        assert len(asset) == receipt[f"{prefix}_byte_count"]
        assert len(asset) == manifest[f"{manifest_prefix}_bytes"]
    assert receipt["manifest_digest"] == contract["manifest_digest"]
    assert (
        hashlib.sha256(contract["receipt_json"].encode()).hexdigest()
        == contract["receipt_digest"]
    )


def test_production_document_projection_and_revision(tmp_path, contract):
    session = materialize(tmp_path, contract)
    verify_import_provenance(tmp_path, session)
    store = RecordingDocumentStore(tmp_path)
    document = store.load_document(session.name)
    assert not document.is_read_only
    assert document.revision == contract["expected"]["revision"]
    assert (
        document.source_sha256
        == hashlib.sha256(contract["transcript_jsonl"].encode()).hexdigest()
    )
    projection = project_recording_document(document)
    entries = projection["entries"]
    assert [e["text"] for e in entries] == contract["expected"]["texts"]
    assert [e["elapsed"] for e in entries] == contract["expected"]["elapsed"]
    assert len(projection["effective_transcript"]) == 2
    assert len(projection["annotations"]) == 1
    before = {
        name: (session / name).read_bytes()
        for name in (
            "audio.wav",
            "iphone_events.jsonl",
            "transcript.jsonl",
            "phone_import.json",
        )
    }
    entry = document.entries[0]
    edit = {
        "entry_id": entry.entry_id,
        "expected_digest": entry.source_digest,
        "text": contract["expected"]["edited_text"],
    }
    guards = {
        "expected_revision": document.revision,
        "expected_source_sha256": document.source_sha256,
    }
    receipt = store.apply_edits(
        session.name, mutation_id="fictional-edit", edits=[edit], **guards
    )
    assert (
        store.apply_edits(
            session.name, mutation_id="fictional-edit", edits=[edit], **guards
        )
        == receipt
    )
    revised = store.load_document(session.name)
    assert revised.revision == contract["expected"]["edited_revision"]
    assert revised.entries[0].text == contract["expected"]["edited_text"]
    assert all((session / name).read_bytes() == value for name, value in before.items())
    verify_import_provenance(tmp_path, session)


@pytest.mark.parametrize("asset", ["audio.wav", "iphone_events.jsonl"])
def test_mutated_receipt_bound_assets_are_rejected(tmp_path, contract, asset):
    session = materialize(tmp_path, contract)
    cache = ImportVerificationCache()
    verify_import_provenance(tmp_path, session, cache)
    path = session / asset
    data = bytearray(path.read_bytes())
    data[-1] ^= 1  # Same size, changed digest, including after a cached proof.
    path.write_bytes(data)
    with pytest.raises(DocumentValidationError, match="digest mismatch"):
        verify_import_provenance(tmp_path, session, cache)
    assert RecordingDocumentStore(tmp_path).load_document(session.name).is_read_only


@pytest.mark.parametrize("field", ["manifest_digest", "audio_sha256", "events_bytes"])
def test_mismatched_import_index_is_rejected(tmp_path, contract, field):
    session = materialize(tmp_path, contract)
    path = tmp_path / ".native-import-index.json"
    index = json.loads(path.read_text())
    row = next(iter(index.values()))
    row[field] = 1 if field == "events_bytes" else "0" * 64
    path.write_text(json.dumps(index))
    with pytest.raises(DocumentValidationError, match="mismatch"):
        verify_import_provenance(tmp_path, session)


def test_legacy_audio_only_receipt_and_document(tmp_path, contract):
    session = materialize(tmp_path, contract, legacy=True)
    verify_import_provenance(tmp_path, session)
    document = RecordingDocumentStore(tmp_path).load_document(session.name)
    assert not document.is_read_only
    assert document.revision == 0
    assert document.entries == []


@pytest.fixture
def document_probe():
    path = Path(__file__).resolve().with_name("ios_mac_document_probe.py")
    spec = importlib.util.spec_from_file_location("ios_mac_document_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_document_probe_standalone_self_test(tmp_path, document_probe):
    result = document_probe.run_bounded(
        [
            str(document_probe.SOURCE_ROOT / ".venv/bin/python"),
            str(Path(document_probe.__file__).resolve()),
            "--self-test",
        ],
        scratch=tmp_path,
    )
    assert result["status"] == "ok"
    assert result["revision"] == 1
    assert result["source_conflict_rejected"]
    assert result["immutable_assets_preserved"]
    assert result["initial_projection_authenticated"] is False
    assert list(tmp_path.iterdir()) == []


def test_probe_actual_session_immutable_source_and_owned_conflict_copy(
    tmp_path, contract, document_probe, monkeypatch
):
    session = materialize(tmp_path, contract)
    original = {name: (session / name).read_bytes() for name in document_probe.ASSETS}
    transcript = session / "transcript.jsonl"
    modified = transcript.stat().st_mtime_ns
    writes = []
    write_bytes = Path.write_bytes

    def synthetic_copy_only(path, content):
        if path.name == "transcript.jsonl":
            assert path != transcript, "actual imported transcript opened for writing"
            assert path.read_bytes() == original["transcript.jsonl"]
            assert (path.parent / "recording_document.json").read_bytes() == (
                session / "recording_document.json"
            ).read_bytes()
            assert (path.parent.parent / ".native-import-index.json").read_bytes() == (
                tmp_path / ".native-import-index.json"
            ).read_bytes()
            writes.append(path)
        return write_bytes(path, content)

    monkeypatch.setattr(Path, "write_bytes", synthetic_copy_only)
    result = document_probe.probe(tmp_path, session.name)
    assert result["status"] == "ok"
    assert all((session / name).read_bytes() == data for name, data in original.items())
    assert RecordingDocumentStore(tmp_path).load_document(session.name).revision == 1
    assert transcript.stat().st_mtime_ns == modified
    assert len(writes) == 1 and not writes[0].parent.parent.exists()


@pytest.mark.parametrize("asset", ["audio.wav", "iphone_events.jsonl"])
def test_probe_rejects_changed_native_source(tmp_path, contract, document_probe, asset):
    session = materialize(tmp_path, contract)
    path = session / asset
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(document_probe.ProbeError, match="from synthetic fixture"):
        document_probe.probe(tmp_path, session.name)
    assert not (session / "recording_document.json").exists()


def test_probe_rejects_shadowed_production_module(
    tmp_path, contract, document_probe, monkeypatch
):
    session = materialize(tmp_path, contract)
    module = sys.modules["scarecrow.recording_document"]
    monkeypatch.setattr(module, "__file__", str(tmp_path / "foreign.py"))
    with pytest.raises(document_probe.ProbeError, match="source root"):
        document_probe.probe(tmp_path, session.name)


def test_probe_runtime_identity_from_swift_expectations(
    tmp_path, contract, document_probe
):
    session = materialize(tmp_path, contract)
    runtime_id = "00000000-0000-4000-8000-0000000000e2"
    # This is explicit caller input, not a Python canonical-manifest producer.
    runtime_digest = "b" * 64
    receipt_path = session / "phone_import.json"
    receipt = json.loads(receipt_path.read_bytes())
    old_id = receipt["session_id"]
    receipt.update(session_id=runtime_id, manifest_digest=runtime_digest)
    receipt_path.write_text(json.dumps(receipt))
    index_path = tmp_path / ".native-import-index.json"
    index = json.loads(index_path.read_bytes())
    row = index.pop(old_id)
    row["manifest_digest"] = runtime_digest
    index[runtime_id] = row
    index_path.write_text(json.dumps(index))
    result = document_probe.run_bounded(
        [
            str(document_probe.SOURCE_ROOT / ".venv/bin/python"),
            str(Path(document_probe.__file__).resolve()),
            "--recordings-root",
            str(tmp_path),
            "--session",
            session.name,
            "--expected-session-id",
            runtime_id,
            "--expected-manifest-digest",
            runtime_digest,
        ],
        scratch=tmp_path,
    )
    assert result["status"] == "ok"
    assert result["source_conflict_rejected"]


def test_probe_rejects_unpaired_runtime_expectations(
    tmp_path, contract, document_probe
):
    session = materialize(tmp_path, contract)
    with pytest.raises(document_probe.ProbeError, match="must be paired"):
        document_probe.probe(
            tmp_path,
            session.name,
            expected_session_id="00000000-0000-4000-8000-0000000000e2",
        )


def test_probe_child_environment_is_explicitly_isolated(
    tmp_path, document_probe, monkeypatch
):
    forbidden = "SCARECROW_SYNTHETIC_FORBIDDEN_ENV"
    monkeypatch.setenv(forbidden, "synthetic-sentinel")
    monkeypatch.setenv("PYTHONSTARTUP", "/fictional/untrusted/startup.py")
    environment = document_probe.launch_environment(tmp_path)
    assert set(environment) == {
        "PATH",
        "PYTHONPATH",
        "PYTHONNOUSERSITE",
        "PYTHONDONTWRITEBYTECODE",
        "TMPDIR",
    }
    result = document_probe.run_bounded(
        [
            str(document_probe.SOURCE_ROOT / ".venv/bin/python"),
            "-c",
            f"import os; assert {forbidden!r} not in os.environ; "
            "assert 'PYTHONSTARTUP' not in os.environ; print('{\"status\":\"ok\"}')",
        ],
        scratch=tmp_path,
    )
    assert result == {"status": "ok"}


def test_production_import_setup_does_not_duplicate_source_path(document_probe):
    before = sys.path.count(str(document_probe.SOURCE_ROOT))
    document_probe._production_modules()
    document_probe._production_modules()
    assert sys.path.count(str(document_probe.SOURCE_ROOT)) == max(1, before)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ('print(\'{"status":"ok"}\')', None),
        ("raise SystemExit(7)", "exit 7"),
        ("pass", "empty or invalid JSON"),
        ("print('x' * 20000)", "output limit"),
        ("import sys; sys.stderr.write('x' * 20000)", "output limit"),
        ("import time; time.sleep(60)", "deadline"),
        ("import os,time; os.close(1); os.close(2); time.sleep(60)", "deadline"),
        ("print('[]')", "success envelope"),
        ('print(\'{"status":"failed"}\')', "success envelope"),
    ],
)
def test_bounded_probe_child_denials_reap_child(
    tmp_path, document_probe, monkeypatch, code, reason
):
    children = []
    popen = subprocess.Popen
    killpg = os.killpg
    killed = set()

    def track(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        wait = child.wait

        def wait_after_group_kill(*wait_args, **wait_kwargs):
            assert child.pid in killed
            return wait(*wait_args, **wait_kwargs)

        monkeypatch.setattr(child, "wait", wait_after_group_kill)
        return child

    def kill_unreaped_group(pid, sig):
        assert children[-1].returncode is None
        os.kill(pid, 0)  # The still-owned leader PID has not been reaped/reused.
        killed.add(pid)
        return killpg(pid, sig)

    monkeypatch.setattr(document_probe.subprocess, "Popen", track)
    monkeypatch.setattr(document_probe.os, "killpg", kill_unreaped_group)
    expectation = (
        pytest.raises(document_probe.ProbeError, match=reason)
        if reason
        else contextlib.nullcontext()
    )
    with expectation:
        result = document_probe.run_bounded(
            [str(document_probe.SOURCE_ROOT / ".venv/bin/python"), "-c", code],
            scratch=tmp_path,
            timeout=0.5,
        )
    if reason is None:
        assert result == {"status": "ok"}
    assert len(children) == 1
    assert children[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(children[0].pid, 0)


def test_exited_workload_lingering_descendant_is_killed(
    tmp_path, document_probe, monkeypatch
):
    pid_file = tmp_path / "synthetic-child.pid"
    python = str(document_probe.SOURCE_ROOT / ".venv/bin/python")
    descendant = (
        f"import os,time;open({str(pid_file)!r},'w').write(str(os.getpid()));"
        "time.sleep(60)"
    )
    workload = (
        "import subprocess,time,pathlib;"
        f"subprocess.Popen([{python!r},'-I','-c',{descendant!r}],close_fds=True);"
        f"p=pathlib.Path({str(pid_file)!r});deadline=time.monotonic()+2;"
        "\nwhile not p.exists() and time.monotonic()<deadline:time.sleep(.01)"
        '\nassert p.exists();print(\'{"status":"ok"}\')'
    )
    killpg = os.killpg
    queue = select.kqueue()

    def observe_then_kill(pid, sig):
        descendant_pid = int(pid_file.read_text())
        queue.control(
            [
                select.kevent(
                    descendant_pid,
                    filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=select.KQ_NOTE_EXIT,
                )
            ],
            0,
            0,
        )
        return killpg(pid, sig)

    monkeypatch.setattr(document_probe.os, "killpg", observe_then_kill)
    try:
        assert document_probe.run_bounded(
            [python, "-I", "-c", workload],
            scratch=tmp_path,
        ) == {"status": "ok"}
        assert queue.control(None, 1, 1), "lingering descendant did not exit"
    finally:
        queue.close()


@pytest.mark.parametrize("ack", [b"invalid", b'{"exit_code":true}', b"x" * 129])
def test_supervisor_malformed_acknowledgement_is_denied_and_reaped(
    tmp_path, document_probe, monkeypatch, ack
):
    popen = subprocess.Popen
    children = []

    def malformed(command, **kwargs):
        marker = command.index("--supervisor")
        fd = int(command[marker + 1])
        fake = f"import os,signal;os.write({fd},{ack!r});os.close({fd});signal.pause()"
        child = popen([command[0], "-I", "-c", fake], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(document_probe.subprocess, "Popen", malformed)
    with pytest.raises(document_probe.ProbeError, match="acknowledgement"):
        document_probe.run_bounded(["unused"], scratch=tmp_path)
    assert children[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(children[0].pid, 0)


def test_supervisor_control_descriptors_do_not_reach_workload(
    tmp_path, document_probe, monkeypatch
):
    popen = subprocess.Popen

    def inspect_descriptors(command, **kwargs):
        marker = command.index("--supervisor")
        descriptors = [int(command[marker + 1]), int(command[marker + 2])]
        check = (
            "import os;"
            f"\nfor fd in {descriptors!r}:"
            "\n try:os.fstat(fd)"
            "\n except OSError:pass"
            "\n else:raise AssertionError('supervisor descriptor leaked')"
            '\nprint(\'{"status":"ok"}\')'
        )
        command = [*command[: marker + 3], command[0], "-I", "-c", check]
        assert set(kwargs["pass_fds"]) == set(descriptors)
        assert kwargs["close_fds"]
        return popen(command, **kwargs)

    monkeypatch.setattr(document_probe.subprocess, "Popen", inspect_descriptors)
    assert document_probe.run_bounded(["unused"], scratch=tmp_path) == {"status": "ok"}


@pytest.mark.parametrize("failure", ["interruption", "cleanup_failure"])
def test_supervisor_exception_paths_reap_owned_leader(
    tmp_path, document_probe, monkeypatch, failure
):
    popen = subprocess.Popen
    children = []
    pid_file = tmp_path / "synthetic-child.pid"
    python = str(document_probe.SOURCE_ROOT / ".venv/bin/python")
    descendant = (
        f"import os,time;open({str(pid_file)!r},'w').write(str(os.getpid()));"
        "time.sleep(60)"
    )
    workload = (
        "import subprocess,time,pathlib;"
        f"subprocess.Popen([{python!r},'-I','-c',{descendant!r}],close_fds=True);"
        f"p=pathlib.Path({str(pid_file)!r});deadline=time.monotonic()+2;"
        "\nwhile not p.exists() and time.monotonic()<deadline:time.sleep(.01)"
        '\nassert p.exists();print(\'{"status":"ok"}\')'
    )
    queue = select.kqueue()
    observed = False

    def observe_descendant():
        nonlocal observed
        if not observed:
            queue.control(
                [
                    select.kevent(
                        int(pid_file.read_text()),
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    )
                ],
                0,
                0,
            )
            observed = True

    def track(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(document_probe.subprocess, "Popen", track)
    if failure == "interruption":
        original_select = document_probe.selectors.KqueueSelector.select

        def interrupt(selector, timeout=None):
            events = original_select(selector, timeout)
            if pid_file.exists() and pid_file.read_text():
                observe_descendant()
                raise KeyboardInterrupt
            return events

        monkeypatch.setattr(
            document_probe.selectors.KqueueSelector, "select", interrupt
        )
        expected = KeyboardInterrupt
    else:

        def cleanup_failure(pid, sig):
            observe_descendant()
            # No parent signal reaches the group. Control EOF must do the work.
            raise PermissionError("synthetic parent group signal denied")

        monkeypatch.setattr(document_probe.os, "killpg", cleanup_failure)
        expected = document_probe.ProbeError
    try:
        with pytest.raises(expected):
            document_probe.run_bounded([python, "-I", "-c", workload], scratch=tmp_path)
        assert children[0].returncode is not None
        with pytest.raises(ProcessLookupError):
            os.kill(children[0].pid, 0)
        assert observed and queue.control(None, 1, 1)
    finally:
        queue.close()


def test_supervisor_parent_disappearance_cleans_running_workload_group(
    tmp_path, document_probe
):
    ack_read, ack_write = os.pipe()
    control_read, control_write = os.pipe()
    pid_file = tmp_path / "synthetic-workload.pid"
    python = str(document_probe.SOURCE_ROOT / ".venv/bin/python")
    code = (
        f"import os,time;open({str(pid_file)!r},'w').write(str(os.getpid()));"
        "time.sleep(60)"
    )
    child = subprocess.Popen(
        [
            python,
            "-I",
            str(Path(document_probe.__file__).resolve()),
            "--supervisor",
            str(ack_write),
            str(control_read),
            python,
            "-I",
            "-c",
            code,
        ],
        env=document_probe.launch_environment(tmp_path),
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        pass_fds=(ack_write, control_read),
        start_new_session=True,
    )
    os.close(ack_write)
    os.close(control_read)
    queue = select.kqueue()
    try:
        deadline = time.monotonic() + 3
        while (
            not pid_file.exists() or not pid_file.read_text()
        ) and time.monotonic() < deadline:
            time.sleep(0.01)
        queue.control(
            [
                select.kevent(
                    int(pid_file.read_text()),
                    filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=select.KQ_NOTE_EXIT,
                )
            ],
            0,
            0,
        )
        os.close(control_write)
        control_write = None
        assert child.wait(timeout=2) == -9
        assert queue.control(None, 1, 1), "running workload survived parent EOF"
    finally:
        if child.returncode is None:
            os.killpg(child.pid, 9)
            child.wait(timeout=2)
        os.close(ack_read)
        if control_write is not None:
            os.close(control_write)
        queue.close()
