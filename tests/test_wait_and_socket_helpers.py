"""Shared polling and short-socket helpers in tests/helpers.py."""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import tempfile
import time
from pathlib import Path

import pytest

from tests.helpers import (
    AF_UNIX_PATH_MAX,
    short_socket_dir,
    timeout_scale,
    wait_until,
    wait_until_async,
)


def test_wait_until_returns_the_first_truthy_value() -> None:
    values = iter([0, None, "ready"])
    assert wait_until(lambda: next(values), timeout=1, interval=0) == "ready"


def test_wait_until_raises_with_message_after_deadline() -> None:
    started = time.monotonic()
    with pytest.raises(AssertionError, match=r"worker idle \(after 0.05s\)"):
        wait_until(lambda: False, timeout=0.05, message="worker idle")
    assert time.monotonic() - started >= 0.05


def test_timeout_scale_stretches_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCARECROW_TEST_TIMEOUT_SCALE", "3")
    assert timeout_scale() == 3
    with pytest.raises(AssertionError, match=r"after 0.06s"):
        wait_until(lambda: False, timeout=0.02)


@pytest.mark.parametrize("raw", ["0", "-2", "nan", "inf", "slow"])
def test_invalid_timeout_scale_is_rejected(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("SCARECROW_TEST_TIMEOUT_SCALE", raw)
    with pytest.raises(ValueError):
        wait_until(lambda: True)


def test_unset_timeout_scale_is_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCARECROW_TEST_TIMEOUT_SCALE", raising=False)
    assert timeout_scale() == 1.0


def test_wait_until_async_yields_to_the_event_loop() -> None:
    async def scenario() -> str:
        state = {"done": False}

        async def finish() -> None:
            await asyncio.sleep(0.01)
            state["done"] = True

        task = asyncio.create_task(finish())
        await wait_until_async(lambda: state["done"], timeout=1)
        await task
        with pytest.raises(AssertionError, match="never"):
            await wait_until_async(lambda: False, timeout=0.02, message="never")
        return "ok"

    assert asyncio.run(scenario()) == "ok"


def test_short_socket_dir_skips_a_scratch_path_that_is_too_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep = tmp_path / ("d" * 90)
    deep.mkdir()
    monkeypatch.setenv("SCARECROW_TEST_SCRATCH", str(deep))
    directory = short_socket_dir(name_budget=16)
    try:
        assert not directory.is_relative_to(deep)
        assert directory.stat().st_mode & 0o777 == 0o700
        assert directory.stat().st_uid == os.geteuid()
    finally:
        shutil.rmtree(directory)


def test_short_socket_dir_prefers_a_short_enough_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = Path(tempfile.mkdtemp(prefix="scs-"))
    try:
        monkeypatch.setenv("SCARECROW_TEST_SCRATCH", str(scratch))
        directory = short_socket_dir(name_budget=16)
        assert directory.parent == scratch
    finally:
        shutil.rmtree(scratch)


def test_socket_fixture_binds_a_real_unix_socket(short_socket_dir: Path) -> None:
    path = short_socket_dir / "bridge.sock"
    assert len(os.fsencode(str(path))) < AF_UNIX_PATH_MAX
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(path))
        assert path.exists()
    finally:
        server.close()
