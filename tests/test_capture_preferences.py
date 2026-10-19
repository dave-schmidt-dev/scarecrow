"""Synthetic persistence/revision fixtures; never inspect user preferences."""

from __future__ import annotations

import errno
import fcntl
import json
import select
import stat
import subprocess
import sys
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path

import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import RuntimeErrorCode
from tests._native_runtime_support import command, filterable_inventory


@pytest.fixture
def external_preferences_lock():
    """Hold the candidate's advisory lock until an explicit pipe release."""

    @contextmanager
    def hold(path):
        root = Path(__file__).resolve().parents[1]
        child = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                """
import fcntl
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from scarecrow import capture_preferences
assert Path(capture_preferences.__file__).resolve() == (
    root / "scarecrow/capture_preferences.py"
).resolve()
with Path(sys.argv[2]).with_suffix(".lock").open("r+") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    os.write(sys.stdout.fileno(), b"L")
    assert sys.stdin.buffer.read(1) == b"R"
""",
                str(root),
                str(path),
            ],
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert child.stdout is not None
            ready, _, _ = select.select([child.stdout], [], [], 5)
            assert ready, "child did not acknowledge lock acquisition"
            assert child.stdout.read(1) == b"L"
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
            finally:
                for pipe in (child.stdin, child.stdout, child.stderr):
                    if pipe is not None:
                        pipe.close()

    return hold


def test_external_lock_returns_busy_before_release_and_retry_succeeds(
    tmp_path, external_preferences_lock
):
    path = tmp_path / "prefs.json"
    store = CapturePreferencesStore(path)
    saved = store.update({"sys_gain": "low"}, 0)
    original = path.read_bytes()
    owner = HeadlessCaptureExecutor(
        preferences_store=store, app_inventory=filterable_inventory()
    )
    runtime = RuntimeCoordinator(capture=owner)
    worker = None
    try:
        before = runtime.dispatch(command("capture_snapshot", "before"))
        assert before.ok
        with external_preferences_lock(path) as child:
            completed = Future()

            def update_and_reconnect():
                try:
                    response = runtime.dispatch(
                        command(
                            "capture_preferences_update",
                            "contended",
                            changes={"sys_gain": "high", "routing_mode": "include"},
                            expected_revision=saved.revision,
                        )
                    )
                    reconnect = runtime.dispatch(
                        command("capture_snapshot", "reconnect")
                    )
                    completed.set_result((response, reconnect))
                except Exception as exc:
                    completed.set_exception(exc)

            worker = threading.Thread(target=update_and_reconnect, daemon=True)
            worker.start()
            # This watchdog only fails a stall; it never releases the child lock.
            response, reconnect = completed.result(timeout=5)
            assert not response.ok
            assert response.error_code is RuntimeErrorCode.BUSY
            assert response.error is not None and "busy" in response.error
            assert path.read_bytes() == original
            assert store.snapshot() == saved
            assert reconnect.ok
            assert reconnect.payload == before.payload
            assert child.poll() is None
            with (
                path.with_suffix(".lock").open("r+") as probe,
                pytest.raises(BlockingIOError),
            ):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

            # Release only after the response and unchanged-state assertions.
            stdout, stderr = child.communicate(input=b"R", timeout=5)
            assert child.returncode == 0, stderr.decode()
            assert stdout == b""

        retry = runtime.dispatch(
            command(
                "capture_preferences_update",
                "retry",
                changes={"sys_gain": "high", "routing_mode": "include"},
                expected_revision=saved.revision,
            )
        )
        assert retry.ok
        assert retry.payload["preferences"]["revision"] == saved.revision + 1
        assert store.snapshot().sys_gain == "high"
        assert store.snapshot().routing_mode == "include"
    finally:
        # The lock fixture tears down first, unblocking even a broken candidate.
        try:
            if worker is not None:
                worker.join(timeout=5)
                assert not worker.is_alive()
        finally:
            runtime.shutdown()


def test_restart_preserves_independent_lists_and_revisions(tmp_path):
    path = tmp_path / ".state/capture-preferences.json"
    store = CapturePreferencesStore(path)
    first = store.update(
        {"routing_mode": "include", "include_bundle_ids": ["app.one"]}, 0
    )
    second = store.update(
        {"routing_mode": "exclude", "exclude_bundle_ids": ["app.two"]}, first.revision
    )
    third = store.update({"routing_mode": "include"}, second.revision)
    restarted = CapturePreferencesStore(path).snapshot()
    assert restarted == third
    assert restarted.include_bundle_ids == ("app.one",)
    assert restarted.exclude_bundle_ids == ("app.two",)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.with_suffix(".lock").stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "changes,revision",
    [
        ({"mic_gain": "maximum"}, 0),
        ({"routing_mode": "bad"}, 0),
        ({"include_bundle_ids": ["com.zerodelta.scarecrow.mac"]}, 0),
        ({"include_bundle_ids": [23]}, 0),
        ({"pid": 23}, 0),
        ({"schema_version": 2}, 0),
        ({"mic_gain": "low"}, True),
        ({"mic_gain": "low"}, -1),
        ({"mic_gain": "low"}, None),
    ],
)
def test_invalid_input_never_mutates(tmp_path, changes, revision):
    path = tmp_path / "prefs.json"
    store = CapturePreferencesStore(path)
    with pytest.raises(ValueError):
        store.update(changes, revision)
    assert not path.exists()
    assert store.snapshot().revision == 0


