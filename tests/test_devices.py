"""Unit tests for scarecrow.devices, in isolation.

No Textual App involved and no real PortAudio/CoreAudio touched — every
function is exercised directly with a fake ``sd`` (mirroring how
tests/test_app_sys_audio.py fakes ``sounddevice``) and fake recorders. See
``scarecrow/devices.py``'s module docstring for the app.py methods each
function replaces.
"""

from __future__ import annotations

import subprocess
from concurrent.futures import Future
from unittest.mock import MagicMock, patch

import pytest

from scarecrow import _coreaudio, devices
from tests.helpers import _mock_recorder, _mock_sys_capture

# ---------------------------------------------------------------------------
# device_name()
# ---------------------------------------------------------------------------


def test_device_name_returns_name_for_valid_index() -> None:
    sd = MagicMock()
    sd.query_devices.return_value = {"name": "USB Mic", "max_input_channels": 1}
    assert devices.device_name(sd, 3) == "USB Mic"
    sd.query_devices.assert_called_once_with(3)


def test_device_name_returns_none_for_none_index() -> None:
    sd = MagicMock()
    assert devices.device_name(sd, None) is None
    sd.query_devices.assert_not_called()


def test_device_name_returns_none_when_query_devices_raises() -> None:
    sd = MagicMock()
    sd.query_devices.side_effect = RuntimeError("PortAudio not initialized")
    assert devices.device_name(sd, 1) is None


def test_device_name_returns_none_for_non_dict_result() -> None:
    """``sd.query_devices(index)`` can return a non-dict in edge cases (e.g.
    a mocked/odd backend) — the original guarded with ``isinstance(info, dict)``."""
    sd = MagicMock()
    sd.query_devices.return_value = "not-a-dict"
    assert devices.device_name(sd, 1) is None


# ---------------------------------------------------------------------------
# find_input_index_by_name()
# ---------------------------------------------------------------------------


def _device_table(*, with_output_only: bool = False):
    table = [
        {"name": "Built-in Output", "max_input_channels": 0},
        {"name": "Built-in Microphone", "max_input_channels": 1},
        {"name": "USB Mic", "max_input_channels": 2},
    ]
    if with_output_only:
        return table[:1]
    return table


def test_find_input_index_by_name_matches_exact_name() -> None:
    sd = MagicMock()
    sd.query_devices.return_value = _device_table()
    assert devices.find_input_index_by_name(sd, "USB Mic") == 2


def test_find_input_index_by_name_returns_none_when_not_found() -> None:
    sd = MagicMock()
    sd.query_devices.return_value = _device_table()
    assert devices.find_input_index_by_name(sd, "Nonexistent Device") is None


def test_find_input_index_by_name_excludes_output_only_devices() -> None:
    """A device with matching name but max_input_channels == 0 must not match
    (it's an output device, not usable as an input)."""
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "USB Mic", "max_input_channels": 0},
    ]
    assert devices.find_input_index_by_name(sd, "USB Mic") is None


def test_find_input_index_by_name_returns_none_on_exception() -> None:
    sd = MagicMock()
    sd.query_devices.side_effect = RuntimeError("enumeration failed")
    assert devices.find_input_index_by_name(sd, "USB Mic") is None


# ---------------------------------------------------------------------------
# find_tap_index()
# ---------------------------------------------------------------------------


def test_find_tap_index_matches_case_insensitively() -> None:
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Built-in Microphone", "max_input_channels": 1},
        {"name": "Scarecrow Tap Aggregate", "max_input_channels": 2},
    ]
    assert devices.find_tap_index(sd) == 1


def test_find_tap_index_returns_none_when_absent() -> None:
    sd = MagicMock()
    sd.query_devices.return_value = _device_table()
    assert devices.find_tap_index(sd) is None


def test_find_tap_index_excludes_output_only_devices() -> None:
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Scarecrow Tap", "max_input_channels": 0},
    ]
    assert devices.find_tap_index(sd) is None


def test_find_tap_index_returns_none_on_exception() -> None:
    sd = MagicMock()
    sd.query_devices.side_effect = RuntimeError("enumeration failed")
    assert devices.find_tap_index(sd) is None


