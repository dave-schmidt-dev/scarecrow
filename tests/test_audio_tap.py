"""Unit tests for audio_tap — Process Tap lifecycle with mocked CoreAudio."""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock, patch

import scarecrow.audio_tap
from scarecrow.audio_tap import TapHandle, _check_macos_version, destroy_system_tap

# ---------------------------------------------------------------------------
# macOS version gate
# ---------------------------------------------------------------------------


@patch(
    "scarecrow.audio_tap.platform.mac_ver", return_value=("14.2.1", ("", "", ""), "")
)
def test_version_gate_passes_14_2(mock_ver: MagicMock) -> None:
    assert _check_macos_version() is True


@patch("scarecrow.audio_tap.platform.mac_ver", return_value=("14.1", ("", "", ""), ""))
def test_version_gate_fails_14_1(mock_ver: MagicMock) -> None:
    assert _check_macos_version() is False


@patch("scarecrow.audio_tap.platform.mac_ver", return_value=("15.0", ("", "", ""), ""))
def test_version_gate_passes_15(mock_ver: MagicMock) -> None:
    assert _check_macos_version() is True


@patch("scarecrow.audio_tap.platform.mac_ver", return_value=("26.4", ("", "", ""), ""))
def test_version_gate_passes_26(mock_ver: MagicMock) -> None:
    assert _check_macos_version() is True


@patch("scarecrow.audio_tap.platform.mac_ver", return_value=("", ("", "", ""), ""))
def test_version_gate_fails_empty(mock_ver: MagicMock) -> None:
    assert _check_macos_version() is False


# ---------------------------------------------------------------------------
# create_system_tap() — version gate
# ---------------------------------------------------------------------------


@patch("scarecrow.audio_tap._check_macos_version", return_value=False)
def test_create_returns_none_on_old_macos(mock_ver: MagicMock) -> None:
    from scarecrow.audio_tap import create_system_tap

    assert create_system_tap() is None


# ---------------------------------------------------------------------------
# create_system_tap() — PyObjC import failure
# ---------------------------------------------------------------------------


@patch("scarecrow.audio_tap._check_macos_version", return_value=True)
def test_create_returns_none_when_pyobjc_missing(mock_ver: MagicMock) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "CoreAudio":
            raise ImportError("no CoreAudio")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        from scarecrow.audio_tap import create_system_tap

        assert create_system_tap() is None


# ---------------------------------------------------------------------------
# destroy_system_tap()
# ---------------------------------------------------------------------------


def test_destroy_cleans_up() -> None:
    """destroy_system_tap calls DestroyProcessTap and destroy_aggregate_device."""
    handle = TapHandle(tap_id=42, aggregate_id=99, device_index=6)

    mock_ca = MagicMock()
    mock_destroy_agg = MagicMock(return_value=True)

    with (
        patch.dict("sys.modules", {"CoreAudio": mock_ca}),
        patch("scarecrow._coreaudio.destroy_aggregate_device", mock_destroy_agg),
    ):
        destroy_system_tap(handle)

    mock_destroy_agg.assert_called_once_with(99)
    mock_ca.AudioHardwareDestroyProcessTap.assert_called_once_with(42)


# ---------------------------------------------------------------------------
# create_system_tap() — init variant
# ---------------------------------------------------------------------------

# Shared helper: build the full mock_ca and all _coreaudio patches needed for
# a successful end-to-end create_system_tap() call.


def _make_mock_ca() -> MagicMock:
    mock_ca = MagicMock()
    mock_tap_desc = MagicMock()
    mock_tap_desc.UUID.return_value = "deadbeef-uuid"
    alloc_rv = mock_ca.CATapDescription.alloc.return_value
    alloc_rv.initStereoGlobalTapButExcludeProcesses_.return_value = mock_tap_desc
    alloc_rv.initStereoMixdownOfProcesses_.return_value = mock_tap_desc
    mock_ca.AudioHardwareCreateProcessTap.return_value = (0, 12345)
    return mock_ca


