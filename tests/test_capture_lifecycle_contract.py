"""Static authority and completeness guards for the lifecycle substrate."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "docs" / "capture-lifecycle-owner-contract.md"
INVARIANTS = ROOT / "INVARIANTS.md"
RUNNER = ROOT / "scripts" / "run_test_suite.sh"


def contract_text() -> str:
    return CONTRACT.read_text(encoding="utf-8")


def test_contract_is_explicitly_migration_state_and_source_cited() -> None:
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
    text = contract_text()
    assert "A compatibility property, setter, callback adapter, or external" in text
    assert "must not retain independent mutation" in text
    assert "remove the `_rebuild_generation` setter" in text
    assert "No compatibility setter may retain independent mutation" in text
    assert "Capture executors expose one resource graph" in text


def test_contract_maps_all_relevant_invariants_including_inv5() -> None:
    text = contract_text()
    invariants = INVARIANTS.read_text(encoding="utf-8")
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
    runtime = (ROOT / "scarecrow/native_runtime.py").read_text(encoding="utf-8")
    executor = (ROOT / "scarecrow/capture_executor.py").read_text(encoding="utf-8")
    assert "def dispatch_operation(" in runtime
    assert "self.lifecycle = CaptureLifecycle(" in runtime
    assert "class CaptureExecutor:" in executor
    assert "class ResourceGraph:" in (
        ROOT / "scarecrow/capture_resources.py"
    ).read_text(encoding="utf-8")


def test_migrated_device_and_aec_paths_have_no_local_admission_authority() -> None:
    forbidden = ("_capture_operation_lock", "_rebuild_busy", "_rebuild_guard")

    def method_source(relative: str, name: str) -> str:
        source = (ROOT / relative).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == name
            ):
                return ast.get_source_segment(source, node) or ""
        raise AssertionError(f"missing {relative}::{name}")

    native_paths = (
        "switch_input",
        "_switch_input_admitted",
        "recover_aec_if_dead",
        "_aec_tier2_replace",
    )
    for name in native_paths:
        source = method_source("scarecrow/capture_executor.py", name)
        assert not any(token in source for token in forbidden), name

    app_paths = ("_runtime_switch_input",)
    for name in app_paths:
        source = method_source("scarecrow/app.py", name)
        assert "_rebuild_generation" not in source, name
