"""Synthetic observations only: no installed models, daemon, or hardware access."""

import asyncio
import math
from pathlib import Path

import pytest

from scarecrow.components import (
    ComponentInventory,
    ComponentRole,
    Evidence,
    Identity,
    Observation,
    ReadinessService,
    ReadinessState,
)

ROLE = ComponentRole.TRANSCRIPTION
NOW = 100.0


def observed(role=ROLE, state=ReadinessState.UNKNOWN, **kwargs):
    return Observation(role, state, NOW, "synthetic observer", **kwargs)


def project(observation, *, now=NOW):
    return ComponentInventory({ROLE: Identity("configured-A")}).rows(
        {ROLE: observation}, now=now, max_age=10
    )[0]


class FakeProbe:
    def __init__(self, state=ReadinessState.UNKNOWN):
        self.state = state
        self.calls = []

    async def observe(self, role):
        self.calls.append(role)
        return observed(role, self.state)


class ResistantProbe:
    """Ignores the first cancellation; explicit release keeps teardown hermetic."""

    def __init__(self):
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.calls = []

    async def observe(self, role):
        self.calls.append(role)
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await self.release.wait()
        return observed(
            role,
            ReadinessState.LOADED,
            runtime=Evidence(Identity("late-runtime"), "synthetic load receipt", NOW),
        )

    async def finish(self, service):
        self.release.set()
        await asyncio.gather(*service._pending.values(), return_exceptions=True)


def test_exact_four_roles_without_default_selections_or_observations():
    rows = ComponentInventory().rows({}, now=NOW, max_age=10)
    assert [row.role for row in rows] == list(ComponentRole)
    assert [row.role.engine for row in rows] == [
        "Parakeet STT",
        "pyannote",
        "WeSpeaker",
        "Gemma GGUF",
    ]
    assert all(row.configured is None for row in rows)
    assert all(row.state == ReadinessState.UNKNOWN for row in rows)
    assert all(row.loaded_identity is None for row in rows)


def test_three_independent_identities_and_explicit_runtime_metadata():
    asset = Evidence(Identity("asset-B", location="synthetic/asset"), "asset hash", NOW)
    runtime = Evidence(
        Identity(
            "runtime-C",
            revision="pinned",
            runtime="fake",
            format="GGUF",
            quantization="synthetic",
            verified_size_bytes=42,
            verified_license="fixture",
        ),
        "runtime load receipt",
        NOW,
    )
    row = project(observed(state=ReadinessState.LOADED, asset=asset, runtime=runtime))
    assert row.configured.model_id == "configured-A"
    assert row.observation.asset.identity.model_id == "asset-B"
    assert row.loaded_identity.model_id == "runtime-C"
    assert row.loaded_identity.verified_size_bytes == 42
    assert row.observation.runtime.source == "runtime load receipt"
    assert row.observation.runtime.observed_at == NOW


def test_configuration_and_asset_cannot_establish_loaded_identity():
    asset = Evidence(Identity("cached-model"), "synthetic asset inspection", NOW)
    row = project(observed(state=ReadinessState.LOADED, asset=asset))
    assert row.state == ReadinessState.UNKNOWN
    assert row.loaded_identity is None
    assert row.observation.asset == asset


@pytest.mark.parametrize("state", list(ReadinessState))
def test_distinct_actionable_states(state):
    kwargs = {}
    if state == ReadinessState.MISSING_DEPENDENCY:
        kwargs["dependency"] = "synthetic-package"
    if state == ReadinessState.LOADED:
        kwargs["runtime"] = Evidence(Identity("explicit"), "load receipt", NOW)
    row = project(observed(state=state, **kwargs))
    assert row.state == state
    assert row.action == state.action
    assert len({value.action for value in ReadinessState}) == len(ReadinessState)


@pytest.mark.parametrize("kind", ["status", "asset", "runtime"])
def test_stale_evidence_is_not_current_loaded_identity(kind):
    runtime = Evidence(Identity("runtime"), "runtime receipt", NOW)
    asset = Evidence(Identity("asset"), "asset receipt", NOW)
    stamp = NOW
    if kind == "status":
        stamp -= 11
    elif kind == "asset":
        asset = Evidence(asset.identity, asset.source, NOW - 11)
    else:
        runtime = Evidence(runtime.identity, runtime.source, NOW - 11)
    row = project(
        Observation(ROLE, ReadinessState.LOADED, stamp, "fake", asset, runtime)
    )
    assert row.state == ReadinessState.STALE
    assert row.loaded_identity is None
    assert row.observation.runtime == runtime  # Preserve historical evidence visibly.


