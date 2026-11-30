"""Raise the scheduling priority of threads that keep a live recording intact.

macOS schedules by quality-of-service (QoS) class. A Python thread starts at the
process default, so under heavy machine load (builds, test runs, indexing) the
recording's echo-cancellation thread can starve and its bounded queue drops
audio. ``USER_INTERACTIVE`` is the highest class an unprivileged thread may
request; it needs no entitlement and does not change the process's priority.
"""

from __future__ import annotations

import ctypes
import logging
import sys

log = logging.getLogger(__name__)

# <sys/qos.h>
QOS_CLASS_USER_INTERACTIVE = 0x21


def raise_current_thread_for_capture() -> bool:
    """Give the calling thread the highest unprivileged QoS class.

    Returns:
        True when the class was applied, False on other platforms or failure.
        A failure is logged and never raised: recording continues at the
        default priority.
    """
    if sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        set_qos = libc.pthread_set_qos_class_self_np
        set_qos.argtypes = [ctypes.c_uint, ctypes.c_int]
        set_qos.restype = ctypes.c_int
        rc = set_qos(QOS_CLASS_USER_INTERACTIVE, 0)
    except (OSError, AttributeError):
        log.warning("Could not raise capture thread priority", exc_info=True)
        return False
    if rc != 0:
        log.warning("Could not raise capture thread priority: rc=%d", rc)
        return False
    return True
