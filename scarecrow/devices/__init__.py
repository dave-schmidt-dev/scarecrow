"""Audio-device resolution and refresh — free functions + result dataclasses.

Owns the pure PortAudio/CoreAudio resolvers ``ScarecrowApp`` used to re-derive
device identity across a PortAudio device-table cycle (a Bluetooth
unplug/replug renumbers every index, so identity must be re-resolved by
*name*, not index) plus the two off-loop worker-thread bodies that rebuild
recorders after a device switch or a stale-topology refresh.

Extracted from ``scarecrow/app.py`` (Phase 4 of the ScarecrowApp
decomposition — see
``~/Documents/Projects/.plans/scarecrow/scarecrowapp-decomposition-2026-07-18.md``
and ``scarecrowapp-decomposition-2026-07-18-tasks.md`` Task 4.1). Behavior-
preserving over Phase 3 (``batching.py``, commit ``3076aa5``): every function
body is a verbatim (or near-verbatim, where explicitly noted) port of the
app.py method it replaces — see each docstring for the exact origin line
ranges.

Textual-free (pipeline.py-style free-function module, NOT a stateful
class): the only scarecrow-internal, always-real import is
``scarecrow.recorder.AudioRecorder`` (constructed by ``switch_input_device``);
``scarecrow._coreaudio`` is imported at call time inside
``snapshot_device_topology`` (matching the app.py method's own local import,
and letting tests patch ``scarecrow._coreaudio.list_device_ids`` unchanged).
``sounddevice`` is likewise imported at call time inside ``refresh_devices``
(never at module level) so a test's ``sys.modules["sounddevice"]`` patch
takes effect. ``Config``/``SystemAudioCapture`` are imported only under
``TYPE_CHECKING`` for type hints — this module never touches Textual, an
App, or a reactive.

Push-per-call DI: every function takes its dependencies (recorders, config,
the pending-futures snapshot, and — for ``refresh_devices`` — a
``build_recorders`` callable) as arguments. Nothing is held across calls;
``ScarecrowApp`` keeps ALL state (``_ca_device_count``, ``_rotation_pending``,
``_audio_recorder``, ``_sys_capture``, ``_mic_device_id``, ...) and the
on-loop ``_done``/``_err`` appliers that mutate it. ``_run_teardown_off_loop``
stays the sole off-loop dispatch chokepoint (INV-3) — this module supplies
only the blocking bodies that already ran on a worker thread pre-extraction.
"""

from __future__ import annotations

import contextlib  # noqa: F401
import logging  # noqa: F401
import time  # noqa: F401
from collections.abc import Callable  # noqa: F401
from dataclasses import dataclass  # noqa: F401
from datetime import datetime  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING  # noqa: F401

from scarecrow import audio_plane, capture, capture_aec, capture_factories  # noqa: F401
from scarecrow.capture_devices import DeviceRebuildTransaction  # noqa: F401
from scarecrow.capture_factories import CaptureFactories  # noqa: F401
from scarecrow.capture_lifecycle import (  # noqa: F401
    OperationKind,
    _dispatch_rebuild_operation,
)

from .identity import _BT_KEYWORDS as _BT_KEYWORDS
from .identity import DeviceTopology as DeviceTopology
from .identity import _output_only_device_names as _output_only_device_names
from .identity import find_input_index_by_name as find_input_index_by_name
from .identity import is_bluetooth_input as is_bluetooth_input
from .identity import log as log
from .identity import snapshot_device_topology as snapshot_device_topology
from .loss_watchdog import _check_device_loss as _check_device_loss
from .loss_watchdog import check_device_loss as check_device_loss
from .switch_dispatch import _runtime_input_devices as _runtime_input_devices
from .switch_dispatch import (
    _switch_input_device_for_app as _switch_input_device_for_app,
)
from .switch_dispatch import runtime_input_devices as runtime_input_devices
from .switch_dispatch import runtime_switch_input as runtime_switch_input
from .switch_dispatch import switch_input_device_for_app as switch_input_device_for_app
from .switching import DeviceRefreshResult as DeviceRefreshResult
from .switching import InputSwitchResult as InputSwitchResult
from .switching import device_name as device_name
from .switching import refresh_devices as refresh_devices
from .switching import start_input_device as start_input_device
from .switching import switch_input_device as switch_input_device
from .topology_refresh import (
    _sync_audio_devices_if_stale as _sync_audio_devices_if_stale,
)
from .topology_refresh import sync_audio_devices_if_stale as sync_audio_devices_if_stale

__all__ = [
    "_BT_KEYWORDS",
    "DeviceRefreshResult",
    "DeviceTopology",
    "InputSwitchResult",
    "_check_device_loss",
    "_output_only_device_names",
    "_runtime_input_devices",
    "_switch_input_device_for_app",
    "_sync_audio_devices_if_stale",
    "check_device_loss",
    "device_name",
    "find_input_index_by_name",
    "is_bluetooth_input",
    "log",
    "refresh_devices",
    "runtime_input_devices",
    "runtime_switch_input",
    "snapshot_device_topology",
    "start_input_device",
    "switch_input_device",
    "switch_input_device_for_app",
    "sync_audio_devices_if_stale",
]
