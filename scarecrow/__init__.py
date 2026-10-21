"""Scarecrow — native recording runtime and maintenance CLI."""

import os

__version__ = "4.0.0"

# Scarecrow is local-only: no third-party library may report usage off the
# machine. pyannote 4 builds an OTLP exporter to otel.pyannote.ai at import
# and posts metrics (file duration, speaker counts) unless
# PYANNOTE_METRICS_ENABLED is "false" when it is first imported. Every entry
# point (bridge, inference children with allowlisted envs, maintenance CLI)
# imports this package first, so the switch is set here, before any pyannote
# import. Values are forced, not defaulted: an inherited opt-in does not win.
TELEMETRY_OFF_ENV = {
    "PYANNOTE_METRICS_ENABLED": "false",
    "OTEL_SDK_DISABLED": "true",
    "HF_HUB_DISABLE_TELEMETRY": "1",
}


def disable_third_party_telemetry() -> None:
    """Force pyannote, OpenTelemetry and Hugging Face Hub telemetry off."""
    os.environ.update(TELEMETRY_OFF_ENV)


disable_third_party_telemetry()
