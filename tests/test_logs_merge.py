"""scripts/logs.py merges the app, bridge and supervisor logs on one UTC clock."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import logs  # noqa: E402

NOW = datetime(2026, 10, 18, 18, 0, tzinfo=UTC)


def _write(directory: Path, name: str, *lines: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text("".join(f"{line}\n" for line in lines))


def _fixture(tmp_path: Path) -> tuple[Path, Path]:
    app, bridge = tmp_path / "app", tmp_path / "bridge"
    _write(app, "scarecrow.log.1", "2026-10-18T17:00:00.000Z INFO  [ui] launched")
    _write(
        app,
        "scarecrow.log",
        "2026-10-18T17:30:00.500Z WARN  [bridge] "
        "phase=heartbeat error=heartbeat-timeout",
    )
    _write(
        bridge,
        "scarecrow-bridge.log",
        "2026-10-18T17:30:00.200Z ERROR [worker:7] "
        "scarecrow.native_runtime start failed",
        "Traceback (most recent call last):",
        "ValueError: boom",
        "2026-10-18T17:45:00.000Z INFO  [worker:7] scarecrow.native_bridge ready",
    )
    _write(
        bridge,
        "scarecrow-bridge-supervisor.log",
        "2026-10-18T17:30:00.300Z INFO  [supervisor:6] "
        "scarecrow.native_bridge worker exited",
    )
    return app, bridge


def test_merge_orders_every_source_and_rotation_by_utc_and_keeps_tracebacks(tmp_path):
    app, bridge = _fixture(tmp_path)
    records = logs.collect(app, bridge, ["app", "bridge", "supervisor"])
    assert [(r.source, r.line.message) for r in records] == [
        ("app", "launched"),
        ("bridge", "start failed"),
        ("supervisor", "worker exited"),
        ("app", "phase=heartbeat error=heartbeat-timeout"),
        ("bridge", "ready"),
    ]
    assert records[1].continuation == [
        "Traceback (most recent call last):",
        "ValueError: boom",
    ]
    assert logs.render(records[1]).splitlines() == [
        "2026-10-18T17:30:00.200Z ERROR bridge     [worker:7] scarecrow.native_runtime "
        "start failed",
        "    Traceback (most recent call last):",
        "    ValueError: boom",
    ]


def test_legacy_local_time_lines_sort_by_their_utc_instant(tmp_path):
    bridge = tmp_path / "bridge"
    local = datetime(2026, 10, 18, 17, 30, 0, 250000, tzinfo=UTC).astimezone()
    legacy_stamp = local.strftime("%Y-%m-%d %H:%M:%S,250")
    _write(
        bridge,
        "scarecrow-bridge.log.1",
        f"{legacy_stamp} scarecrow.batch_jobs.core WARNING Slow old line",
    )
    app, bridge = _fixture(tmp_path)
    records = logs.collect(app, bridge, ["bridge", "supervisor"])
    assert [r.line.message for r in records] == [
        "start failed",
        "Slow old line",
        "worker exited",
        "ready",
    ]


def test_cli_filters_by_since_level_and_source(tmp_path, capsys):
    app, bridge = _fixture(tmp_path)
    argv = ["--app-dir", str(app), "--bridge-dir", str(bridge)]
    assert logs.main([*argv, "--since", "40m", "--level", "WARN"], now=NOW) == 0
    out = capsys.readouterr().out.splitlines()
    assert [line.split()[2] for line in out if not line.startswith(" ")] == [
        "bridge",
        "app",
    ]
    assert logs.main([*argv, "--source", "supervisor"], now=NOW) == 0
    out = capsys.readouterr().out
    assert "worker exited" in out
    assert "launched" not in out


def test_rotations_are_read_oldest_first(tmp_path):
    for name in ("x.log", "x.log.1", "x.log.2", "x.log.bak"):
        (tmp_path / name).write_text("")
    assert [p.name for p in logs.rotated_files(tmp_path, "x.log")] == [
        "x.log.2",
        "x.log.1",
        "x.log",
    ]
