"""Fail-closed checks for the final capture decomposition seams."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from scarecrow.batching import BatchCoordinator
from scarecrow.capture_executor import CaptureExecutor
from tests import python_source

ROOT = Path(__file__).parents[1]


def _class(source: str, name: str) -> ast.ClassDef:
    tree = ast.parse(source)
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == name
    )


def test_executor_owns_capture_slot_projection() -> None:
    executor = CaptureExecutor()
    session = object()
    mic = object()
    system = object()
    view = executor.update_resources(
        generation=1,
        session=session,
        mic=mic,
        system=system,
    )

    assert view.session is session
    assert view.mic is mic
    assert view.system is system
    assert executor.resource_view is view
    assert executor.resource_snapshot.generation == 1
    assert executor.resource_snapshot.mic is mic
    assert executor.resource_snapshot.system is system


def test_native_runtime_cannot_declare_capture_handle_slots() -> None:
    forbidden = {
        "_session",
        "_audio_recorder",
        "_sys_capture",
        "_aec_capture",
        "_far_sink_holder",
        "_mic_tap_handle",
    }
    violations: list[str] = []
    classes = python_source.class_defs("scarecrow/native_runtime", "RuntimeCoordinator")
    assert classes, "native coordinator AST is missing"
    for node in classes:
        for child in ast.walk(node):
            if isinstance(child, ast.Assign | ast.AnnAssign | ast.AugAssign):
                targets = (
                    child.targets if isinstance(child, ast.Assign) else [child.target]
                )
                for target in targets:
                    if isinstance(target, ast.Attribute) and target.attr in forbidden:
                        violations.append(target.attr)
    assert not violations, "Native runtime owns capture slots: " + ", ".join(violations)


def test_native_runtime_modules_use_executor_resource_api() -> None:
    modules = ("core", "command_router", "capture_controls", "events_state")
    forbidden = {
        "_session",
        "_audio_recorder",
        "_sys_capture",
        "_aec_capture",
        "_far_sink_holder",
        "_mic_tap_handle",
    }
    violations: list[str] = []
    for name in modules:
        tree = python_source.module_tree(f"scarecrow/native_runtime/{name}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr not in forbidden:
                continue
            owner = node.value
            if isinstance(owner, ast.Name) and owner.id in {"self"}:
                violations.append(
                    f"scarecrow/native_runtime/{name}:{node.lineno}: {node.attr}"
                )
    assert not violations, "native runtime private capture slots remain: " + "; ".join(
        violations
    )


def test_batch_facade_has_a_small_public_operation_surface() -> None:
    source = (ROOT / "scarecrow/batching.py").read_text(encoding="utf-8")
    coordinator = _class(source, "BatchCoordinator")
    public = {
        node.name
        for node in coordinator.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not node.name.startswith("_")
    }
    # The accepted typed terminal operation adds one explicit facade API.
    assert len(public) <= 16


def test_structural_budgets_fail_closed() -> None:
    """Keep the extracted runtime and coordinator modules bounded."""
    # These explicitly independent capabilities are individually bounded;
    # capture initialization and all other runtime files remain in the aggregate.
    independent_lines = 0
    for module in (
        "recording_documents",
        "recording_speaker_corrections",
        "archive_executor",
        "components",
        "component_configuration",
        "voices",
        "summary_versions",
        "summary_admission",
        "summary_regeneration",
        "summary_pages",
        "components_templates",
        "components_connections",
        "archive_operations",
        "archive_component_jobs",
        "archive_component_job_runner",
        "archive_requests",
        "report_jobs",
        "recording_autoname",
        "recording_trash",
        "live_publication",
        "live_summary_handler",
        "voice_inference",
        "voice_management",
        "speaker_summary_refresh",
    ):
        lines = python_source.code_line_count(f"scarecrow/native_runtime/{module}")
        assert lines <= 500, module
        independent_lines += lines
    # Saved-name guards remain part of the same bounded speaker command owner.
    live_speaker_lines = sum(
        python_source.code_line_count(f"scarecrow/native_runtime/{module}")
        for module in ("live_speakers", "live_speaker_suggestion_ops")
    )
    assert live_speaker_lines <= 500, "live speaker command capability group"
    independent_lines += live_speaker_lines
    prior_context_lines = sum(
        python_source.code_line_count(f"scarecrow/native_runtime/{module}")
        for module in ("prior_context", "prior_context_validation")
    )
    assert prior_context_lines <= 500, "prior-context command capability group"
    independent_lines += prior_context_lines
    # Speaker-stage re-admission is an independent immutable-admission capability.
    successor_lines = python_source.code_line_count(
        "scarecrow/native_runtime/summary_successor"
    )
    assert successor_lines <= 155, "speaker-stage summary admission capability"
    independent_lines += successor_lines
    router = python_source.module_tree("scarecrow/native_runtime/command_router")
    command_router = next(
        node
        for node in router.body
        if isinstance(node, ast.ClassDef) and node.name == "CommandRouterMixin"
    )
    prior_context_hook = next(
        node
        for node in command_router.body
        if isinstance(node, ast.FunctionDef) and node.name == "dispatch_archive_command"
    )
    router_lines = python_source.module_text(
        "scarecrow/native_runtime/command_router"
    ).splitlines()
    hook_lines = prior_context_hook.end_lineno - prior_context_hook.lineno + 1
    # The line budget counts its seven AST lines plus the blank method separator.
    assert hook_lines == 7 and not router_lines[prior_context_hook.end_lineno].strip()
    assert (
        python_source.code_line_count("scarecrow/native_runtime") - independent_lines
        # 1800 plus the live_speaker_op import and dispatch branch in command_router,
        # plus the five lines that sync the participants roster after a speakers note,
        # plus the processing_step emitter in events_state,
        # plus the recording_address parameter and field on pipeline_finished,
        # plus the review_timed_out parameter and field on the same finish event,
        # plus 14 planned archive component-job hooks in core; its independent
        # implementation is bounded to 500 lines above like archive_operations;
        # plus the approved, exactly eight-line prior-context dispatch hook,
        # plus the mid-recording meeting_type branch and its null capture stub.
        <= 1853
    )
    assert (
        len((ROOT / "scarecrow/batching.py").read_text(encoding="utf-8").splitlines())
        <= 700
    )
    batch_class = _class(
        (ROOT / "scarecrow/batching.py").read_text(encoding="utf-8"),
        "BatchCoordinator",
    )
    batch_public = [
        node
        for node in batch_class.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not node.name.startswith("_")
    ]
    # Include terminate alongside legacy flush/shutdown until their retirement.
    assert len(batch_public) <= 16


def test_batch_facade_effective_api_is_explicit_and_composed() -> None:
    """Reject a thin subclass that hides the old giant coordinator surface."""
    expected = {
        "poll_drain",
        "boundary_drain",
        "pause_drain",
        "submit",
        "reap",
        "flush_final",
        "snapshot",
        "record_loss",
        "on_result",
        "mute_boundary",
        "device_rebuild_boundary",
        "shutdown_flush",
        "reset_windows",
        "set_ignore_results",
        "shutdown",
        "terminate",
    }
    effective = {
        name
        for name in dir(BatchCoordinator)
        if not name.startswith("_")
        and (
            callable(getattr(BatchCoordinator, name))
            or isinstance(getattr(BatchCoordinator, name), property)
        )
    }
    assert effective == expected
    assert BatchCoordinator.__bases__ == (object,)
    source = inspect.getsource(BatchCoordinator)
    assert "_BatchCoordinatorCore(" in source

    public_core = {
        node.name
        for node in python_source.class_methods(
            "scarecrow/batch_jobs", "_BatchCoordinatorCore"
        )
        if not node.name.startswith("_")
    }
    assert not public_core


def test_batch_facade_has_no_job_compatibility_surface() -> None:
    """The facade must not re-expose the job ledger's private storage."""
    forbidden = {
        "_JOB_COMPATIBILITY_ALLOWLIST",
        "_ensure_executor",
        "_executor",
        "_batch_futures",
        "_batch_meta",
        "_mic_future",
        "_sys_future",
        "_mic_queue",
        "_sys_queue",
    }
    assert not forbidden.intersection(vars(BatchCoordinator))
    assert not forbidden.intersection(dir(BatchCoordinator))


def test_batch_generation_storage_does_not_shadow_facade_accessor() -> None:
    source = python_source.module_text("scarecrow/batch_jobs")
    assert "self._generation_value: int = 0" in source
    assert "def _generation(" not in source
    facade = (ROOT / "scarecrow/batching.py").read_text(encoding="utf-8")
    assert "return self._impl._snapshot()" in facade


def test_production_runtime_does_not_reference_legacy_owner_names() -> None:
    for relative in (
        "scarecrow/native_runtime.py",
        "scarecrow/capture_executor.py",
        "scarecrow/native_bridge.py",
        "scarecrow/capture_lifecycle.py",
        "scarecrow/capture_resources.py",
    ):
        source = python_source.module_text(relative.removesuffix(".py"))
        for token in (
            "CallbackCaptureOwner",
            "observe_external_capture",
            "release_external_capture",
            "_capture_operation_lock",
            "_rebuild_busy",
            "_rebuild_guard",
            "_legacy_capture_backend",
            "_CallbackOwnerAdapter",
            "bind_app_globals",
            "bind_runtime_globals",
            "_rotation_pending",
            "_rebuild_generation",
        ):
            assert token not in source, f"{relative} retains {token}"