# ---------------------------------------------------------------------------
# snapshot_device_topology()
# ---------------------------------------------------------------------------


def test_snapshot_device_topology_success() -> None:
    """Success case: input-capable IDs and UIDs are sourced independently."""
    uid_map = {1: "uid-A", 2: "uid-B", 3: "uid-C"}
    with (
        patch("scarecrow._coreaudio.list_device_ids", return_value=[1, 2, 3]),
        patch(
            "scarecrow._coreaudio.get_string_property",
            side_effect=lambda dev_id, _sel: uid_map[dev_id],
        ),
    ):
        topo = devices.snapshot_device_topology()
    assert topo is not None
    assert topo.count == 3
    assert topo.uids == frozenset({"uid-A", "uid-B", "uid-C"})


def test_snapshot_device_topology_ignores_output_only_names() -> None:
    """A flapping output-only display must not trigger input refreshes."""
    names = {1: "Monitor", 2: "Microphone", 3: "Speakers"}
    uids = {1: "uid-monitor", 2: "uid-mic", 3: "uid-speakers"}
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Monitor", "max_input_channels": 0},
        {"name": "Microphone", "max_input_channels": 1},
        {"name": "Speakers", "max_input_channels": 0},
    ]

    def _property(device_id: int, selector: int) -> str:
        if selector == _coreaudio.PROP_DEVICE_NAME:
            return names[device_id]
        return uids[device_id]

    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch("scarecrow._coreaudio.list_device_ids", return_value=[1, 2, 3]),
        patch("scarecrow._coreaudio.get_string_property", side_effect=_property),
    ):
        topo = devices.snapshot_device_topology()

    assert topo == devices.DeviceTopology(1, frozenset({"uid-mic"}))


def test_snapshot_device_topology_empty_list_is_valid_not_none() -> None:
    """An empty device list is a real topology (0, frozenset()), NOT None —
    None is reserved for enumeration failure."""
    with patch("scarecrow._coreaudio.list_device_ids", return_value=[]):
        topo = devices.snapshot_device_topology()
    assert topo == devices.DeviceTopology(0, frozenset())


def test_snapshot_device_topology_returns_none_on_id_enum_failure() -> None:
    """Exception/None-fallback branch: a failing list_device_ids() enumeration
    must return None (not raise, not a stale value — that's the caller's job)."""
    with patch(
        "scarecrow._coreaudio.list_device_ids",
        side_effect=OSError("CoreAudio enumeration failed"),
    ):
        assert devices.snapshot_device_topology() is None


def test_snapshot_device_topology_partial_uid_read_uses_sentinel() -> None:
    """A per-device UID read that returns None OR raises falls back to a stable
    ``id:<device_id>`` sentinel — the device is never dropped, so count is
    preserved and equals the number of distinct UID slots."""

    def _uid(dev_id: int, _sel: int) -> str | None:
        if dev_id == 2:
            return None  # UID read "failed" (returned None)
        if dev_id == 3:
            raise OSError("UID read raised")
        return f"uid-{dev_id}"

    with (
        patch("scarecrow._coreaudio.list_device_ids", return_value=[1, 2, 3]),
        patch("scarecrow._coreaudio.get_string_property", side_effect=_uid),
    ):
        topo = devices.snapshot_device_topology()
    assert topo is not None
    # count comes from len(ids) directly — unaffected by the failed reads.
    assert topo.count == 3
    # devices 2 and 3 fall back to distinct id-sentinels, never dropped.
    assert topo.uids == frozenset({"uid-1", "id:2", "id:3"})
    assert len(topo.uids) == topo.count


# ---------------------------------------------------------------------------
# is_bluetooth_input()
# ---------------------------------------------------------------------------


def _sp_result(stdout: str) -> MagicMock:
    result = MagicMock()
    result.stdout = stdout
    return result


def test_is_bluetooth_input_true_when_default_device_in_bt_list() -> None:
    sd = MagicMock()
    sd.default.device = (0, 1)
    sd.query_devices.return_value = {"name": "AirPods Pro"}
    sp_json = '{"SPBluetoothDataType": [{"device_title": [{"AirPods Pro": {}}]}]}'
    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch("subprocess.run", return_value=_sp_result(sp_json)),
    ):
        is_bt, name = devices.is_bluetooth_input()
    assert is_bt is True
    assert name == "AirPods Pro"