def test_cross_instance_stale_revision_rejected_without_mutation(tmp_path):
    path = tmp_path / "prefs.json"
    a, b = CapturePreferencesStore(path), CapturePreferencesStore(path)
    assert b.snapshot().revision == 0
    a.update({"mic_gain": "high"}, 0)
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match="stale"):
        b.update({"sys_gain": "low"}, 0)
    assert path.read_bytes() == original
    assert a.update({"mic_gain": "high"}, 1).revision == 1


@pytest.mark.parametrize(
    "data", [b"{broken", b"\xff", b"[]", b'{"schema_version":2}', b"x" * 65537]
)
def test_corrupt_store_preserved(tmp_path, data):
    path = tmp_path / "prefs.json"
    path.write_bytes(data)
    store = CapturePreferencesStore(path)
    with pytest.raises(RuntimeError, match=r"corrupt.*preserved"):
        store.snapshot()
    with pytest.raises(RuntimeError, match="corrupt"):
        store.update({"mic_gain": "low"}, 0)
    assert path.read_bytes() == data


def test_write_denied_keeps_original_and_revision(tmp_path, monkeypatch):
    path = tmp_path / "prefs.json"
    store = CapturePreferencesStore(path)
    store.update({"sys_gain": "low"}, 0)
    original = path.read_bytes()

    def deny(*_args):
        raise PermissionError("synthetic denied write")

    monkeypatch.setattr("scarecrow.capture_preferences.os.replace", deny)
    with pytest.raises(RuntimeError, match="write unavailable"):
        store.update({"sys_gain": "high"}, 1)
    assert path.read_bytes() == original
    assert json.loads(original)["revision"] == 1
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize(
    "error_number,message",
    [
        (errno.EACCES, "busy"),
        (errno.EAGAIN, "busy"),
        (errno.EIO, "write unavailable"),
    ],
)
def test_lock_errors_preserve_original_and_revision(
    tmp_path, monkeypatch, error_number, message
):
    path = tmp_path / "prefs.json"
    store = CapturePreferencesStore(path)
    saved = store.update({"sys_gain": "low"}, 0)
    original = path.read_bytes()

    def deny(_lock_file, flags):
        assert flags == fcntl.LOCK_EX | fcntl.LOCK_NB
        raise OSError(error_number, "synthetic lock failure")

    monkeypatch.setattr("scarecrow.capture_preferences.fcntl.flock", deny)
    with pytest.raises(RuntimeError, match=message):
        store.update({"sys_gain": "high"}, saved.revision)
    assert path.read_bytes() == original
    assert store.snapshot() == saved
    assert not list(tmp_path.glob(".*.tmp"))


def test_load_denied_is_failure(tmp_path, monkeypatch):
    path = tmp_path / "prefs.json"
    path.write_text("{}")
    store = CapturePreferencesStore(path)

    def deny(*_args, **_kwargs):
        raise PermissionError("synthetic denied read")

    monkeypatch.setattr(type(path), "open", deny)
    with pytest.raises(RuntimeError, match="load unavailable"):
        store.snapshot()


def test_encoded_selection_capacity_and_exact_reader_writer_boundary(
    tmp_path, monkeypatch
):
    from scarecrow.capture_preferences import MAX_PREFERENCES_BYTES, CapturePreferences

    path = tmp_path / "prefs.json"
    store = CapturePreferencesStore(path)
    ids = [f"{index:03d}" + "x" * 252 for index in range(256)]

    def encoded(selections):
        values = CapturePreferences(revision=1).to_dict()
        values["include_bundle_ids"] = selections
        return json.dumps(values, sort_keys=True).encode() + b"\n"

    assert len(encoded(ids)) == 66458
    original = store.snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(
            "scarecrow.capture_preferences.atomic_write_bytes",
            lambda *_args, **_kwargs: pytest.fail("oversized intent was written"),
        )
        with pytest.raises(ValueError, match="capacity"):
            store.update({"include_bundle_ids": ids}, 0)
    assert not path.parent.joinpath("prefs.lock").exists()
    assert not path.exists() and store.snapshot() == original
    excess = len(encoded(ids)) - MAX_PREFERENCES_BYTES
    for index in range(len(ids) - 1, -1, -1):
        trim = min(excess, len(ids[index]) - 3)
        ids[index] = ids[index][: len(ids[index]) - trim]
        excess -= trim
        if excess == 0:
            break
    assert len(set(ids)) == 256 and len(encoded(ids)) == MAX_PREFERENCES_BYTES
    saved = store.update({"include_bundle_ids": ids}, 0)
    assert path.read_bytes() == encoded(ids)
    assert CapturePreferencesStore(path).snapshot() == saved
    # Revision 10 alone pushes this otherwise valid document beyond the cap.
    values = saved.to_dict()
    values["revision"] = 9
    path.write_bytes(json.dumps(values, sort_keys=True).encode() + b"\n")
    before = path.read_bytes()
    ids[0] = ids[0][:-1] + "y"
    with pytest.raises(ValueError, match="capacity"):
        store.update({"include_bundle_ids": ids}, 9)
    assert path.read_bytes() == before and store.snapshot().revision == 9


