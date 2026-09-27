"""
Capture the real soundfile module, then install sounddevice/soundfile mocks into
sys.modules before any Scarecrow import can open a real audio device; first in modules
so the facade runs it before any other part imports Scarecrow.
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# Import real soundfile NOW — before the mock is installed — so load_wav can
# use it directly without any sys.modules surgery at runtime.
# ---------------------------------------------------------------------------

try:
    import soundfile as _real_soundfile
except ImportError:
    _real_soundfile = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Mock audio I/O before importing Scarecrow so we don't open real devices.
# soundfile must already be imported above first so the mock doesn't shadow it.
# ---------------------------------------------------------------------------

_mock_sd = MagicMock()
_mock_sf = MagicMock()
sys.modules["sounddevice"] = _mock_sd
sys.modules["soundfile"] = _mock_sf