def _full_flow_patches(
    mock_ca: MagicMock,
    *,
    translate_return: int | None = 555,
) -> dict[str, contextlib.AbstractContextManager]:
    """Return name-keyed context managers for every helper create_system_tap calls.

    Tests should enter all of them via ``contextlib.ExitStack`` and reference
    individual mocks by key (e.g. ``mocks["translate"]``) — this is robust to
    future patch additions/reorders.
    """
    return {
        "coreaudio": patch.dict("sys.modules", {"CoreAudio": mock_ca}),
        "macos_check": patch(
            "scarecrow.audio_tap._check_macos_version", return_value=True
        ),
        "default_output": patch(
            "scarecrow._coreaudio.get_default_output_device",
            return_value=(1, "uid-fake"),
        ),
        "string_property": patch(
            "scarecrow._coreaudio.get_string_property", return_value="uid-fake"
        ),
        "tap_format": patch(
            "scarecrow._coreaudio.get_tap_format", return_value=(48000.0, 2)
        ),
        "create_aggregate": patch(
            "scarecrow._coreaudio.create_aggregate_device", return_value=99
        ),
        "set_sample_rate": patch(
            "scarecrow._coreaudio.set_device_sample_rate", return_value=True
        ),
        "set_buffer_size": patch(
            "scarecrow._coreaudio.set_device_buffer_size", return_value=True
        ),
        "find_sd_index": patch(
            "scarecrow.audio_tap._find_sounddevice_index", return_value=7
        ),
        "translate": patch(
            "scarecrow._coreaudio.translate_pid_to_audio_object",
            return_value=translate_return,
        ),
    }


def test_create_system_tap_global_init_unchanged() -> None:
    """Zero-arg call uses initStereoGlobalTapButExcludeProcesses_, not mixdown."""
    from scarecrow.audio_tap import create_system_tap

    mock_ca = _make_mock_ca()
    scarecrow.audio_tap._active_handle = None
    try:
        with contextlib.ExitStack() as stack:
            for _name, cm in _full_flow_patches(mock_ca).items():
                stack.enter_context(cm)
            result = create_system_tap()

        assert isinstance(result, TapHandle)
        assert result.tap_id == 12345
        assert result.aggregate_id == 99
        assert result.device_index == 7
        mock_ca.CATapDescription.alloc.return_value.initStereoGlobalTapButExcludeProcesses_.assert_called_once_with(
            []
        )
        mock_ca.CATapDescription.alloc.return_value.initStereoMixdownOfProcesses_.assert_not_called()
    finally:
        scarecrow.audio_tap._active_handle = None


def test_create_system_tap_whitelist_init_translates_pid() -> None:
    """focus_pid arg translates PID and uses initStereoMixdownOfProcesses_."""
    from scarecrow.audio_tap import create_system_tap

    mock_ca = _make_mock_ca()
    scarecrow.audio_tap._active_handle = None
    try:
        with contextlib.ExitStack() as stack:
            mocks = {
                name: stack.enter_context(cm)
                for name, cm in _full_flow_patches(mock_ca).items()
            }
            result = create_system_tap(focus_pid=1234)
        mock_translate = mocks["translate"]

        assert isinstance(result, TapHandle)
        mock_translate.assert_called_once_with(1234)
        mock_ca.CATapDescription.alloc.return_value.initStereoMixdownOfProcesses_.assert_called_once_with(
            [555]
        )
        mock_ca.CATapDescription.alloc.return_value.initStereoGlobalTapButExcludeProcesses_.assert_not_called()
    finally:
        scarecrow.audio_tap._active_handle = None