def test_is_bluetooth_input_false_when_default_device_not_in_bt_list() -> None:
    sd = MagicMock()
    sd.default.device = (0, 1)
    sd.query_devices.return_value = {"name": "Built-in Microphone"}
    sp_json = '{"SPBluetoothDataType": [{"device_title": [{"AirPods Pro": {}}]}]}'
    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch("subprocess.run", return_value=_sp_result(sp_json)),
    ):
        is_bt, name = devices.is_bluetooth_input()
    assert is_bt is False
    assert name == "Built-in Microphone"


def test_is_bluetooth_input_falls_back_to_keyword_match_on_profiler_failure() -> None:
    sd = MagicMock()
    sd.default.device = (0, 1)
    sd.query_devices.return_value = {"name": "Jabra Elite 75t"}
    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 3)),
    ):
        is_bt, name = devices.is_bluetooth_input()
    assert is_bt is True
    assert name == "Jabra Elite 75t"


def test_is_bluetooth_input_keyword_fallback_false_for_non_bt_name() -> None:
    sd = MagicMock()
    sd.default.device = (0, 1)
    sd.query_devices.return_value = {"name": "Built-in Microphone"}
    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 3)),
    ):
        is_bt, name = devices.is_bluetooth_input()
    assert is_bt is False
    assert name == "Built-in Microphone"


def test_is_bluetooth_input_returns_false_empty_when_query_devices_raises() -> None:
    sd = MagicMock()
    sd.default.device = (0, 1)
    sd.query_devices.side_effect = RuntimeError("no default device")
    with patch.dict("sys.modules", {"sounddevice": sd}):
        is_bt, name = devices.is_bluetooth_input()
    assert is_bt is False
    assert name == ""


# ---------------------------------------------------------------------------
# switch_input_device()
# ---------------------------------------------------------------------------


@patch("scarecrow.devices.AudioRecorder")
def test_switch_input_device_constructs_and_starts_new_recorder(mock_rec_cls) -> None:
    new_recorder = _mock_recorder()
    mock_rec_cls.return_value = new_recorder
    old_recorder = _mock_recorder()
    cfg = MagicMock(RECORDING_SAMPLE_RATE=16000)

    result = devices.switch_input_device(
        new_mic_path="/tmp/seg2.wav",
        device_id=7,
        cfg=cfg,
        mic_muted=False,
        pre_futures=[],
        old_recorder=old_recorder,
    )

    old_recorder.stop.assert_called_once()
    mock_rec_cls.assert_called_once_with(
        output_path="/tmp/seg2.wav",
        sample_rate=16000,
        device=7,
        cfg=cfg,
    )
    new_recorder.start.assert_called_once()
    new_recorder.pause.assert_not_called()
    assert isinstance(result, devices.InputSwitchResult)
    assert result.mic_recorder is new_recorder


@patch("scarecrow.devices.AudioRecorder")
def test_switch_input_device_pauses_new_recorder_when_mic_muted(mock_rec_cls) -> None:
    new_recorder = _mock_recorder()
    mock_rec_cls.return_value = new_recorder
    old_recorder = _mock_recorder()
    cfg = MagicMock(RECORDING_SAMPLE_RATE=16000)

    devices.switch_input_device(
        new_mic_path="/tmp/seg2.wav",
        device_id=7,
        cfg=cfg,
        mic_muted=True,
        pre_futures=[],
        old_recorder=old_recorder,
    )

    new_recorder.pause.assert_called_once()


@patch("scarecrow.devices.AudioRecorder")
def test_switch_input_device_suppresses_old_recorder_stop_exception(
    mock_rec_cls,
) -> None:
    """A failed ``.stop()`` on the old recorder must not prevent the new
    recorder from being constructed and started."""
    new_recorder = _mock_recorder()
    mock_rec_cls.return_value = new_recorder
    old_recorder = _mock_recorder()
    old_recorder.stop.side_effect = RuntimeError("PortAudio stream already closed")
    cfg = MagicMock(RECORDING_SAMPLE_RATE=16000)

    result = devices.switch_input_device(
        new_mic_path="/tmp/seg2.wav",
        device_id=7,
        cfg=cfg,
        mic_muted=False,
        pre_futures=[],
        old_recorder=old_recorder,
    )

    new_recorder.start.assert_called_once()
    assert result.mic_recorder is new_recorder


