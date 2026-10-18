"""Third-party telemetry stays on the machine (PYANNOTE-TELEMETRY).

pyannote 4 builds an OTLP exporter to otel.pyannote.ai when its telemetry
module is imported and posts usage metrics every minute unless
``PYANNOTE_METRICS_ENABLED`` is "false" at that import. Each check runs in a
fresh interpreter with a scrubbed environment, because the test interpreter
has already imported ``scarecrow`` and possibly pyannote.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

from scarecrow import TELEMETRY_OFF_ENV
from scarecrow.voice_inference_supervisor import child_environment

_TELEMETRY_PREFIXES = ("PYANNOTE_", "OTEL_", "HF_HUB_DISABLE_TELEMETRY")


def _scrubbed_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_TELEMETRY_PREFIXES)}
    env.update(extra)
    return env


def _run(code: str, env: dict[str, str], timeout: int = 120) -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


_IMPORT_PROBE = """
    import json, os, sys
    import {module}
    print(json.dumps({{
        "env": {{k: os.environ.get(k) for k in {keys!r}}},
        "pyannote_loaded": any(m.startswith("pyannote") for m in sys.modules),
    }}))
"""


def _probe_import(module: str, env: dict[str, str]) -> dict:
    return _run(
        _IMPORT_PROBE.format(module=module, keys=sorted(TELEMETRY_OFF_ENV)), env
    )


def test_package_import_disables_telemetry_before_pyannote_loads() -> None:
    result = _probe_import("scarecrow", _scrubbed_env())

    assert result["env"] == TELEMETRY_OFF_ENV
    assert result["pyannote_loaded"] is False


def test_inherited_opt_in_is_overridden() -> None:
    env = _scrubbed_env(
        PYANNOTE_METRICS_ENABLED="true",
        OTEL_SDK_DISABLED="false",
        HF_HUB_DISABLE_TELEMETRY="0",
    )

    result = _probe_import("scarecrow", env)

    assert result["env"] == TELEMETRY_OFF_ENV


def test_bridge_entry_disables_telemetry_before_pyannote_loads() -> None:
    result = _probe_import("scarecrow.native_bridge", _scrubbed_env())

    assert result["env"] == TELEMETRY_OFF_ENV
    assert result["pyannote_loaded"] is False


def test_inference_child_with_allowlisted_env_disables_telemetry() -> None:
    """The voice inference child gets an allowlisted env that drops these keys."""
    env = child_environment(_scrubbed_env(PYANNOTE_METRICS_ENABLED="true"))
    assert "PYANNOTE_METRICS_ENABLED" not in env

    result = _probe_import("scarecrow.voice_inference_worker", env)

    assert result["env"] == TELEMETRY_OFF_ENV
    assert result["pyannote_loaded"] is False


def test_pyannote_exporter_never_exports() -> None:
    """No metric reaches pyannote's OTLP exporter, even after a forced opt-in.

    The exporter's ``export`` is replaced before any tracking call and every
    socket connect fails, so a regression cannot post from the test run.
    ``force_flush`` covers the periodic path; ``shutdown`` covers the atexit
    flush pyannote's ``MeterProvider`` registers.
    """
    code = """
        import json, os, socket, types

        connects = []

        def refuse(self, address):
            connects.append(repr(address))
            raise OSError("network disabled in test")

        socket.socket.connect = refuse

        import scarecrow  # noqa: F401
        import pyannote.audio.telemetry.metrics as m

        exports = []
        m.exporter.export = lambda *a, **k: exports.append(1)
        enabled_at_import = m.is_metrics_enabled()

        fake = types.SimpleNamespace(_otel_origin="test", _otel_name="test")
        m.track_model_init(fake)
        m.track_pipeline_init(fake)
        # Defence in depth: OTEL_SDK_DISABLED keeps instruments no-ops even if
        # something flips pyannote's own switch back on after import.
        os.environ["PYANNOTE_METRICS_ENABLED"] = "true"
        m.track_model_init(fake)
        m.track_pipeline_init(fake)
        m.provider.force_flush()
        m.provider.shutdown()
        print(json.dumps({
            "enabled_at_import": enabled_at_import,
            "meter": type(m.meter).__name__,
            "exports": len(exports),
            "connects": connects,
        }))
    """

    result = _run(code, _scrubbed_env(), timeout=300)

    assert result["enabled_at_import"] is False
    assert result["meter"] == "NoOpMeter"
    assert result["exports"] == 0
    assert result["connects"] == []