def test_create_system_tap_focus_pid_translation_failure_keeps_active_handle() -> None:
    """PID translation failure returns None and leaves _active_handle unchanged."""
    from scarecrow.audio_tap import create_system_tap

    sentinel = TapHandle(tap_id=1, aggregate_id=2, device_index=3)
    scarecrow.audio_tap._active_handle = sentinel
    mock_ca = _make_mock_ca()
    try:
        with contextlib.ExitStack() as stack:
            for _name, cm in _full_flow_patches(mock_ca, translate_return=None).items():
                stack.enter_context(cm)
            result = create_system_tap(focus_pid=9999)

        assert result is None
        assert scarecrow.audio_tap._active_handle is sentinel
        mock_ca.CATapDescription.alloc.return_value.initStereoMixdownOfProcesses_.assert_not_called()
    finally:
        scarecrow.audio_tap._active_handle = None


# ---------------------------------------------------------------------------
# list_audio_processes()
# ---------------------------------------------------------------------------


def _patch_process_table(table: dict[int, tuple[int | None, str | None, bool]]):
    """Wire up the 4 _coreaudio helpers from a {obj_id: (pid, bundle_id, running)} dict.

    Also stubs out ``_lookup_running_app_name`` to return ``None`` so tests
    exercise the bundle-ID-fallback path of ``_derive_display_name`` rather
    than depending on what ``NSRunningApplication`` returns for the test PIDs
    (which on the live system would be ``None`` anyway since the PIDs are fake).

    Returns a list of context managers (use with ExitStack).
    """
    obj_ids = list(table.keys())
    return [
        patch("scarecrow._coreaudio.get_audio_process_list", return_value=obj_ids),
        patch(
            "scarecrow._coreaudio.get_audio_process_pid",
            side_effect=lambda oid: table[oid][0],
        ),
        patch(
            "scarecrow._coreaudio.get_audio_process_bundle_id",
            side_effect=lambda oid: table[oid][1],
        ),
        patch(
            "scarecrow._coreaudio.get_audio_process_is_running_output",
            side_effect=lambda oid: table[oid][2],
        ),
        patch("scarecrow.audio_tap._lookup_running_app_name", return_value=None),
    ]


def test_list_audio_processes_filters_to_cap_8() -> None:
    """With 10 running-output processes, only the first 8 by pid asc are returned."""
    from scarecrow.audio_tap import list_audio_processes

    # 10 entries — all running_output=True with ascending PIDs
    table = {i: (i * 10, f"com.app.proc{i}", True) for i in range(1, 11)}
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    assert len(result) == 8
    # All returned should be running_output=True and sorted by PID asc
    assert all(p.is_running_output for p in result)
    assert [p.pid for p in result] == [10, 20, 30, 40, 50, 60, 70, 80]


def test_list_audio_processes_hides_silent_when_running_output_exists() -> None:
    """Silent processes are hidden entirely when ANY running-output process exists."""
    from scarecrow.audio_tap import list_audio_processes

    table = {
        101: (1000, "com.silent.a", False),
        202: (1001, "com.running.b", True),
        303: (1002, "com.silent.c", False),
        404: (999, "com.running.d", True),
    }
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    pids = [p.pid for p in result]
    # Only running-output entries, sorted by pid asc.
    # Silent entries (pid 1000, 1002) are filtered out.
    assert pids == [999, 1001]


def test_list_audio_processes_falls_back_to_silent_when_no_running_output() -> None:
    """No running-output process: silent entries are shown with `(quiet)` suffix."""
    from scarecrow.audio_tap import list_audio_processes

    table = {
        101: (1000, "com.idle.a", False),
        202: (1001, "com.idle.b", False),
    }
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    assert len(result) == 2
    # Sorted by pid asc; (quiet) suffix appended.
    assert result[0].pid == 1000
    assert result[0].display_name.endswith(" (quiet)")
    assert result[1].pid == 1001
    assert result[1].display_name.endswith(" (quiet)")


def test_list_audio_processes_display_name_from_bundle_id() -> None:
    """Bundle-ID fallback: tail dot-segment with Title-Case heuristic."""
    from scarecrow.audio_tap import list_audio_processes

    table = {
        101: (1000, "com.tinyspeck.slackmacgap", True),
        202: (1001, "us.zoom.xos", True),
    }
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    names = {p.bundle_id: p.display_name for p in result}
    assert names["com.tinyspeck.slackmacgap"] == "Slackmacgap"
    assert names["us.zoom.xos"] == "Xos"