@pytest.mark.parametrize("fail_directory", [False, True])
def test_directory_sync_orders_ack_and_closes_fd(tmp_path, monkeypatch, fail_directory):
    import os

    path = tmp_path / "prefs.json"
    owner = HeadlessCaptureExecutor(
        cfg=Config(MIC_GAIN=1.0, SYS_GAIN=1.0, DEFAULT_RECORDINGS_DIR=tmp_path),
        preferences_store=CapturePreferencesStore(path),
    )
    runtime = RuntimeCoordinator(capture=owner)
    events, directory_fds = [], []
    real_sync, real_replace, real_close = os.fsync, os.replace, os.close

    def sync(fd):
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        events.append("directory-sync" if directory else "file-sync")
        if directory:
            directory_fds.append(fd)
            assert events == ["file-sync", "replace", "directory-sync"]
            if fail_directory:
                raise OSError(errno.EIO, "synthetic directory sync failure")
        else:
            assert stat.S_ISREG(os.fstat(fd).st_mode)
        real_sync(fd)

    def replace_file(*args):
        events.append("replace")
        assert events == ["file-sync", "replace"]
        return real_replace(*args)

    def close(fd):
        if fd in directory_fds:
            events.append("directory-close")
        real_close(fd)

    monkeypatch.setattr("scarecrow.capture_preferences.os.fsync", sync)
    monkeypatch.setattr("scarecrow.capture_preferences.os.replace", replace_file)
    monkeypatch.setattr("scarecrow.capture_preferences.os.close", close)
    try:
        response = runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"mic_gain": "high"},
                expected_revision=0,
            )
        )
        events.append("ack")
        assert events == [
            "file-sync",
            "replace",
            "directory-sync",
            "directory-close",
            "ack",
        ]
        assert response.ok is not fail_directory
        if fail_directory:
            assert response.error_code is RuntimeErrorCode.UNAVAILABLE
        # Replace happened in both cases; failed durability is not rollback.
        snapshot = runtime.dispatch(command("capture_snapshot", "reconcile"))
        assert snapshot.ok and snapshot.payload["preferences"]["revision"] == 1
        assert snapshot.payload["preferences"]["mic_gain"] == "high"
        if fail_directory:
            assert snapshot.payload["gain"]["mic"]["state"] == "pending"
        with pytest.raises(OSError):
            os.fstat(directory_fds[0])
    finally:
        runtime.shutdown()


def test_oversized_intent_preserves_owner_desired_and_applied_state(tmp_path):
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"mic_gain": "low"}, 0)
    original = store.path.read_bytes()
    owner = HeadlessCaptureExecutor(
        cfg=Config(MIC_GAIN=0.5, SYS_GAIN=1.0, DEFAULT_RECORDINGS_DIR=tmp_path),
        preferences_store=store,
    )
    runtime = RuntimeCoordinator(capture=owner)
    try:
        before = owner.capture_controls_snapshot()
        result = runtime.dispatch(
            command(
                "capture_preferences_update",
                expected_revision=1,
                changes={
                    "include_bundle_ids": [f"{i:03d}" + "x" * 252 for i in range(256)],
                    "mic_gain": "high",
                },
            )
        )
        assert not result.ok and result.error_code.value == "invalid_command"
        assert store.path.read_bytes() == original
        assert owner.capture_controls_snapshot() == before
    finally:
        runtime.shutdown()


def test_inventory_non_running_bundle_activity_is_never_invented():
    from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory

    rows = [AppObservation("app.gone", 41, running=False, output_active=None)]
    inventory = AudioAppInventory(lambda: rows)
    inventory.refresh()
    app = inventory.snapshot()["apps"][0]
    assert app["running"] is False and app["output_active"] is None
    rows[:] = [AppObservation("app.gone", 41, running=False, output_active=False)]
    inventory.refresh()
    assert inventory.snapshot()["apps"][0]["output_active"] is False
    rows[:] = [
        AppObservation("app.mix", 1, running=False, output_active=None),
        AppObservation("app.mix", 2, output_active=False),
    ]
    inventory.refresh()
    assert inventory.snapshot()["apps"][0]["output_active"] is False


def test_implicit_store_is_private_but_persists_within_one_test(tmp_path):
    from scarecrow.capture_preferences import CapturePreferencesStore

    first = CapturePreferencesStore()
    assert first.path == tmp_path / "capture-preferences.json"
    assert first.snapshot().routing_mode == "all"
    first.update({"routing_mode": "include"}, expected_revision=0)
    assert CapturePreferencesStore().snapshot().routing_mode == "include"
    explicit = CapturePreferencesStore(tmp_path / "explicit.json")
    assert explicit.path != first.path and explicit.snapshot().routing_mode == "all"
