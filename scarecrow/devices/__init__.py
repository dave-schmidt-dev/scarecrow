"""Shared device identity, input switching and recorder-refresh functions."""

from __future__ import annotations

from .identity import _BT_KEYWORDS as _BT_KEYWORDS
from .identity import DeviceTopology as DeviceTopology
from .identity import _output_only_device_names as _output_only_device_names
from .identity import find_input_index_by_name as find_input_index_by_name
from .identity import input_device_uid as input_device_uid
from .identity import is_bluetooth_input as is_bluetooth_input
from .identity import log as log
from .identity import snapshot_device_topology as snapshot_device_topology
from .switching import DeviceRefreshResult as DeviceRefreshResult
from .switching import InputSwitchResult as InputSwitchResult
from .switching import device_name as device_name
from .switching import refresh_devices as refresh_devices
from .switching import start_input_device as start_input_device
from .switching import switch_input_device as switch_input_device

__all__ = [
    "_BT_KEYWORDS",
    "DeviceRefreshResult",
    "DeviceTopology",
    "InputSwitchResult",
    "_output_only_device_names",
    "device_name",
    "find_input_index_by_name",
    "input_device_uid",
    "is_bluetooth_input",
    "log",
    "refresh_devices",
    "snapshot_device_topology",
    "start_input_device",
    "switch_input_device",
]