def test_list_audio_processes_preserves_camelcase_display_name() -> None:
    """Bundle IDs whose tail already contains uppercase letters are preserved as-is."""
    from scarecrow.audio_tap import list_audio_processes

    table = {
        101: (100, "com.microsoft.VSCode", True),
        202: (101, "com.apple.WebKit.GPU", True),
    }
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    names = {p.pid: p.display_name for p in result}
    assert names[100] == "VSCode"
    assert names[101] == "GPU"


def test_list_audio_processes_uses_nsrunning_application_name() -> None:
    """When NSRunningApplication returns a name, it overrides the bundle-ID fallback."""
    from scarecrow.audio_tap import list_audio_processes

    table = {
        101: (1234, "com.apple.WebKit.GPU", True),
        202: (5678, "com.tinyspeck.slackmacgap", True),
    }
    # Configure the NSRunningApplication lookup to return real-world names.
    name_map = {1234: "Safari Graphics and Media", 5678: "Slack"}

    base = _patch_process_table(table)
    # Replace the final patch (which stubs _lookup_running_app_name) with a real lookup.
    base[-1] = patch(
        "scarecrow.audio_tap._lookup_running_app_name",
        side_effect=lambda pid: name_map.get(pid),
    )

    with contextlib.ExitStack() as stack:
        for cm in base:
            stack.enter_context(cm)
        result = list_audio_processes()

    names = {p.pid: p.display_name for p in result}
    assert names[1234] == "Safari Graphics and Media"
    assert names[5678] == "Slack"


def test_list_audio_processes_fallback_when_no_bundle_id_none() -> None:
    """Silent-fallback path with bundle_id=None: `Process {pid} (quiet)`."""
    from scarecrow.audio_tap import list_audio_processes

    table = {101: (1234, None, False)}
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    assert result[0].display_name == "Process 1234 (quiet)"


def test_list_audio_processes_fallback_when_no_bundle_id_empty() -> None:
    """Empty-string bundle_id is treated the same as None."""
    from scarecrow.audio_tap import list_audio_processes

    table = {101: (5678, "", False)}
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    assert result[0].display_name == "Process 5678 (quiet)"


def test_list_audio_processes_skips_objects_with_no_pid() -> None:
    """An obj_id whose PID lookup returns None is silently dropped."""
    from scarecrow.audio_tap import list_audio_processes

    # obj_id 202 has pid=None and should be silently dropped. All running so
    # filter shows all the rest.
    table = {
        101: (1000, "com.a", True),
        202: (None, "com.b", True),
        303: (1002, "com.c", True),
    }
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    assert len(result) == 2
    assert all(p.pid is not None for p in result)


# ---------------------------------------------------------------------------
# rebuild_system_tap()
# ---------------------------------------------------------------------------


def test_rebuild_system_tap_success_destroys_old() -> None:
    """Successful create destroys the old handle and returns the new one."""
    from scarecrow.audio_tap import rebuild_system_tap

    old_handle = TapHandle(tap_id=1, aggregate_id=2, device_index=3)
    new_handle = TapHandle(tap_id=10, aggregate_id=20, device_index=30)

    with (
        patch(
            "scarecrow.audio_tap.create_system_tap", return_value=new_handle
        ) as mock_create,
        patch("scarecrow.audio_tap.destroy_system_tap") as mock_destroy,
    ):
        result = rebuild_system_tap(old_handle, focus_pid=1234)

    assert result is new_handle
    mock_create.assert_called_once_with(focus_pid=1234)
    mock_destroy.assert_called_once_with(old_handle)


