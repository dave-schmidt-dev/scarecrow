"""Independent component root/settings setup; never creates a processing owner."""

from __future__ import annotations

import os
from pathlib import Path


def configure_components(runtime, service, settings, owner, project_root, state_root):
    """Bind injected settings or explicit roots without scanning or reading assets."""
    if settings is None:
        project = project_root or os.environ.get("SCARECROW_COMPONENT_PROJECT_ROOT")
        state = state_root or os.environ.get("SCARECROW_COMPONENT_STATE_ROOT")
        if project is not None and state is not None:
            from scarecrow.components.settings_store import SettingsStore

            settings = SettingsStore(project_root=Path(project), state_root=Path(state))
    runtime._init_components(service, settings, owner)
