"""Static authority and completeness guards for the lifecycle substrate."""

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from tests import python_source

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "docs" / "capture-lifecycle-owner-contract.md"
INVARIANTS = ROOT / "INVARIANTS.md"
RUNNER = ROOT / "scripts" / "run_test_suite.sh"


def _calls(source: str) -> set[str]:
    return {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


def _method(name: str) -> str:
    sources = python_source.function_sources("scarecrow/capture_executor", name)
    assert len(sources) == 1, name
    return sources[0]


def _terminal_proof(source: str) -> bool:
    calls = _calls(source)
    return {
        "_teardown_sources",
        "_terminate_batch",
        "_check_terminal_commit",
        "_retire_terminal_sources",
        "commit_resources",
    } <= calls


def contract_text() -> str:
    return CONTRACT.read_text(encoding="utf-8")


def test_contract_is_explicitly_migration_state_and_source_cited() -> None:
    # Original document disposition stays explicit; current native composition is
    # additionally checked so historical citations cannot stand in for adoption.
    native = python_source.module_text("scarecrow/native_runtime")
    assert (
        "ScarecrowHeadlessCaptureOwner" in native
        and "HeadlessCaptureExecutor" in native
    )
    source = _method("_stop_locked")
    assert _terminal_proof(source)
    assert not _terminal_proof(
        source.replace("self._terminate_batch(", "self._missing_batch_proof(")
    )
    text = contract_text()
    assert "migration contract" in text
    assert "later" in text and "phases still migrate every capture mutation" in text
    assert (
        "does not prove hardware behavior, installation, deployment, "
        "or owner acceptance" in text
    )
    assert "Current behavior (inventory, not an enforcement claim)" in text
    for source in (
        "scarecrow/app.py::ScarecrowApp",
        "scarecrow/native_runtime.py::RuntimeCoordinator",
        "scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner",
        "scarecrow/audio_plane.py::AudioPlane",
        "scarecrow/capture_rotation.py::RotationTransaction",
        "scarecrow/shutdown.py::CLEANUP_STEP_NAMES",
    ):
        assert source in text


def test_inventory_covers_every_required_operation() -> None:
    from scarecrow.capture_lifecycle import OperationKind

    required = {
        "raw-device-restart",
        "discard-quit",
        "cleanup-after-exit",
        "rotation",
        "aec-replacement",
        "device-switch",
        "topology-refresh",
        "shutdown",
    }
    tree = ast.parse(python_source.module_text("scarecrow/capture_lifecycle"))
    operation = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "OperationKind"
    )
    values = {
        node.value.value
        for node in operation.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
    }
    assert required <= values == {kind.value for kind in OperationKind}
    assert not required <= values - {"topology-refresh"}
    text = contract_text()
    for operation in (
        "Raw-device restart",
        "Discard-quit",
        "Cleanup-after-exit",
        "Rotation",
        "AEC replacement",
        "Device switch",
        "Topology refresh",
        "Native runtime owner",
    ):
        assert f"| {operation} |" in text


def test_contract_defines_single_generation_and_operation_bound_leases() -> None:
    from scarecrow.capture_lifecycle import OperationKind, OperationToken

    token = OperationToken("guard", 7, OperationKind.STOP, 1.0, 2.0)
    with pytest.raises(FrozenInstanceError):
        token.generation = 8
    runtime = python_source.module_text("scarecrow/native_runtime")
    assert "self.lifecycle = CaptureLifecycle(" in runtime
    assert "self._terminal_operation_handle = handle" in runtime
    lifecycle = python_source.module_text("scarecrow/capture_lifecycle")
    assert "self._generation += 1" in lifecycle
    assert "deadline" in lifecycle and "operation_id" in lifecycle
    assert "dispatch_operation" in _calls(runtime)
    text = contract_text()
    assert "The required singular lifecycle owner is `RuntimeCoordinator`" in text
    assert "one monotonic, process-local capture generation" in text
    assert "exactly one `(operation_id, generation)` pair" in text
    assert "only the owner may advance it" in text
    assert "Operation-ID-bound leases" in text
    for field in (
        "`operation_id`",
        "`generation`",
        "admission time",
        "deadline",
        "`preparing`",
        "`committing`",
        "`rolling-back`",
        "`quarantined`",
    ):
        assert field in text