def test_rebuild_system_tap_failure_keeps_old() -> None:
    """create_system_tap returning None leaves the old handle intact."""
    from scarecrow.audio_tap import rebuild_system_tap

    old_handle = TapHandle(tap_id=1, aggregate_id=2, device_index=3)

    with (
        patch(
            "scarecrow.audio_tap.create_system_tap", return_value=None
        ) as mock_create,
        patch("scarecrow.audio_tap.destroy_system_tap") as mock_destroy,
    ):
        result = rebuild_system_tap(old_handle, focus_pid=9999)

    assert result is old_handle  # identity, not equality
    mock_create.assert_called_once_with(focus_pid=9999)
    mock_destroy.assert_not_called()


def test_rebuild_system_tap_with_none_focus_pid() -> None:
    """focus_pid=None passes through to create_system_tap unchanged (global rebuild)."""
    from scarecrow.audio_tap import rebuild_system_tap

    old_handle = TapHandle(tap_id=1, aggregate_id=2, device_index=3)
    new_handle = TapHandle(tap_id=10, aggregate_id=20, device_index=30)

    with (
        patch(
            "scarecrow.audio_tap.create_system_tap", return_value=new_handle
        ) as mock_create,
        patch("scarecrow.audio_tap.destroy_system_tap"),
    ):
        result = rebuild_system_tap(old_handle, focus_pid=None)

    assert result is new_handle
    mock_create.assert_called_once_with(focus_pid=None)


# ---------------------------------------------------------------------------
# create_system_tap() — unique aggregate name per call (CR-3 regression guard)
# ---------------------------------------------------------------------------


def test_create_system_tap_consecutive_calls_produce_different_names() -> None:
    """Two consecutive create_system_tap() calls must produce different agg_names.

    A regression that returned to a static name would let _find_sounddevice_index
    match the OLD aggregate by name during a rebuild, returning the wrong index.
    """
    from scarecrow.audio_tap import create_system_tap

    captured_names: list[str] = []

    def capture_name(_aggregate_id: int, name: str) -> int:
        captured_names.append(name)
        return 7 + len(captured_names)  # distinct device index each time

    mock_ca = _make_mock_ca()
    scarecrow.audio_tap._active_handle = None
    try:
        with contextlib.ExitStack() as stack:
            for _name, cm in _full_flow_patches(mock_ca).items():
                stack.enter_context(cm)
            # Replace _find_sounddevice_index with a side_effect that records names
            stack.enter_context(
                patch(
                    "scarecrow.audio_tap._find_sounddevice_index",
                    side_effect=capture_name,
                )
            )
            h1 = create_system_tap()
            h2 = create_system_tap()

        assert h1 is not None and h2 is not None
        assert len(captured_names) == 2, (
            "Expected exactly 2 _find_sounddevice_index calls"
        )
        assert captured_names[0] != captured_names[1], (
            f"Both calls produced the same aggregate name: {captured_names[0]!r}"
        )
    finally:
        scarecrow.audio_tap._active_handle = None


# ---------------------------------------------------------------------------
# revalidate_tap_index() — 2026-07-22 sys-audio-silence follow-up
#
# Creating the mic+tap aggregate right after the system tap can force its
# own PortAudio re-init (fresh UUID, essentially never already cached),
# which rebuilds PortAudio's ENTIRE device list — silently renumbering the
# system tap's already-resolved device_index too. revalidate_tap_index()
# re-scans by name (no re-init of its own) to catch and correct this.
# ---------------------------------------------------------------------------


def test_revalidate_returns_same_handle_when_index_still_correct() -> None:
    from scarecrow.audio_tap import revalidate_tap_index

    handle = TapHandle(
        tap_id=1, aggregate_id=2, device_index=0, device_name="Scarecrow Tap abc123"
    )

    def _query(index=None):
        if index is None:
            return [{"name": "Scarecrow Tap abc123", "max_input_channels": 2}]
        # revalidate_tap_index must only ever use the no-arg (full-list) form
        # of query_devices(). Querying by a stale/out-of-range index raises
        # PortAudioError against real sounddevice (confirmed empirically) --
        # it does not return gracefully -- so the indexed form must never be
        # called here.
        raise AssertionError("revalidate_tap_index must not query by index")

    with patch("sounddevice.query_devices", side_effect=_query):
        result = revalidate_tap_index(handle)

    assert result is handle