@patch("scarecrow.devices.AudioRecorder")
def test_switch_input_device_can_fail_closed_on_old_recorder_stop(
    mock_rec_cls,
) -> None:
    """The aggregate handover can require a proven old-stream teardown."""
    old_recorder = _mock_recorder()
    old_recorder.stop.side_effect = RuntimeError("PortAudio stream still open")
    cfg = MagicMock(RECORDING_SAMPLE_RATE=16000)

    with pytest.raises(RuntimeError, match="still open"):
        devices.switch_input_device(
            new_mic_path="/tmp/seg2.wav",
            device_id=7,
            cfg=cfg,
            mic_muted=False,
            pre_futures=[],
            old_recorder=old_recorder,
            require_old_stop=True,
        )

    mock_rec_cls.assert_not_called()


@patch("scarecrow.devices.AudioRecorder")
def test_switch_input_device_waits_on_pre_futures_and_tolerates_timeout(
    mock_rec_cls,
) -> None:
    mock_rec_cls.return_value = _mock_recorder()
    old_recorder = _mock_recorder()
    cfg = MagicMock(RECORDING_SAMPLE_RATE=16000)

    done_future: Future[str | None] = Future()
    done_future.set_result("mic text")
    timeout_future: Future[str | None] = Future()  # never resolved → times out

    # Should not raise even though timeout_future never completes.
    result = devices.switch_input_device(
        new_mic_path="/tmp/seg2.wav",
        device_id=7,
        cfg=cfg,
        mic_muted=False,
        pre_futures=[done_future, timeout_future],
        old_recorder=old_recorder,
    )
    assert result.mic_recorder is not None


def test_start_input_device_resolves_name_after_device_table_renumber(
    monkeypatch,
) -> None:
    """The replacement opens the post-reinit index for the requested name."""
    recorder = _mock_recorder()
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Built-in Output", "max_input_channels": 0},
        {"name": "USB Mic", "max_input_channels": 2},
    ]
    monkeypatch.setitem(__import__("sys").modules, "sounddevice", sd)

    actual_id = devices.start_input_device(
        recorder,
        mic_muted=False,
        device_id=7,
        device_name="USB Mic",
    )

    assert actual_id == 1
    recorder.set_device.assert_called_once_with(1)
    recorder.start.assert_called_once()


# ---------------------------------------------------------------------------
# refresh_devices()
# ---------------------------------------------------------------------------


def _make_sd(query_devices_return=None):
    sd = MagicMock()
    sd.query_devices.return_value = query_devices_return or []
    return sd


def test_refresh_devices_stops_old_recorders_and_cycles_portaudio() -> None:
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    sd = _make_sd()
    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    build_recorders = MagicMock(return_value=(new_mic, new_sys))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=old_mic,
            old_sys_capture=old_sys,
            tap_handle=None,
            pinned_mic_name=None,
            next_seg=3,
            build_recorders=build_recorders,
        )

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_called_once()
    sd._terminate.assert_called_once()
    sd._initialize.assert_called_once()
    assert result.mic_recorder is new_mic
    assert result.sys_capture is new_sys
    assert result.new_tap_idx is None
    assert result.new_mic_device_id is None


def test_refresh_devices_tolerates_none_old_recorders() -> None:
    """Both old recorders absent (e.g. a prior slot failure) must not raise —
    mirrors the None-guarded ``if ... is not None`` shape in the original."""
    sd = _make_sd()
    build_recorders = MagicMock(return_value=(None, None))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=None,
            old_sys_capture=None,
            tap_handle=None,
            pinned_mic_name=None,
            next_seg=1,
            build_recorders=build_recorders,
        )

    assert result.mic_recorder is None
    assert result.sys_capture is None