def test_time_expiry_and_future_observations_fail_closed():
    observation = observed(
        state=ReadinessState.LOADED,
        runtime=Evidence(Identity("runtime"), "receipt", NOW),
    )
    assert project(observation, now=NOW + 11).state == ReadinessState.STALE
    assert project(observation, now=NOW - 1).state == ReadinessState.ERROR
    assert project(observation, now=NOW - 1).loaded_identity is None


@pytest.mark.parametrize(
    "factory",
    [
        lambda: Identity("x" * 513),
        lambda: Identity(""),
        lambda: Identity("x", verified_size_bytes=-1),
        lambda: Evidence(Identity("x"), "", NOW),
        lambda: observed(state=ReadinessState.MISSING_DEPENDENCY),
        lambda: Observation(ROLE, ReadinessState.UNKNOWN, math.nan, "fake"),
        lambda: Observation(ROLE, ReadinessState.UNKNOWN, NOW, "x" * 513),
    ],
)
def test_invalid_or_oversized_evidence_is_rejected(factory):
    with pytest.raises((ValueError, TypeError)):
        factory()


@pytest.mark.parametrize("deadline", [0, -1, math.inf, math.nan, 31])
def test_invalid_deadline_rejected(deadline):
    with pytest.raises(ValueError):
        ReadinessService(ComponentInventory(), FakeProbe(), deadline=deadline)


async def test_refresh_is_concurrent_observation_only_and_four_results():
    probe = FakeProbe()
    service = ReadinessService(ComponentInventory(), probe, clock=lambda: NOW)
    rows = await service.refresh()
    assert probe.calls == list(ComponentRole)
    assert len(rows) == 4
    assert service.outstanding_count == 0
    assert all(row.state == ReadinessState.UNKNOWN for row in rows)


async def test_errors_and_wrong_role_are_bounded_without_service_payloads():
    class FaultyProbe:
        async def observe(self, role):
            if role == ROLE:
                raise RuntimeError("synthetic service diagnostic")
            return observed(ROLE)

    service = ReadinessService(ComponentInventory(), FaultyProbe(), clock=lambda: NOW)
    rows = await service.refresh()
    assert all(row.state == ReadinessState.ERROR for row in rows)
    assert all(row.observation.source == "readiness coordinator" for row in rows)


async def test_timeout_cannot_wait_for_cancellation_or_accumulate_probes():
    probe = ResistantProbe()
    service = ReadinessService(
        ComponentInventory(), probe, deadline=0.01, clock=lambda: NOW
    )
    ticks = []

    async def capture_surrogate():
        for _ in range(10):
            ticks.append(True)
            await asyncio.sleep(0.002)

    try:
        refresh = asyncio.create_task(service.refresh())
        await capture_surrogate()
        assert refresh.done()  # Deadline did not await cancellation acknowledgement.
        assert len(ticks) == 10
        assert all(row.state == ReadinessState.TIMEOUT for row in refresh.result())
        for _ in range(20):
            assert all(
                row.state == ReadinessState.TIMEOUT for row in await service.refresh()
            )
        assert service.outstanding_count == 4
        assert len(probe.calls) == 4
    finally:
        await probe.finish(service)
    assert all(row.loaded_identity is None for row in service.rows)
    rows = await service.refresh()
    assert all(row.loaded_identity.model_id == "late-runtime" for row in rows)


async def test_superseded_generation_never_publishes_old_loaded_results():
    probe = ResistantProbe()
    service = ReadinessService(
        ComponentInventory(), probe, deadline=0.2, clock=lambda: NOW
    )
    first = asyncio.create_task(service.refresh())
    await probe.started.wait()
    second = await service.refresh()
    assert service.generation == 2
    assert all(row.state == ReadinessState.TIMEOUT for row in second)
    await probe.finish(service)
    await first
    assert all(row.state == ReadinessState.TIMEOUT for row in service.rows)
    assert all(row.loaded_identity is None for row in service.rows)


async def test_cancelled_refresh_invalidates_generation_and_does_not_publish():
    probe = ResistantProbe()
    service = ReadinessService(ComponentInventory(), probe, clock=lambda: NOW)
    task = asyncio.create_task(service.refresh())
    await probe.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await probe.finish(service)
    assert all(row.state == ReadinessState.UNKNOWN for row in service.rows)


def test_candidate_source_and_canonical_manifest_registration():
    import scarecrow.components

    root = Path(__file__).resolve().parents[1]
    assert Path(scarecrow.components.__file__).resolve().is_relative_to(root)
    runner = (root / "scripts/run_test_suite.sh").read_text()
    manifest = runner.split("TEST_FILES=(", 1)[1].split(")", 1)[0].split()
    assert manifest.count("tests/test_component_readiness.py") == 1
