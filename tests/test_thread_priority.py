"""Capture threads run at the highest unprivileged macOS QoS class."""

from __future__ import annotations

import ctypes
import sys
import threading

import pytest

from scarecrow import thread_priority

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS QoS only")


def _current_qos() -> int:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    libc.pthread_self.restype = ctypes.c_void_p
    libc.pthread_get_qos_class_np.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_int),
    ]
    qos, relative = ctypes.c_uint(), ctypes.c_int()
    libc.pthread_get_qos_class_np(
        libc.pthread_self(), ctypes.byref(qos), ctypes.byref(relative)
    )
    return qos.value


def _on_new_thread(fn):
    result = {}
    thread = threading.Thread(target=lambda: result.update(value=fn()))
    thread.start()
    thread.join()
    return result["value"]


def test_capture_thread_gets_user_interactive_qos() -> None:
    def run():
        before = _current_qos()
        applied = thread_priority.raise_current_thread_for_capture()
        return before, applied, _current_qos()

    before, applied, after = _on_new_thread(run)
    assert applied is True
    assert before != thread_priority.QOS_CLASS_USER_INTERACTIVE
    assert after == thread_priority.QOS_CLASS_USER_INTERACTIVE


def test_raise_only_affects_the_calling_thread() -> None:
    _on_new_thread(thread_priority.raise_current_thread_for_capture)
    assert _on_new_thread(_current_qos) != thread_priority.QOS_CLASS_USER_INTERACTIVE
