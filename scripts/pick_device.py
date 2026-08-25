#!/usr/bin/env python3
"""Resolve the one paired iOS device, or name the candidates and fail.

`devicectl list devices` lists paired devices; its tunnelState is unreliable as
a liveness signal because the tunnel is raised on demand. So the only safe
auto-selection is "exactly one device is paired".
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    try:
        with open(sys.argv[1]) as handle:
            devices = json.load(handle)["result"]["devices"]
    except (OSError, ValueError, KeyError, IndexError):
        devices = []

    if len(devices) == 1:
        print(devices[0]["identifier"])
        return 0

    print(f"Pass a device UDID: {len(devices)} devices are paired.", file=sys.stderr)
    for device in devices:
        name = device.get("deviceProperties", {}).get("name", "?")
        print(f"  {device['identifier']}  {name}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