def test_revalidate_relocates_index_after_renumbering() -> None:
    """The core regression guard: index 1 now belongs to a DIFFERENT device
    (e.g. the freshly created mic+tap aggregate) — the tap itself moved to
    index 2. revalidate_tap_index must find it there, not trust index 1."""
    from scarecrow.audio_tap import revalidate_tap_index

    handle = TapHandle(
        tap_id=1, aggregate_id=2, device_index=1, device_name="Scarecrow Tap abc123"
    )
    # List position == device index, matching real sounddevice.query_devices()
    # semantics (enumerate() below relies on that).
    device_list = [
        {"name": "Built-in Microphone", "max_input_channels": 1},
        {"name": "Scarecrow MicTap xyz789", "max_input_channels": 3},  # now at 1
        {"name": "Scarecrow Tap abc123", "max_input_channels": 2},  # relocated to 2
    ]

    def _query(index=None):
        if index is None:
            return device_list
        raise AssertionError("revalidate_tap_index must not query by index")

    with patch("sounddevice.query_devices", side_effect=_query):
        result = revalidate_tap_index(handle)

    assert result is not None
    assert result.device_index == 2
    assert result.device_name == "Scarecrow Tap abc123"
    assert result.tap_id == handle.tap_id
    assert result.aggregate_id == handle.aggregate_id


def test_revalidate_returns_none_when_device_vanished() -> None:
    """Regression guard for the query_devices(index) hazard: a stale index
    past the end of a SHRUNKEN device list (e.g. a device unplugged in the
    window between resolution and revalidation) must degrade to None, not
    raise. Real sounddevice.query_devices(index) raises PortAudioError for
    an out-of-range index rather than returning gracefully -- confirmed
    empirically -- so query_devices is patched to match that behavior here
    instead of the no-op dict the original (buggy) version of this test used."""
    import sounddevice as sd

    from scarecrow.audio_tap import revalidate_tap_index

    handle = TapHandle(
        tap_id=1, aggregate_id=2, device_index=7, device_name="Scarecrow Tap abc123"
    )
    device_list = [{"name": "Built-in Microphone", "max_input_channels": 1}]

    def _query(index=None):
        if index is None:
            return device_list
        raise sd.PortAudioError(f"Error querying device {index}")

    with patch("sounddevice.query_devices", side_effect=_query):
        result = revalidate_tap_index(handle)

    assert result is None


# ---------------------------------------------------------------------------
# _lookup_running_app_name() — AppKit import failure degrades gracefully
# ---------------------------------------------------------------------------


def test_lookup_running_app_name_returns_none_when_appkit_missing() -> None:
    """_lookup_running_app_name returns None when AppKit cannot be imported.

    On PyObjC-slim installs the caller falls back to the bundle-ID heuristic
    instead of crashing.
    """
    import builtins

    from scarecrow.audio_tap import _lookup_running_app_name

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "AppKit":
            raise ImportError("no AppKit")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        result = _lookup_running_app_name(1234)

    assert result is None


# ---------------------------------------------------------------------------
# list_audio_processes() — running entries must NOT have (quiet) suffix
# ---------------------------------------------------------------------------


def test_list_audio_processes_running_entries_have_no_quiet_suffix() -> None:
    """Running entries must not carry the (quiet) suffix.

    Complements test_list_audio_processes_hides_silent_when_running_output_exists
    by asserting the suffix is absent (not just that silent entries are dropped).
    """
    from scarecrow.audio_tap import list_audio_processes

    table = {
        101: (1000, "com.running.app", True),
        202: (1001, "com.silent.app", False),
    }
    with contextlib.ExitStack() as stack:
        for cm in _patch_process_table(table):
            stack.enter_context(cm)
        result = list_audio_processes()

    assert len(result) == 1
    assert result[0].pid == 1000
    assert not result[0].display_name.endswith(" (quiet)"), (
        f"Running entry must not have (quiet) suffix, got: {result[0].display_name!r}"
    )