def test_refresh_devices_reresolves_tap_and_mic_and_passes_fresh_index() -> None:
    """The rebuild must use the freshly re-resolved tap index, not the stale
    pre-cycle ``tap_handle.device_index`` — regression covered at the app.py
    level by test_refresh_rebuilds_sys_capture_with_reresolved_tap_index."""
    tap_handle = MagicMock(device_index=8)
    sd = _make_sd(
        query_devices_return=[
            {"name": "Built-in Microphone", "max_input_channels": 1},
            {"name": "Scarecrow Tap", "max_input_channels": 2},
        ]
    )
    build_recorders = MagicMock(return_value=(_mock_recorder(), _mock_sys_capture()))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=None,
            old_sys_capture=None,
            tap_handle=tap_handle,
            pinned_mic_name="Built-in Microphone",
            next_seg=5,
            build_recorders=build_recorders,
        )

    assert result.new_tap_idx == 1
    assert result.new_mic_device_id == 0
    build_recorders.assert_called_once_with(
        5,
        mic_device_id=0,
        tap_handle=tap_handle,
        tap_device_index=1,
    )


def test_refresh_devices_tap_device_index_omitted_when_tap_not_found() -> None:
    """Three-caller ``tap_device_index`` asymmetry (app.py): when the tap
    can't be re-resolved after the cycle, ``tap_handle`` is passed as None
    to ``build_recorders`` (not the stale handle) — preserved verbatim."""
    tap_handle = MagicMock(device_index=8)
    sd = _make_sd(query_devices_return=[])  # tap not found
    build_recorders = MagicMock(return_value=(_mock_recorder(), None))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=None,
            old_sys_capture=None,
            tap_handle=tap_handle,
            pinned_mic_name=None,
            next_seg=2,
            build_recorders=build_recorders,
        )

    assert result.new_tap_idx is None
    build_recorders.assert_called_once_with(
        2,
        mic_device_id=None,
        tap_handle=None,
        tap_device_index=None,
    )


def test_refresh_devices_reinit_failure_propagates_uncaught() -> None:
    """PM-1/CR-1 (INV-6): a failed PortAudio re-init must RAISE, not be
    swallowed — the caller's ``_run_teardown_off_loop`` funnels the
    exception to ``_err``, which leaves the staleness baseline untouched for
    the next tick's retry. Wrapping this in ``contextlib.suppress`` (the
    mistake this test guards against) would silently mark the failed
    refresh as complete instead.

    Negative-control verified: temporarily wrapping the
    ``sd._terminate()``/``sd._initialize()`` pair in
    ``contextlib.suppress(Exception)`` in ``devices.py`` made this test fail
    (no exception raised) before reverting the wrap.
    """
    old_mic = _mock_recorder()
    sd = _make_sd()
    sd._initialize.side_effect = RuntimeError("PortAudio init failed")
    build_recorders = MagicMock()

    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        pytest.raises(RuntimeError, match="PortAudio init failed"),
    ):
        devices.refresh_devices(
            old_mic_recorder=old_mic,
            old_sys_capture=None,
            tap_handle=None,
            pinned_mic_name=None,
            next_seg=1,
            build_recorders=build_recorders,
        )

    build_recorders.assert_not_called()


