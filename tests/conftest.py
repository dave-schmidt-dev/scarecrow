"""Shared pytest configuration — PortAudio teardown fix.

The root cause of test-suite segfaults is PortAudio's CoreAudio IOThread
firing callbacks into a half-torn-down Python interpreter.  We register an
atexit handler that terminates PortAudio *before* Python begins module
teardown, eliminating the race.
"""

from __future__ import annotations

import atexit
import os
from unittest.mock import patch

import pytest


def _terminate_portaudio() -> None:
    """Shut down PortAudio cleanly before interpreter teardown."""
    try:
        import sounddevice as _sd

        _sd._terminate()
    except Exception:
        pass


atexit.register(_terminate_portaudio)


# ---------------------------------------------------------------------------
# Autouse fixtures
# ---------------------------------------------------------------------------


_TEST_PEER_VERIFY_SLACK_SECONDS = 5.0


@pytest.fixture(autouse=True)
def _no_recorded_cohere_failure():
    """Keep the process-wide Cohere failure note from leaking between tests."""
    from scarecrow.transcription_models import clear_cohere_failure

    clear_cohere_failure()
    yield
    clear_cohere_failure()


@pytest.fixture(autouse=True)
def _no_inherited_git_env(monkeypatch):
    """Drop GIT_* variables a git hook exports (GIT_DIR, GIT_INDEX_FILE, ...).

    Fixture repos built with ``git init``/``commit`` would otherwise act on the real
    repository when the suite runs from the pre-push hook.
    """
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)


@pytest.fixture(autouse=True)
def _fixture_listener_uids(request, monkeypatch):
    """Keep lsof startup outside fixture-server transport and command deadlines.

    Only the UID lookup is doubled. test_service_endpoint_peer_auth.py and
    test_peer_verify_load_budget.py cover ownership decisions and refusal.
    """
    if request.path.name not in {
        "test_local_model_connections.py",
        "test_service_summarizer.py",
        "test_service_job_snapshots.py",
    }:
        return
    monkeypatch.setattr(
        "scarecrow.components.endpoint_policy._listener_uids",
        lambda port, timeout: {os.geteuid()},
    )


@pytest.fixture(autouse=True)
def _allow_slow_peer_lookup(request, monkeypatch):
    """Give injected slow lsof calls time while retaining the verifier's own cap."""
    if request.path.name != "test_peer_verify_load_budget.py":
        return
    from scarecrow.components import endpoint_policy

    verify_peer = endpoint_policy._verify_peer

    def verify(endpoint, deadline, cancel):
        return verify_peer(endpoint, deadline + _TEST_PEER_VERIFY_SLACK_SECONDS, cancel)

    monkeypatch.setattr(endpoint_policy, "_verify_peer", verify)


@pytest.fixture(autouse=True)
def _no_summarizer():
    """Prevent the real summarization engine from running during tests.

    Patches the source module used by native post-processing and maintenance
    reprocessing; actual owner flow remains while heavy GGUF loading is skipped.
    Summarizer unit tests retain their module-level imported function, bound
    before this fixture activates.
    """
    with (
        patch("scarecrow.summarizer.summarize_session", return_value=None),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            return_value=None,
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_real_gap_fill_daemon():
    """After-Stop gap fill must never reach the host's speech daemon.

    Post-processing runs ``gap_fill_job.run_after_stop_hook``; its production
    transcriber is replaced by one that reports the daemon unavailable. Gap-fill
    tests inject their own transcriber into ``run_gap_fill``.
    """
    from scarecrow.gap_fill_job import GapSttError

    def unavailable(audio, source, elapsed):
        raise GapSttError("unavailable_drops")

    with patch("scarecrow.gap_fill_job._default_transcriber", return_value=unavailable):
        yield


@pytest.fixture(autouse=True)
def _redirect_recordings_dir(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never let a test write into the user's real ~/recordings.

    Native capture and maintenance callers can construct Session instances using
    Config.DEFAULT_RECORDINGS_DIR. Redirect both the config singleton used by
    existing callers and the environment read by fresh Config instances to a
    throwaway root. The isolated suite runner preserves HOME, so neither path
    may fall through to owner recordings. test_config.py removes this variable
    in its own fixture to preserve its default-resolution assertions.
    """
    from scarecrow import config

    rec_root = tmp_path_factory.mktemp("recordings_root")
    monkeypatch.setenv("SCARECROW_DEFAULT_RECORDINGS_DIR", str(rec_root))
    monkeypatch.setattr(config.config, "DEFAULT_RECORDINGS_DIR", rec_root)


@pytest.fixture(autouse=True)
def _stable_device_topology():
    """Freeze shared CoreAudio device enumeration during native-owner tests.

    Native topology checks use shared device identity helpers that enumerate
    scarecrow._coreaudio.list_device_ids. Host Bluetooth/AirPlay/Continuity
    changes must not trigger synthetic lifecycle tests. Pin enumeration here;
    tests exercising topology changes override it with their own nested patch.
    """
    with patch("scarecrow._coreaudio.list_device_ids", return_value=[0, 1, 2, 3]):
        yield


@pytest.fixture(autouse=True)
def _isolated_capture_preferences(tmp_path, monkeypatch):
    """Keep implicit capture stores off owner state; explicit paths stay intact."""
    from functools import wraps

    from scarecrow.capture_preferences import CapturePreferencesStore

    original = CapturePreferencesStore.__init__

    @wraps(original)
    def isolated_init(store, path=None, *, self_bundle_ids=()):
        original(
            store,
            tmp_path / "capture-preferences.json" if path is None else path,
            self_bundle_ids=self_bundle_ids,
        )

    monkeypatch.setattr(CapturePreferencesStore, "__init__", isolated_init)


@pytest.fixture(autouse=True)
def _no_real_inventory_observers(monkeypatch):
    """Fail any test that would attach real HAL or NSWorkspace app observers.

    The owner installs the production inventory at bind on a gate-open macOS 26+
    host. Tests that open the gate must inject their own subscribers (by
    patching these names) or an inventory provider; reaching the real ones
    would register listeners on the developer's machine.
    """
    touched: list[str] = []

    def guard(name):
        def refuse(*_args, **_kwargs):
            touched.append(name)
            raise RuntimeError(f"real {name} reached from a test")

        return refuse

    for name in ("subscribe_process_list", "subscribe_workspace"):
        monkeypatch.setattr(f"scarecrow.audio_app_inventory.{name}", guard(name))
    yield
    assert not touched, f"real app-inventory observers attached: {touched}"


@pytest.fixture
def short_socket_dir():
    """A private directory short enough for AF_UNIX socket paths (104 bytes).

    See ``tests.helpers.short_socket_dir`` for how the location is chosen.
    """
    import shutil

    from tests.helpers import short_socket_dir as make_short_socket_dir

    directory = make_short_socket_dir(name_budget=16)
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)