def test_contract_defines_transaction_and_failure_clauses() -> None:
    stop = _method("_stop_locked")
    assert _terminal_proof(stop)
    assert not _terminal_proof(
        stop.replace("self._check_terminal_commit()", "self._unfenced_commit()")
    )
    retention = _method("_retain_terminal_failure")
    assert {
        "quarantine_resource",
        "_sync_resource_projection",
        "_runtime_status",
    } <= _calls(retention)
    assert 'state="quarantined"' in retention
    assert "self._terminal_error" in python_source.module_text(
        "scarecrow/capture_executor"
    )
    text = contract_text()
    for heading in (
        "### Linearization points",
        "### Commit and rollback",
        "### In-flight deadline and quarantine",
        "### Shutdown ordering",
        "### Re-entrancy and idempotency",
        "## Compatibility boundaries",
        "## Visible failure",
    ):
        assert heading in text
    for clause in (
        "Prepare creates replacement resources without mutating live slots",
        "Commit first revalidates `(operation_id, generation)`",
        "rollback stops every prepared-but-uncommitted resource",
        "Every lease has a finite, operation-specific deadline",
        "Quarantined resources are never reused, installed, or treated as closed",
        "Repeating the same request with the same operation ID joins",
        "Logs may add detail but are never the only signal",
    ):
        assert clause in text


def test_compatibility_cannot_preserve_independent_mutation() -> None:
    runtime = python_source.module_text("scarecrow/native_runtime")
    forbidden = {
        "_rebuild_generation",
        "_capture_operation_lock",
        "_rebuild_guard",
        "_rebuild_busy",
    }

    def independent(source):
        return {
            node.attr
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
        } & forbidden

    assert not independent(runtime)
    assert independent(runtime + "\nself._rebuild_generation = 1\n")
    assert "ResourceGraph()" in python_source.module_text("scarecrow/capture_executor")
    text = contract_text()
    assert "A compatibility property, setter, callback adapter, or external" in text
    assert "must not retain independent mutation" in text
    assert "remove the `_rebuild_generation` setter" in text
    assert "No compatibility setter may retain independent mutation" in text
    assert "Capture executors expose one resource graph" in text


def test_contract_maps_all_relevant_invariants_including_inv5() -> None:
    text = contract_text()
    invariants = INVARIANTS.read_text(encoding="utf-8")
    # Native INV-5 proof keeps the real marker beyond phase-1 finalize.
    finalize = python_source.function_sources("scarecrow/session", "finalize")[0]
    assert "release_active_marker" not in _calls(finalize)
    complete = _method("complete_postprocessing")
    assert "release_active_marker" in _calls(complete)
    assert 'getattr(self, "_retain_terminal_failure", None)' in _method("_run_terminal")
    for number in (1, 2, 3, 4, 5, 6, 9):
        marker = f"INV-{number}"
        assert f"| {marker} |" in text
        assert f"### {marker}" in invariants


def test_contract_test_is_registered_in_authoritative_runner() -> None:
    assert "tests/test_capture_lifecycle_contract.py" in RUNNER.read_text(
        encoding="utf-8"
    )


def test_lifecycle_and_resource_modules_do_not_construct_capture_hardware() -> None:
    banned = (
        "sounddevice",
        "scarecrow.recorder",
        "scarecrow.sys_audio",
        "SystemAudioCapture",
        "AudioRecorder",
    )
    for relative in (
        "scarecrow/capture_lifecycle.py",
        "scarecrow/capture_resources.py",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert not any(token in source for token in banned), relative


def test_runtime_exposes_one_async_admission_entrypoint_and_executor_contract() -> None:
    runtime = python_source.module_text("scarecrow/native_runtime")
    executor = python_source.module_text("scarecrow/capture_executor")
    assert "def dispatch_operation(" in runtime
    assert "self.lifecycle = CaptureLifecycle(" in runtime
    assert "class CaptureExecutor:" in executor
    assert "class ResourceGraph:" in (
        ROOT / "scarecrow/capture_resources.py"
    ).read_text(encoding="utf-8")


def test_migrated_device_and_aec_paths_have_no_local_admission_authority() -> None:
    forbidden = ("_capture_operation_lock", "_rebuild_busy", "_rebuild_guard")

    def method_sources(module: str, name: str) -> list[str]:
        sources = python_source.function_sources(module, name)
        if not sources:
            raise AssertionError(f"missing {module}::{name}")
        return sources

    native_paths = (
        "switch_input",
        "_switch_input_admitted",
        "recover_aec_if_dead",
        "_aec_tier2_replace",
    )
    for name in native_paths:
        for source in method_sources("scarecrow/capture_executor", name):
            assert not any(token in source for token in forbidden), name

    native = python_source.module_text("scarecrow/capture_executor")
    assert "dispatch_capture_operation" in native
    assert "_rebuild_generation" not in native
    altered = (
        method_sources("scarecrow/capture_executor", "switch_input")[0]
        + "\nself._rebuild_guard = True\n"
    )
    assert any(token in altered for token in forbidden)