def test_refresh_devices_ordered_call_journal() -> None:
    """Pin the worker body's real call order: stop mic, then sys -> cycle
    PortAudio (terminate, then initialize) -> re-resolve tap, then mic ->
    build. A reordering (e.g. resolving indices before cycling PortAudio, or
    building recorders before re-resolving) must fail this test.

    Negative-control verified: swapping the ``find_tap_index``/
    ``find_input_index_by_name`` call order in ``devices.py`` made the
    journal assertion below fail before reverting the swap.
    """
    journal: list[str] = []

    def _record(event):
        def _side_effect(*_args, **_kwargs):
            journal.append(event)

        return _side_effect

    def _record_returning(event, value):
        def _side_effect(*_args, **_kwargs):
            journal.append(event)
            return value

        return _side_effect

    old_mic = _mock_recorder()
    old_mic.stop.side_effect = _record("stop-mic")
    old_sys = _mock_sys_capture()
    old_sys.stop.side_effect = _record("stop-sys")

    sd = _make_sd()
    sd._terminate.side_effect = _record("cycle-terminate")
    sd._initialize.side_effect = _record("cycle-initialize")

    tap_handle = MagicMock(device_index=8)

    def _build_recorders(*_args, **_kwargs):
        journal.append("build")
        return _mock_recorder(), _mock_sys_capture()

    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch.object(
            devices,
            "find_tap_index",
            side_effect=_record_returning("re-resolve-tap", 1),
        ),
        patch.object(
            devices,
            "find_input_index_by_name",
            side_effect=_record_returning("re-resolve-mic", 0),
        ),
    ):
        devices.refresh_devices(
            old_mic_recorder=old_mic,
            old_sys_capture=old_sys,
            tap_handle=tap_handle,
            pinned_mic_name="Built-in Microphone",
            next_seg=4,
            build_recorders=_build_recorders,
        )

    assert journal == [
        "stop-mic",
        "stop-sys",
        "cycle-terminate",
        "cycle-initialize",
        "re-resolve-tap",
        "re-resolve-mic",
        "build",
    ]


def test_refresh_devices_skip_reinit_true_skips_portaudio_cycle() -> None:
    """When ``skip_reinit=True`` the sd._terminate/_initialize pair must be
    skipped entirely — only stop-old-recorders, re-resolve, and build execute."""
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    sd = _make_sd()
    build_recorders = MagicMock(return_value=(_mock_recorder(), _mock_sys_capture()))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=old_mic,
            old_sys_capture=old_sys,
            tap_handle=None,
            pinned_mic_name=None,
            next_seg=3,
            build_recorders=build_recorders,
            skip_reinit=True,
        )

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_called_once()
    sd._terminate.assert_not_called()
    sd._initialize.assert_not_called()
    assert result.mic_recorder is not None
    assert result.sys_capture is not None


def test_refresh_devices_skip_reinit_false_default_still_cycles_portaudio() -> None:
    """Behavioral identity: ``skip_reinit=False`` (the default) must still
    call ``sd._terminate`` and ``sd._initialize``, preserving the existing
    PortAudio cycle path for callers that haven't opted into the fast-path."""
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    sd = _make_sd()
    build_recorders = MagicMock(return_value=(_mock_recorder(), _mock_sys_capture()))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        devices.refresh_devices(
            old_mic_recorder=old_mic,
            old_sys_capture=old_sys,
            tap_handle=None,
            pinned_mic_name=None,
            next_seg=3,
            build_recorders=build_recorders,
        )

    sd._terminate.assert_called_once()
    sd._initialize.assert_called_once()


def test_refresh_devices_skip_reinit_honored_with_tap_and_mic_present() -> None:
    """Verify ``skip_reinit=True`` is honored end-to-end in the full resync
    path (tap handle + pinned mic present, old recorders stopped, fresh
    indices re-resolved).

    CV-4 coupling (documented here, not enforced): the correctness of
    ``skip_reinit`` depends on the caller having minted a fresh CoreAudio
    aggregate UUID.  If a future naming-scheme change accidentally reuses a
    cached/old UUID, this fast-path would act on a stale aggregate and
    produce incorrect results.  There is no in-process test for this bound
    provisioning because CoreAudio device enumeration is hardware-side."""
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    tap_handle = MagicMock(device_index=8)
    sd = _make_sd(
        query_devices_return=[
            {"name": "Built-in Microphone", "max_input_channels": 1},
            {"name": "Scarecrow Tap", "max_input_channels": 2},
        ]
    )
    build_recorders = MagicMock(return_value=(_mock_recorder(), _mock_sys_capture()))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=old_mic,
            old_sys_capture=old_sys,
            tap_handle=tap_handle,
            pinned_mic_name="Built-in Microphone",
            next_seg=5,
            build_recorders=build_recorders,
            skip_reinit=True,
        )

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_called_once()
    sd._terminate.assert_not_called()
    sd._initialize.assert_not_called()
    assert result.new_tap_idx == 1
    assert result.new_mic_device_id == 0
    build_recorders.assert_called_once_with(
        5,
        mic_device_id=0,
        tap_handle=tap_handle,
        tap_device_index=1,
    )
