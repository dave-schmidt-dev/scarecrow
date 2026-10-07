"""Independent component root/settings setup and production composition."""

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


def production_component_configuration(project_root=None, state_root=None):
    """Build the native bridge's passive readiness and selected-GGUF services."""
    from scarecrow.components import ComponentInventory, ReadinessService
    from scarecrow.components.settings_store import SettingsStore
    from scarecrow.native_runtime.production_components import (
        InstalledDependencyProbe,
        NativeSummarizerProcessingOwner,
    )

    project = Path(
        project_root
        or os.environ.get("SCARECROW_COMPONENT_PROJECT_ROOT")
        or Path(__file__).resolve().parents[2]
    )
    state = Path(
        state_root
        or os.environ.get("SCARECROW_COMPONENT_STATE_ROOT")
        or project / ".state" / "components"
    )
    settings = SettingsStore(project_root=project, state_root=state)
    readiness = ReadinessService(ComponentInventory(), InstalledDependencyProbe())
    return readiness, settings, NativeSummarizerProcessingOwner()
