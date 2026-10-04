"""Pure four-role projection from injected selections and evidence."""

import math
from collections.abc import Mapping

from .types import ComponentRole, ComponentRow, Identity, Observation, ReadinessState


class ComponentInventory:
    """Does not inspect config, caches, dependencies, or any running service."""

    def __init__(self, configured: Mapping[ComponentRole, Identity] | None = None):
        self.configured = dict(configured or {})
        if not self.configured.keys() <= set(ComponentRole):
            raise ValueError("Unknown component role")

    def rows(
        self,
        observations: Mapping[ComponentRole, Observation],
        *,
        now: float,
        max_age: float,
    ) -> tuple[ComponentRow, ...]:
        """Expire evidence independently of configuration and asset presence."""
        if not math.isfinite(now) or not math.isfinite(max_age) or max_age <= 0:
            raise ValueError("Invalid freshness clock or age")
        rows = []
        for role in ComponentRole:
            observation = observations.get(role)
            state = ReadinessState.UNKNOWN
            if observation is not None:
                if observation.role != role:
                    raise ValueError("Observation role mismatch")
                stamps = [observation.observed_at]
                stamps.extend(
                    evidence.observed_at
                    for evidence in (observation.asset, observation.runtime)
                    if evidence is not None
                )
                state = observation.state
                if any(stamp > now for stamp in stamps):
                    state = ReadinessState.ERROR
                elif any(now - stamp > max_age for stamp in stamps):
                    state = ReadinessState.STALE
                elif state == ReadinessState.LOADED and observation.runtime is None:
                    state = ReadinessState.UNKNOWN
            rows.append(
                ComponentRow(role, self.configured.get(role), state, observation)
            )
        return tuple(rows)
